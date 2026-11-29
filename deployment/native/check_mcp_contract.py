"""External comparison of public MCP registration with frozen, versioned contracts."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import runpy
import sys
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
    extractor = runpy.run_path(str(repository / "docs/diagnostics/v0270-capture-v026-contract.py"))
    actual = asyncio.run(extractor["capture"]())
    compare_contract(actual, expected, platform)
    if args.target == "v0.27.0":
        asyncio.run(check_disabled_extensions())
    print(
        f"CONTRACT_PASS {platform} target={args.target} variants={len(actual['variants'])} "
        f"tools={len(actual['definitions'])} sdk={actual['mcp_sdk_version']}"
    )


if __name__ == "__main__":
    main()
