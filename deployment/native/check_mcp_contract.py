"""External comparison of public MCP registration with frozen, versioned contracts."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import itertools
import json
import re
import runpy
import subprocess
import sys
import tempfile
from pathlib import Path

BASELINE_SHA256 = "e4aff42ebcf40a587912b9d0832a74e263dc5f2ee28322feee296639a96aea4d"
PLATFORMS = {"linux": "linux", "darwin": "macos", "win32": "windows"}
TARGETS = ("v0.26.0", "v0.27.0")
DELTAS = (
    "p0-02-signed-v2-retry.json",
    "p0-03-result-snapshot.json",
    "p0-04-readonly-consent.json",
)


def load_expected(repository: Path, target: str) -> dict:
    baseline_path = repository / "contracts/v0.26.0/mcp-tools.json"
    # Normalize only checkout newline conversion, not JSON structure or fields.
    raw = baseline_path.read_bytes().replace(b"\r\n", b"\n")
    if hashlib.sha256(raw).hexdigest() != BASELINE_SHA256:
        raise SystemExit("immutable v0.26.0 contract digest mismatch")
    expected = json.loads(raw)
    if target == "v0.26.0":
        return expected
    if target != "v0.27.0":
        raise SystemExit("unknown contract target")

    # Derive the expected registration from immutable historical evidence
    # plus the exact reviewed additive deltas, never from candidate output.
    for filename in DELTAS:
        path = repository / "contracts/v0.27.0" / filename
        document = json.loads(path.read_text(encoding="utf-8"))
        if document["baseline"]["sha256"] != BASELINE_SHA256 or document["format_version"] != 1:
            raise SystemExit(f"invalid delta provenance: {filename}")
        delta = document["registration_delta"]
        name = delta["tool"]
        definitions = expected["definitions"][name]
        if len(definitions) != 1 or delta["definition_index"] != 0:
            raise SystemExit(f"ambiguous delta target: {name}")
        entry = definitions[0]
        entry["description"] = delta["description"]
        properties = entry["inputSchema"]["properties"]
        for key, value in delta.get("property_descriptions", {}).items():
            properties[key]["description"] = value
        if "optional_property" in delta:
            addition = delta["optional_property"]
            if addition["name"] in properties:
                raise SystemExit("optional property already exists")
            if addition["name"] in entry["inputSchema"]["required"]:
                raise SystemExit("delta must remain optional")
            properties[addition["name"]] = addition["schema"]
        if "decision_append" in delta:
            enum = properties["decision"]["anyOf"][0]["enum"]
            if any(value in enum for value in delta["decision_append"]):
                raise SystemExit("decision already exists")
            enum.extend(delta["decision_append"])
        if (
            "unchanged_required" in delta
            and entry["inputSchema"]["required"] != delta["unchanged_required"]
        ):
            raise SystemExit(f"delta changed required properties: {name}")
    return expected


def compare_contract(actual: dict, expected: dict, platform: str) -> None:
    for key in ("mcp_sdk_version", "format_version", "variants"):
        if actual[key] != expected[key]:
            raise SystemExit(f"{platform}: contract mismatch: {key}")
    mismatches = [
        name
        for name in sorted(expected["definitions"].keys() | actual["definitions"].keys())
        if actual["definitions"].get(name) != expected["definitions"].get(name)
    ]
    if mismatches:
        raise SystemExit(f"{platform}: tool definition mismatch: {', '.join(mismatches)}")


async def check_disabled_extensions() -> None:
    """Check the deliberately disabled P2 boundary using public SDK calls."""
    from mcp import Client

    from serverfs_mcp.config import Settings
    from serverfs_mcp.main import create_server
    from serverfs_mcp.workdirs import WorkdirRegistry

    for mode, revision in (("legacy", "2025-11-25"), ("auto", "2026-07-28")):
        server = create_server(Settings(), WorkdirRegistry([]))
        async with Client(server, mode=mode, raise_exceptions=True) as client:
            if str(client.protocol_version) != revision:
                raise SystemExit(f"unexpected protocol revision in {mode} mode")
            capabilities = client.server_capabilities.model_dump(
                mode="json", by_alias=True, exclude_none=True
            )
            extensions = capabilities.get("extensions", {})
            if (
                {"events", "tasks", "subscriptions"} & capabilities.keys()
                or {"io.modelcontextprotocol/events", "io.modelcontextprotocol/tasks"} & extensions.keys()
                or capabilities.get("resources", {}).get("subscribe")
                or any(
                    capabilities.get(key, {}).get("listChanged")
                    for key in ("tools", "resources", "prompts")
                )
            ):
                raise SystemExit(f"unexpected P2 capability advertised in {mode} mode")
            result = await client.call_tool("list_workdirs", {})
            if result.is_error or result.structured_content != {"workdirs": []}:
                raise SystemExit(f"ordinary tool fallback failed in {mode} mode")
            if mode == "auto":
                try:
                    async with asyncio.timeout(5):
                        async with client.listen(tools_list_changed=True):
                            raise AssertionError("disabled subscription opened")
                except Exception as exc:
                    if getattr(getattr(exc, "error", None), "code", None) != -32601:
                        raise SystemExit("disabled subscriptions/listen did not refuse") from exc
                else:
                    raise SystemExit("disabled subscriptions/listen did not refuse")
    print("P2_DISABLED_BOUNDARY_PASS")



def experience_schemas(repository: Path):
    """Load the reviewed additive contracts, without a remote schema lookup."""
    from jsonschema import Draft202012Validator
    from referencing import Registry, Resource

    folder = repository / "contracts/v0.29.0"
    schemas = {}
    registry = Registry()
    for name in ("capabilities-resource", "configuration-preview", "support-bundle"):
        schema = json.loads((folder / f"{name}.schema.json").read_text(encoding="utf-8"))
        Draft202012Validator.check_schema(schema)
        registry = registry.with_resource(schema["$id"], Resource.from_contents(schema))
        schemas[name] = schema
    return {
        name: Draft202012Validator(schema, registry=registry)
        for name, schema in schemas.items()
    }


async def check_capability_discovery(validator) -> None:
    """Exercise the public resource over both supported MCP protocol modes."""
    from mcp import Client

    from serverfs_mcp.config import Settings
    from serverfs_mcp.main import create_server
    from serverfs_mcp.workdirs import EffectiveWorkdirPolicy, Workdir, WorkdirRegistry

    class NoBridgeCalls:
        calls = 0

        async def call(self, *args, **kwargs):
            self.calls += 1
            raise AssertionError("capability discovery must not call the Bridge")

    uri = "serverfs://capabilities"
    with tempfile.TemporaryDirectory(prefix="serverfs-v029-contract-") as scratch:
        root = Path(scratch)
        for writable, binary, agent, repo in itertools.product((False, True), repeat=4):
            if agent and not writable:
                continue
            policy = EffectiveWorkdirPolicy(
                binary_transfer_enabled=binary,
                repo_ops_enabled=repo,
                agent_mode="workspace-write" if agent else "disabled",
                agent_runtimes=frozenset({"codex"}) if agent else frozenset(),
            )
            wd = Workdir(
                "fixture", root, "PRIVATE_CAPABILITY_FIXTURE", read_only=not writable, policy=policy
            )
            settings = Settings(agent_bridge_enabled=agent or repo)
            bridge = NoBridgeCalls()
            for mode in ("legacy", "auto"):
                server = create_server(
                    settings, WorkdirRegistry([wd]), bridge if agent or repo else None
                )
                async with Client(server, mode=mode, raise_exceptions=True) as client:
                    resources = await client.list_resources()
                    assert uri in {str(item.uri) for item in resources.resources}
                    response = await client.read_resource(uri)
                    assert len(response.contents) == 1
                    assert response.contents[0].mime_type == "application/json"
                    content = response.contents[0].text
                    document = json.loads(content)
                    validator.validate(document)
                    assert "PRIVATE_CAPABILITY_FIXTURE" not in content
                    assert str(root) not in content
                    assert document["workdirs"][0]["alias"] == "fixture"
                    assert document["capabilities"]["filesystem"] == {
                        "read": True, "write": writable, "binary_transfer": binary
                    }
                    assert document["capabilities"]["agent_delegation"]["configured"] is agent
                    assert document["capabilities"]["repo_ops"]["configured"] is repo
                    assert document["components"]["agent_bridge"]["availability"] == (
                        "not_checked" if agent or repo else "disabled"
                    )
                    registered = {tool.name for tool in (await client.list_tools()).tools}
                    assert ("submit_agent_task" in registered) is agent
                    assert ("inspect_repo" in registered) is repo
                    assert ("download_binary_file" in registered) is binary
            assert bridge.calls == 0
    print("V029_CAPABILITIES_RESOURCE_PASS legacy+modern policy variants")


def check_experience_cli(validators) -> None:
    """Exercise real CLI refusal paths that never select an installed instance."""
    for operation, schema in (
        ("preview", "configuration-preview"),
        ("support-bundle", "support-bundle"),
    ):
        for target, code, expected_target, reason in (
            ("default", 3, "default", "COMPONENT_NOT_INSTALLED"),
            ("PRIVATE/INVALID", 2, "invalid", "INVALID_CONFIG"),
        ):
            completed = subprocess.run(
                [sys.executable, "-I", "-B", "-m", "serverfs_mcp.cli",
                 "instance", operation, "--instance", target],
                capture_output=True, text=True, encoding="utf-8", timeout=30, check=False,
            )
            assert completed.returncode == code, (operation, completed.returncode)
            document = json.loads(completed.stdout)
            validators[schema].validate(document)
            preview = (
                document if operation == "preview" else document["configuration_preview"]
            )
            assert document["target_id"] == preview["target_id"] == expected_target
            assert preview["reason_code"] == reason
            assert preview["restart_required"] is None
            assert preview["active_task_conflicts"] == "not_checked"
            assert "PRIVATE/INVALID" not in completed.stdout
    print("V029_EXPERIENCE_CLI_REFUSAL_PASS")




def check_onboarding_templates(repository: Path) -> None:
    """Validate the actual bilingual snippets using the owning platform parser."""
    from serverfs_mcp.native_config import NativeConfigError, parse_managed_config

    expected = {
        "Reader": (True, False, "disabled"),
        "Editor": (False, False, "disabled"),
        "Repository": (False, True, "disabled"),
        "Agent Workspace": (False, False, "workspace-write"),
    }
    docs = repository / "site/src/content/docs"
    with tempfile.TemporaryDirectory(prefix="serverfs-v029-onboarding-") as scratch:
        root = Path(scratch).resolve()
        for path, suffix in (
            (docs / "docs/configuration.md", "template"),
            (docs / "zh-cn/docs/configuration.md", "模板"),
        ):
            text = path.read_text(encoding="utf-8")
            for name, (read_only, repo, mode) in expected.items():
                title = re.escape(f'{name} {suffix}')
                pattern = r'^\x60\x60\x60toml title="' + title + r'"\n(.*?)^\x60\x60\x60
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repository", type=Path)
    parser.add_argument("--target", choices=TARGETS, default="v0.27.0")
    args = parser.parse_args()
    repository = args.repository.resolve(strict=True)
    platform = PLATFORMS[sys.platform]
    expected = load_expected(repository, args.target)
    import serverfs_mcp

    origin = Path(serverfs_mcp.__file__).resolve(strict=True)
    if not origin.is_relative_to(repository / platform / "src"):
        raise SystemExit("Core import is not from the owning platform candidate")
    extractor = runpy.run_path(str(repository / "deployment/native/capture_v026_contract.py"))
    actual = asyncio.run(extractor["capture"]())
    compare_contract(actual, expected, platform)
    if args.target == "v0.27.0":
        asyncio.run(check_disabled_extensions())
        validators = experience_schemas(repository)
        asyncio.run(check_capability_discovery(validators["capabilities-resource"]))
        check_experience_cli(validators)
        check_onboarding_templates(repository)
    print(
        f"CONTRACT_PASS {platform} target={args.target} variants={len(actual['variants'])} "
        f"tools={len(actual['definitions'])} sdk={actual['mcp_sdk_version']}"
    )


if __name__ == "__main__":
    main()

                snippets = re.findall(pattern, text, re.MULTILINE | re.DOTALL)
                assert len(snippets) == 1, (path.name, name)
                raw = re.sub(
                    r'^path = "/absolute/existing/[^"]+"
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repository", type=Path)
    parser.add_argument("--target", choices=TARGETS, default="v0.27.0")
    args = parser.parse_args()
    repository = args.repository.resolve(strict=True)
    platform = PLATFORMS[sys.platform]
    expected = load_expected(repository, args.target)
    import serverfs_mcp

    origin = Path(serverfs_mcp.__file__).resolve(strict=True)
    if not origin.is_relative_to(repository / platform / "src"):
        raise SystemExit("Core import is not from the owning platform candidate")
    extractor = runpy.run_path(str(repository / "deployment/native/capture_v026_contract.py"))
    actual = asyncio.run(extractor["capture"]())
    compare_contract(actual, expected, platform)
    if args.target == "v0.27.0":
        asyncio.run(check_disabled_extensions())
        validators = experience_schemas(repository)
        asyncio.run(check_capability_discovery(validators["capabilities-resource"]))
        check_experience_cli(validators)
    print(
        f"CONTRACT_PASS {platform} target={args.target} variants={len(actual['variants'])} "
        f"tools={len(actual['definitions'])} sdk={actual['mcp_sdk_version']}"
    )


if __name__ == "__main__":
    main()
,
                    lambda _: "path = " + json.dumps(str(root), ensure_ascii=False),
                    snippets[0],
                    flags=re.MULTILINE,
                ).encode("utf-8")
                workdirs, settings = parse_managed_config(raw)
                assert len(workdirs) == 1
                wd = workdirs[0]
                assert wd.read_only is read_only
                assert wd.policy.repo_ops_enabled is repo
                assert wd.agent_mode == mode
                assert settings.bridge_required is (repo or mode != "disabled")
                if mode != "disabled":
                    assert wd.agent_runtimes == frozenset({"codex"})
                    bad = raw.replace(b"read_only = false", b"read_only = true")
                    assert bad != raw
                    try:
                        parse_managed_config(bad)
                    except NativeConfigError:
                        pass
                    else:
                        raise AssertionError("read-only Agent Workspace must be refused")
    print("V029_ONBOARDING_TEMPLATES_PASS bilingual policy snippets")



def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repository", type=Path)
    parser.add_argument("--target", choices=TARGETS, default="v0.27.0")
    args = parser.parse_args()
    repository = args.repository.resolve(strict=True)
    platform = PLATFORMS[sys.platform]
    expected = load_expected(repository, args.target)
    import serverfs_mcp

    origin = Path(serverfs_mcp.__file__).resolve(strict=True)
    if not origin.is_relative_to(repository / platform / "src"):
        raise SystemExit("Core import is not from the owning platform candidate")
    extractor = runpy.run_path(str(repository / "deployment/native/capture_v026_contract.py"))
    actual = asyncio.run(extractor["capture"]())
    compare_contract(actual, expected, platform)
    if args.target == "v0.27.0":
        asyncio.run(check_disabled_extensions())
        validators = experience_schemas(repository)
        asyncio.run(check_capability_discovery(validators["capabilities-resource"]))
        check_experience_cli(validators)
    print(
        f"CONTRACT_PASS {platform} target={args.target} variants={len(actual['variants'])} "
        f"tools={len(actual['definitions'])} sdk={actual['mcp_sdk_version']}"
    )


if __name__ == "__main__":
    main()
