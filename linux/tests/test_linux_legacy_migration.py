from __future__ import annotations

import asyncio
import base64
import copy
import hashlib
import io
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import time
from contextlib import redirect_stdout
from pathlib import Path

import pytest

from serverfs_mcp.linux_legacy_migration import (
    LegacyMigrationError,
    _legacy_network_inventory,
    plan_legacy_file_policy,
)
from serverfs_mcp.native_config import parse_managed_config
from serverfs_mcp.workdirs import DISABLED_SENTINEL


@pytest.fixture
def legacy(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    (empty / DISABLED_SENTINEL).touch()
    a = tmp_path / "alpha"
    b = tmp_path / "beta"
    a.mkdir()
    b.mkdir()
    mounts = [
        {
            "Type": "bind",
            "Source": str(a if slot == 3 else b if slot == 9 else empty),
            "Destination": f"/workdirs/{slot:02d}",
            "RW": slot == 9,
        }
        for slot in range(1, 17)
    ]
    return {
        "Config": {
            "Labels": {"com.docker.compose.service": "serverfs-mcp"},
            "Env": [
                "SERVERFS_HTTP_API_KEY=" + "a" * 48,
                "SERVERFS_HTTP_ALLOWED_HOSTS=127.0.0.1:18881",
                "SERVERFS_LOG_LEVEL=DEBUG",
                "SERVERFS_MAX_READ_BYTES=1024",
                "SERVERFS_EXTRA_DENY_GLOBS=*.secret",
                "WORKDIR_03_ALIAS=alpha",
                "WORKDIR_03_READ_ONLY=true",
                "WORKDIR_03_DESCRIPTION=old path",
                "WORKDIR_09_ALIAS=beta",
                "WORKDIR_09_READ_ONLY=false",
                "WORKDIR_09_MAX_READ_BYTES=2048",
                "WORKDIR_09_ALLOW_HIDDEN=true",
            ],
        },
        "HostConfig": {
            "Privileged": False,
            "PortBindings": {"8000/tcp": [{"HostIp": "127.0.0.1", "HostPort": "18881"}]},
        },
        "Mounts": mounts,
    }


def test_legacy_effective_policy_preserves_slots_and_auth(legacy):
    original = copy.deepcopy(legacy)
    candidate = plan_legacy_file_policy(legacy)
    workdirs, settings = parse_managed_config(candidate.toml)
    assert [(w.alias, w.access, w.policy.max_read_bytes) for w in workdirs] == [
        ("alpha", "read-only", 1024),
        ("beta", "read-write", 2048),
    ]
    assert [w.policy.extra_deny_globs for w in workdirs] == [("*.secret",)] * 2
    assert workdirs[0].description == "old path"
    assert not workdirs[0].policy.allow_hidden and workdirs[1].policy.allow_hidden
    assert settings.log_level == "DEBUG"
    assert [(b.slot, b.alias) for b in candidate.bindings] == [(3, "alpha"), (9, "beta")]
    assert candidate.port == 18881 and candidate.bearer == "a" * 48
    assert b"a" * 48 not in candidate.toml and "a" * 48 not in repr(candidate)
    assert legacy == original


@pytest.mark.parametrize(
    "extra",
    [
        "SERVERFS_MAX_LIST_ENTRIES=123",
        "SERVERFS_FILE_INGRESS_ENABLED=true",
        "SERVERFS_AGENT_BRIDGE_ENABLED=true",
        "WORKDIR_09_REPO_OPS_ENABLED=true",
        "WORKDIR_02_AGENT_MODE=workspace-write",
        "SERVERFS_HTTP_API_KEY=duplicate",
        "SERVERFS_OTEL_METRICS_ENABLED=true",
    ],
)
def test_legacy_unrepresentable_policy_refuses(legacy, extra):
    legacy["Config"]["Env"].append(extra)
    with pytest.raises(LegacyMigrationError, match="cannot be migrated losslessly"):
        plan_legacy_file_policy(legacy)


@pytest.mark.parametrize("case", ["rw", "duplicate", "missing", "extra", "public", "sentinel"])
def test_legacy_mount_and_ingress_refuse(legacy, case):
    if case == "rw":
        legacy["Mounts"][2]["RW"] = True
    elif case == "duplicate":
        legacy["Mounts"].append(legacy["Mounts"][2])
    elif case == "missing":
        legacy["Mounts"].pop()
    elif case == "extra":
        legacy["Mounts"].append(
            {"Type": "bind", "Source": "/", "Destination": "/host", "RW": False}
        )
    elif case == "public":
        legacy["HostConfig"]["PortBindings"]["8000/tcp"][0]["HostIp"] = "0.0.0.0"
    else:
        legacy["Config"]["Env"].append("WORKDIR_01_ALIAS=untrusted")
    with pytest.raises(LegacyMigrationError):
        plan_legacy_file_policy(legacy)


def test_documented_legacy_host_allowlist_is_preserved(legacy):
    from serverfs_mcp.instance_operator import LinuxOperator, _deployment

    legacy["Config"]["Env"][1] = "SERVERFS_HTTP_ALLOWED_HOSTS=serverfs-mcp:8000,127.0.0.1:18881"
    plan = plan_legacy_file_policy(legacy)
    assert plan.internal_origin
    operator = object.__new__(LinuxOperator)
    operator.port, operator.connectors = plan.port, {}
    raw = (
        "SERVERFS_INSTALLATION_ID=" + "a" * 32 + "\n"
        "SERVERFS_IMAGE_ID=sha256:" + "b" * 64 + "\n"
        "SERVERFS_HTTP_PUBLISH_PORT=18881\n"
        "SERVERFS_HTTP_API_KEY=" + "c" * 48 + "\n"
    ).encode()
    operator.deployment = _deployment(raw)
    assert operator._allowed_hosts() == "127.0.0.1:18881"
    operator.deployment = _deployment(raw + b"SERVERFS_HTTP_INTERNAL_ORIGIN_ENABLED=true\n")
    assert set(operator._allowed_hosts().split(",")) == {"127.0.0.1:18881", "serverfs-mcp:8000"}
    for extra in ("public.invalid", "serverfs-mcp:9000", "*:8000", "serverfs-mcp:8000"):
        legacy["Config"]["Env"][1] = (
            "SERVERFS_HTTP_ALLOWED_HOSTS=serverfs-mcp:8000,127.0.0.1:18881," + extra
        )
        with pytest.raises(LegacyMigrationError):
            plan_legacy_file_policy(legacy)


@pytest.mark.parametrize(
    "hosts",
    [
        "127.0.0.1:18881",
        "127.0.0.1:18881,fixture.invalid",
        "127.0.0.1:18881,serverfs-mcp:8000,*.invalid",
        "127.0.0.1:18881,serverfs-mcp:8000,fixture.invalid,other.invalid",
        "127.0.0.1:18881,serverfs-mcp:8000,fixture.invalid:443",
    ],
)
def test_cloudflare_migration_refuses_non_equivalent_host_set(legacy, hosts):
    legacy["Config"]["Env"][1] = "SERVERFS_HTTP_ALLOWED_HOSTS=" + hosts
    with pytest.raises(LegacyMigrationError):
        plan_legacy_file_policy(legacy, cloudflare=True)


def test_cloudflare_migration_retains_exact_host(legacy):
    legacy["Config"]["Env"][1] = (
        "SERVERFS_HTTP_ALLOWED_HOSTS=127.0.0.1:18881,serverfs-mcp:8000,fixture.invalid"
    )
    assert plan_legacy_file_policy(legacy, cloudflare=True).cloudflare_hostname == "fixture.invalid"
    with pytest.raises(LegacyMigrationError):
        plan_legacy_file_policy(legacy)


@pytest.mark.parametrize("mutation", [None, "foreign", "missing", "wrong-id", "public", "unknown"])
def test_documented_legacy_network_inventory(mutation):
    project = "serverfs-fixture"
    layout = {
        "serverfs_internal": True,
        "serverfs_file_ingress": True,
        "serverfs_http_ingress": False,
    }
    ids = {key: str(index) * 64 for index, key in enumerate(layout, 1)}
    record = {
        "Id": "a" * 64,
        "HostConfig": {"NetworkMode": project + "_serverfs_internal"},
        "NetworkSettings": {
            "Networks": {
                f"{project}_{key}": {"NetworkID": identifier} for key, identifier in ids.items()
            }
        },
    }
    rows = [
        {
            "Id": ids[key],
            "Name": f"{project}_{key}",
            "Driver": "bridge",
            "Internal": internal,
            "Labels": {"com.docker.compose.project": project, "com.docker.compose.network": key},
            "Containers": {},
        }
        for key, internal in layout.items()
    ]
    if mutation == "foreign":
        rows[0]["Containers"]["b" * 64] = {}
    elif mutation == "missing":
        rows.pop()
    elif mutation == "wrong-id":
        rows[0]["Id"] = "9" * 64
    elif mutation == "public":
        rows[0]["Internal"] = False
    elif mutation == "unknown":
        rows[0]["Labels"]["com.docker.compose.network"] = "unknown"
    if mutation is None:
        assert _legacy_network_inventory(record, rows, project) == ids
    else:
        with pytest.raises(LegacyMigrationError):
            _legacy_network_inventory(record, rows, project)


def exercise_fresh_managed_file_only(tmp_path, instance, image_id, port, base, label):
    """First activation against the selected existing local image; caller owns cleanup."""
    from serverfs_mcp.instance_operator import LinuxOperator

    docker = LinuxOperator._docker
    from serverfs_mcp.linux_managed_install import stage_file_only
    from serverfs_mcp.managed_operator import run_operator

    source = tmp_path / "new-private"
    source.mkdir(mode=0o700)
    config = source / "serverfs.toml"
    data = tmp_path / "alpha"
    (data / "marker.txt").write_text("operability-fixture", encoding="utf-8")

    def policy(read_only, description="initial"):
        return (
            f"[[workdirs]]\nalias = 'alpha'\npath = '{data}'\n"
            f"read_only = {str(read_only).lower()}\n"
            f"description = '{description}'\n"
        )

    config.write_text(policy(True))
    config.chmod(0o600)
    staged = stage_file_only(instance, config, image_id, port, base=base)
    assert staged["configuration_state"] == "pending"
    assert not docker("ps", "-aq", "--filter", label)
    assert not docker("network", "ls", "-q", "--filter", label)
    op = LinuxOperator(instance, base=base)
    bearer = op.deployment["SERVERFS_HTTP_API_KEY"]
    contracts = Path(__file__).resolve().parents[2] / "contracts/v0.29.0"

    def validate_contract(name, document):
        from jsonschema import Draft202012Validator
        from referencing import Registry, Resource

        schemas = {
            filename: json.loads((contracts / filename).read_text(encoding="utf-8"))
            for filename in (
                "capabilities-resource.schema.json",
                "configuration-preview.schema.json",
                "support-bundle.schema.json",
            )
        }
        registry = Registry().with_resources(
            (schema["$id"], Resource.from_contents(schema)) for schema in schemas.values()
        )
        Draft202012Validator(schemas[name], registry=registry).validate(document)

    def snapshot():
        record = op._container()
        return (
            record["Id"],
            record["State"]["StartedAt"],
            op.config_path().read_bytes(),
            (op.root / ".env").read_bytes(),
            (op.derived / "activation.json").read_bytes(),
            (op.derived / "core.json").read_bytes(),
            (op.root / "compose.json").read_bytes(),
            tuple(sorted((p.name, p.read_bytes()) for p in data.iterdir())),
        )

    def observe(operation, *, success=True):
        before = snapshot()
        output = io.StringIO()
        with redirect_stdout(output):
            code = run_operator(
                lambda target: LinuxOperator(target, base=base),
                [operation, "--instance", instance],
            )
        assert (code == 0) == success
        raw = output.getvalue()
        assert bearer not in raw and str(data) not in raw and str(op.root) not in raw
        document = json.loads(raw)
        schema = (
            "configuration-preview.schema.json"
            if operation == "preview"
            else "support-bundle.schema.json"
        )
        validate_contract(schema, document)
        assert snapshot() == before, "diagnostic operation changed installed state"
        return document

    def preview(action, *, before_access=None, after_access=None):
        result = observe("preview")
        assert result["outcome"] == "ok"
        assert result["container_action"] == action
        assert result["restart_required"] == (action != "none")
        assert result["container_recreation_required"] == (action == "recreate")
        diff = result["before_after_capability_diff"]
        assert diff["status"] == "available"
        assert diff["source"] == "authenticated_local_mcp_resource"
        if before_access is None:
            assert diff["change_count"] == 0
        else:
            assert diff["change_count"] == 2
            assert {
                "scope": "workdir",
                "alias": "alpha",
                "field": "access",
                "before": before_access,
                "after": after_access,
            } in diff["changes"]
            assert {
                "scope": "capability",
                "field": "capabilities.filesystem.write",
                "before": before_access == "read-write",
                "after": after_access == "read-write",
            } in diff["changes"]
        return result

    async def probe(name, writable):
        import httpx2
        from mcp import Client
        from mcp.client.streamable_http import streamable_http_client

        async with httpx2.AsyncClient(
            headers={"Authorization": f"Bearer {bearer}"}, timeout=8, trust_env=False
        ) as http:
            transport = streamable_http_client(
                f"http://127.0.0.1:{port}/mcp", http_client=http, terminate_on_close=False
            )
            async with Client(transport, mode="2026-07-28", raise_exceptions=True) as client:
                resource = await client.read_resource("serverfs://capabilities")
                assert resource.contents and isinstance(resource.contents[0].text, str)
                raw = resource.contents[0].text
                assert bearer not in raw and str(data) not in raw
                capabilities = json.loads(raw)
                validate_contract("capabilities-resource.schema.json", capabilities)
                assert capabilities["capabilities"]["filesystem"] == {
                    "read": True,
                    "write": writable,
                    "binary_transfer": False,
                }
                assert capabilities["components"]["agent_bridge"] == {
                    "configured": False,
                    "availability": "disabled",
                }
                assert capabilities["workdirs"][0]["alias"] == "alpha"
                assert capabilities["workdirs"][0]["access"] == (
                    "read-write" if writable else "read-only"
                )
                read = await client.call_tool(
                    "read_text_file", {"workdir": "alpha", "path": "marker.txt"}
                )
                assert not read.is_error and "operability-fixture" in str(read.content)
                result = await client.call_tool(
                    "create_text_file",
                    {"workdir": "alpha", "path": name, "content": "fixture"},
                )
                assert bool(result.is_error) != writable
                assert (data / name).is_file() == writable

    assert op.validate()["configuration_state"] == "pending"
    op.restart()
    assert op.status()["configuration_state"] == "applied"
    original = op._container()["Id"]
    asyncio.run(probe("denied.txt", False))
    preview("none")
    bundle = observe("support-bundle")
    assert bundle["bridge"] == {"mode": "disabled", "availability": "disabled"}
    assert bundle["connectors"]["availability"] == "not_checked"
    assert bundle["connectors"]["process_inventory"] == "known"
    assert bundle["connectors"]["processes"] == []
    assert bundle["agent_tasks"]["availability"] == "not_applicable"
    assert bundle["logs"]["status"] == "omitted"
    op.config_path().write_text(policy(True, "metadata"))
    preview("restart")
    op.restart()
    assert op._container()["Id"] == original
    preview("none")
    op.config_path().write_text(policy(False))
    preview("recreate", before_access="read-only", after_access="read-write")
    op.restart()
    writable_id = op._container()["Id"]
    assert writable_id != original
    asyncio.run(probe("allowed.txt", True))
    preview("none")
    op.config_path().write_text(policy(True))
    preview("recreate", before_access="read-write", after_access="read-only")
    op.restart()
    final = op._container()
    assert final["Id"] != writable_id and final["Image"] == image_id
    assert not next(m for m in final["Mounts"] if m["Destination"] == "/workdirs/01")["RW"]
    asyncio.run(probe("denied-again.txt", False))
    assert op.status()["configuration_state"] == "applied"
    assert (op.root / ".env").read_bytes() == op.raw
    preview("none")
    # Invalid policy must not erase independent Connector process evidence or
    # mutate the effective installation. Restore the fixture input afterward.
    valid_policy = op.config_path().read_bytes()
    try:
        op.config_path().write_text("[[invalid")
        invalid = observe("preview", success=False)
        assert invalid["outcome"] != "ok" and invalid["restart_required"] is None
        bundle = observe("support-bundle", success=False)
        assert bundle["core"]["reason_code"] is not None
        assert bundle["connectors"]["process_inventory"] == "known"
        assert bundle["connectors"]["availability"] == "not_checked"
        assert bundle["bridge"]["availability"] == "disabled"
    finally:
        op.config_path().write_bytes(valid_policy)
    preview("none")
    print("FRESH_LINUX_MANAGED_STAGE_RESTART_REVOCATION=PASS", flush=True)
    print("LIVE_LINUX_MANAGED_OPERABILITY=PASS", flush=True)


def test_managed_file_only_operability_on_installed_image(tmp_path):
    """Exercise the exact built image without a checkout source overlay."""
    image = os.environ.get("SERVERFS_LINUX_DOCKER_TEST_IMAGE")
    if not image:
        pytest.skip("explicit disposable Docker image required")
    from serverfs_mcp.instance_identity import InstanceIdentity
    from serverfs_mcp.instance_operator import LinuxOperator

    docker = LinuxOperator._docker
    instance = "v29ops-" + secrets.token_hex(5)
    project = InstanceIdentity(instance).linux_compose_project()
    label = f"label=com.docker.compose.project={project}"
    image_id = json.loads(docker("image", "inspect", image))[0]["Id"]
    assert image_id.startswith("sha256:") and len(image_id) == 71
    assert not docker("ps", "-aq", "--filter", label)
    assert not docker("network", "ls", "-q", "--filter", label)
    assert f"{project}_default" not in docker("network", "ls", "--format", "{{.Name}}").splitlines()
    base = tmp_path / "instances"
    base.mkdir(mode=0o700)
    (tmp_path / "alpha").mkdir(mode=0o700)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    try:
        exercise_fresh_managed_file_only(tmp_path, instance, image_id, port, base, label)
    finally:
        for container in docker("ps", "-aq", "--filter", label).splitlines():
            docker("rm", "-f", container)
        for network in docker("network", "ls", "-q", "--filter", label).splitlines():
            docker("network", "rm", network)
        assert not docker("ps", "-aq", "--filter", label)
        assert not docker("network", "ls", "-q", "--filter", label)
        assert json.loads(docker("image", "inspect", image))[0]["Id"] == image_id


@pytest.mark.parametrize(
    "ingress",
    [
        False,
        True,
        "connector",
        "connectors",
        "documented",
        "documented-cloudflare",
        "documented-openai",
        "documented-dual",
        "fresh",
    ],
    ids=[
        "migration",
        "ingress",
        "connector",
        "connectors",
        "documented",
        "documented-cloudflare",
        "documented-openai",
        "documented-dual",
        "fresh",
    ],
)
def test_native_file_only_compose_handover(tmp_path, legacy, ingress):
    fresh = ingress == "fresh"
    legacy_cf = ingress in ("documented-cloudflare", "documented-dual")
    legacy_oa = ingress in ("documented-openai", "documented-dual")
    documented = ingress == "documented" or legacy_cf or legacy_oa
    connector = ingress in ("connector", "connectors")
    openai = ingress == "connectors"
    ingress = ingress is True
    from serverfs_mcp.instance_identity import InstanceIdentity
    from serverfs_mcp.instance_operator import _SOCKET, LinuxOperator
    from serverfs_mcp.linux_legacy_migration import (
        _migration_identity,
        read_migration_slots,
        stage_legacy_file_core,
    )
    from serverfs_mcp.managed_http_probe import verify_file_core
    from serverfs_mcp.managed_operator import OperatorRefusal

    base_image = os.environ.get("SERVERFS_MANAGED_ACCEPTANCE_BASE")
    if not base_image:
        pytest.skip("explicit disposable Docker migration opt-in required")
    if os.getuid() == 0:
        pytest.fail("non-root local Docker required")

    docker = LinuxOperator._docker
    suffix = secrets.token_hex(5)
    instance = "v28m-" + suffix
    project = InstanceIdentity(instance).linux_compose_project()
    tag = "serverfs-migration-fixture:" + suffix
    cf_tag = "serverfs-migration-cf-fixture:" + suffix
    oa_tag = "serverfs-migration-oa-fixture:" + suffix
    label = f"label=com.docker.compose.project={project}"
    assert not docker("ps", "-aq", "--filter", label)
    assert not docker("network", "ls", "-q", "--filter", label)
    assert not docker("image", "ls", "-q", tag)
    assert not docker("image", "ls", "-q", cf_tag)
    assert not docker("image", "ls", "-q", oa_tag)
    base = tmp_path / "instances"
    base.mkdir(mode=0o700)
    context = tmp_path / "build-context"
    context.mkdir()
    shutil.copytree(
        Path(__file__).resolve().parents[1] / "src/serverfs_mcp",
        context / "serverfs_mcp",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    old_image = json.loads(docker("image", "inspect", base_image))[0]["Id"]
    (context / "Dockerfile").write_text(
        f"FROM {base_image}\n"
        "COPY serverfs_mcp/ /app/.venv/lib/python3.12/site-packages/serverfs_mcp/\n"
    )
    if connector or legacy_cf:
        # Local dummy provider only: no external tunnel or real credential.
        stub = context / "cloudflared"
        stub.write_text(
            "#!/app/.venv/bin/python\n"
            "import sys, time\n"
            "from pathlib import Path\n"
            "assert sys.argv[1:4] == ['tunnel', '--no-autoupdate', 'run']\n"
            "assert sys.argv[4] == '--token-file'\n"
            "assert Path(sys.argv[5]).read_bytes()\n"
            "while True: time.sleep(1)\n"
        )
        stub.chmod(0o755)
        with (context / "Dockerfile").open("a") as stream:
            stream.write("COPY cloudflared /usr/local/bin/cloudflared\n")
    if openai or legacy_oa:
        stub = context / "tunnel-client"
        stub.write_text(
            "#!/app/.venv/bin/python\n"
            "import sys, time\n"
            "from pathlib import Path\n"
            "if sys.argv[1] == 'health': sys.exit(0)\n"
            "assert sys.argv[1] == 'run'\n"
            "assert sys.argv[2] == '--control-plane.tunnel-id'\n"
            "assert sys.argv[3].startswith('tunnel_')\n"
            "assert sys.argv[4:6] == ['--control-plane.api-key',"
            " 'file:/run/secrets/openai-control-plane-key']\n"
            "assert Path('/run/secrets/openai-control-plane-key').read_bytes()\n"
            "assert Path('/run/secrets/serverfs-core-bearer').read_bytes().startswith(b'Bearer ')\n"
            "assert sys.argv[6:8] == ['--mcp.server-url', 'url=http://serverfs-mcp:8000/mcp']\n"
            "assert sys.argv[8:12] == ['--mcp.extra-headers',"
            " 'Authorization: file:/run/secrets/serverfs-core-bearer',"
            " '--mcp.discovery-extra-headers',"
            " 'Authorization: file:/run/secrets/serverfs-core-bearer']\n"
            "while True: time.sleep(1)\n"
        )
        stub.chmod(0o755)
        with (context / "Dockerfile").open("a") as stream:
            stream.write("COPY tunnel-client /usr/bin/tunnel-client\n")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    token = secrets.token_urlsafe(32)
    env = dict(item.split("=", 1) for item in legacy["Config"]["Env"])
    env["SERVERFS_HTTP_API_KEY"] = token
    env["SERVERFS_HTTP_ALLOWED_HOSTS"] = (
        f"serverfs-mcp:8000,127.0.0.1:{port}" if documented else f"127.0.0.1:{port}"
    )
    if legacy_cf:
        env["SERVERFS_HTTP_ALLOWED_HOSTS"] += ",fixture.invalid"
    for slot in (3, 9):
        env[f"WORKDIR_{slot:02d}_BINARY_TRANSFER_ENABLED"] = "true"
        env[f"WORKDIR_{slot:02d}_MAX_BINARY_TRANSFER_BYTES"] = "1024"
    old_doc = tmp_path / "legacy.json"
    old_doc.write_text(
        json.dumps(
            {
                "services": {
                    "serverfs-mcp": {
                        "image": base_image,
                        "user": f"{os.getuid()}:{os.getgid()}",
                        "command": ["python", "-m", "serverfs_mcp"],
                        "environment": env,
                        "ports": [f"127.0.0.1:{port}:8000"],
                        "volumes": [
                            {
                                "type": "bind",
                                "source": m["Source"],
                                "target": m["Destination"],
                                "read_only": not m["RW"],
                            }
                            for m in legacy["Mounts"]
                        ],
                    }
                }
            }
        )
    )
    old_doc.chmod(0o600)
    compose = ("compose", "-p", project, "-f", str(old_doc))
    if documented:
        # Use the precise four files in the published v0.27.0 runbook, not
        # a hand-written approximation. Git blob hashes are pinned to the tag.
        linux = Path(__file__).resolve().parents[1]
        published = {
            "compose.yml": "ec2632537b41a4076acf2e1c29fedc749494fd8c",
            "compose.http.yml": "02bcf0c1a2031708ee4820e804a27024297566ae",
            "deployment/linux/compose.publish-http.yml": "52b75b6b57b810110dac37a0c8c14a0c3381ef2f",
            "deployment/linux/compose.bridge-disabled.yml": (
                "1c5f64ce53cb1fabdce737156c5ac8d05d9039f2"
            ),
        }
        if legacy_cf:
            published.update(
                {
                    "compose.cloudflare.yml": "081e24bfd58c8ec35070ba469c01d1b31d755ca4",
                    "deployment/linux/compose.cloudflare-profile.yml": (
                        "8fc2326fd9eba328b93b0304a4602e46011823fd"
                    ),
                }
            )
        if legacy_oa:
            published["deployment/linux/compose.openai-http.yml"] = (
                "7c550b1dfa944cf091b8e4b2be6d2d8962587f1f"
            )
            launcher = (linux / "deployment/tunnel/tunnel-launcher.sh").read_bytes()
            assert (
                hashlib.sha1(f"blob {len(launcher)}".encode() + bytes([0]) + launcher).hexdigest()
                == "fdda5df6e13ebab2948631b2abe39c7a87812ac3"
            )
        for path, digest in published.items():
            raw = (linux / path).read_bytes()
            assert (
                hashlib.sha1(f"blob {len(raw)}".encode() + bytes([0]) + raw).hexdigest() == digest
            )
        env.update(
            SERVERFS_IMAGE=base_image,
            SERVERFS_UID=str(os.getuid()),
            SERVERFS_GID=str(os.getgid()),
            SERVERFS_HTTP_HOST="0.0.0.0",
            SERVERFS_HTTP_PORT="8000",
            SERVERFS_HTTP_PATH="/mcp",
            SERVERFS_HTTP_PUBLISH_HOST="127.0.0.1",
            SERVERFS_HTTP_PUBLISH_PORT=str(port),
            SERVERFS_AGENT_BRIDGE_ENABLED="false",
            SERVERFS_AGENT_MODE="disabled",
            SERVERFS_AGENT_RUNTIMES="",
            SERVERFS_OAUTH_ENABLED="false",
            CONTROL_PLANE_API_KEY="",
            CONTROL_PLANE_TUNNEL_ID="",
        )
        for slot, mount in enumerate(legacy["Mounts"], 1):
            env[f"WORKDIR_{slot:02d}_PATH"] = mount["Source"]
        if legacy_cf:
            old_credentials = tmp_path / "old-connector-credentials"
            old_credentials.mkdir(mode=0o700)
            old_token = old_credentials / "cloudflare.token"
            original_token = secrets.token_urlsafe(32).encode()
            old_token.write_bytes(original_token)
            old_token.chmod(0o600)
            env.update(
                CLOUDFLARED_IMAGE=cf_tag,
                CLOUDFLARED_UID=str(os.getuid()),
                CLOUDFLARED_GID=str(os.getgid()),
                CLOUDFLARE_TUNNEL_TOKEN_FILE=str(old_token),
            )
        if legacy_oa:
            oa_credentials = tmp_path / "old-openai-credentials"
            oa_credentials.mkdir(mode=0o700)
            old_control = oa_credentials / "control.key"
            old_bearer = oa_credentials / "bearer.key"
            original_control = secrets.token_urlsafe(32).encode()
            original_bearer = f"Bearer {token}".encode()
            for path, raw in ((old_control, original_control), (old_bearer, original_bearer)):
                path.write_bytes(raw)
                path.chmod(0o600)
            env.update(
                OPENAI_TUNNEL_IMAGE=oa_tag,
                CONTROL_PLANE_TUNNEL_ID="tunnel_" + secrets.token_hex(16),
                OPENAI_CONTROL_PLANE_KEY_FILE=str(old_control),
                SERVERFS_CORE_BEARER_FILE=str(old_bearer),
            )
        env_file = tmp_path / "legacy.env"
        env_file.write_text("".join(f"{key}={value}\n" for key, value in env.items()))
        env_file.chmod(0o600)
        compose = (
            "compose",
            "-p",
            project,
            "--env-file",
            str(env_file),
            *(item for path in published for item in ("-f", str(linux / path))),
            *(("--profile", "cloudflare") if legacy_cf else ()),
            *(("--profile", "openai-http") if legacy_oa else ()),
        )
    expected = (("alpha", "read-only"), ("beta", "read-write"))

    async def exercise_binary(*, enabled, filename):
        import httpx2
        from mcp import Client
        from mcp.client.streamable_http import streamable_http_client

        data = b"\x00\xff\x80fixture"
        async with httpx2.AsyncClient(
            headers={"Authorization": f"Bearer {token}"}, timeout=8, trust_env=False
        ) as http:
            transport = streamable_http_client(
                f"http://127.0.0.1:{port}/mcp", http_client=http, terminate_on_close=False
            )
            async with Client(transport, mode="2026-07-28", raise_exceptions=True) as client:
                tools = {tool.name: tool for tool in (await client.list_tools()).tools}
                assert ("download_binary_file" in tools) is enabled
                assert ("upload_binary_file" in tools) is enabled
                if not enabled:
                    return
                assert ("openai/fileParams" in (tools["upload_binary_file"].meta or {})) is ingress
                if ingress:
                    denied_url = await client.call_tool(
                        "upload_binary_file",
                        {
                            "workdir": "beta",
                            "path": "denied-url.bin",
                            "file": {
                                "download_url": "https://127.0.0.1/private",
                                "file_id": "fixture",
                            },
                        },
                    )
                    assert denied_url.is_error
                    assert "FILE_INGRESS_HOST_NOT_ALLOWED" in str(denied_url.content)
                    assert not (tmp_path / "beta" / "denied-url.bin").exists()
                payload = base64.b64encode(data).decode()
                write = await client.call_tool(
                    "upload_binary_file",
                    {
                        "workdir": "beta",
                        "path": filename,
                        "data_base64": payload,
                    },
                )
                assert not write.is_error
                assert (tmp_path / "beta" / filename).read_bytes() == data
                read = await client.call_tool(
                    "download_binary_file",
                    {
                        "workdir": "beta",
                        "path": filename,
                    },
                )
                assert not read.is_error
                assert read.structured_content["sha256"] == hashlib.sha256(data).hexdigest()
                assert base64.b64decode(read.content[0].resource.blob) == data
                denied = await client.call_tool(
                    "upload_binary_file",
                    {
                        "workdir": "alpha",
                        "path": filename,
                        "data_base64": payload,
                    },
                )
                assert denied.is_error and not (tmp_path / "alpha" / filename).exists()
                too_large = await client.call_tool(
                    "upload_binary_file",
                    {
                        "workdir": "beta",
                        "path": "oversized.bin",
                        "data_base64": base64.b64encode(b"x" * 1025).decode(),
                    },
                )
                assert too_large.is_error and not (tmp_path / "beta" / "oversized.bin").exists()

    try:
        # Use the existing local image and overlay only current Core sources.
        built = subprocess.run(
            [
                "docker",
                "--host",
                f"unix://{_SOCKET}",
                "build",
                "--pull=false",
                "--network=none",
                "-t",
                tag,
                str(context),
            ],
            env={
                **{k: os.environ[k] for k in ("PATH", "HOME", "USER") if k in os.environ},
                "DOCKER_BUILDKIT": "0",
            },
            capture_output=True,
            timeout=120,
            check=False,
        )
        assert built.returncode == 0, "local fixture overlay build failed"
        image_id = json.loads(docker("image", "inspect", tag))[0]["Id"]
        if fresh:
            exercise_fresh_managed_file_only(tmp_path, instance, image_id, port, base, label)
            assert json.loads(docker("image", "inspect", base_image))[0]["Id"] == old_image
            return
        if legacy_cf:
            provider = tmp_path / "provider-build"
            provider.mkdir()
            (provider / "Dockerfile").write_text(f'FROM {image_id}\nENTRYPOINT ["cloudflared"]\n')
            # Build only the dummy provider; no network, no pull.
            subprocess.run(
                [
                    "docker",
                    "--host",
                    f"unix://{_SOCKET}",
                    "build",
                    "--pull=false",
                    "--network=none",
                    "-t",
                    cf_tag,
                    str(provider),
                ],
                env={
                    **{k: os.environ[k] for k in ("PATH", "HOME", "USER") if k in os.environ},
                    "DOCKER_BUILDKIT": "0",
                },
                capture_output=True,
                timeout=120,
                check=True,
            )
        if legacy_oa:
            provider = tmp_path / "openai-provider-build"
            provider.mkdir()
            (provider / "Dockerfile").write_text(
                f"FROM {image_id}\nUSER {os.getuid()}:{os.getgid()}\n"
            )
            subprocess.run(
                [
                    "docker",
                    "--host",
                    f"unix://{_SOCKET}",
                    "build",
                    "--pull=false",
                    "--network=none",
                    "-t",
                    oa_tag,
                    str(provider),
                ],
                env={
                    **{k: os.environ[k] for k in ("PATH", "HOME", "USER") if k in os.environ},
                    "DOCKER_BUILDKIT": "0",
                },
                capture_output=True,
                timeout=120,
                check=True,
            )
        if connector:
            from serverfs_mcp.linux_managed_connector import SERVICE as connector_service

            root = base / instance
            root.mkdir(mode=0o700)
            (root / "derived").mkdir(mode=0o700)
            (root / ".env").write_text(
                f"SERVERFS_INSTALLATION_ID={secrets.token_hex(16)}\n"
                f"SERVERFS_IMAGE_ID={image_id}\nSERVERFS_HTTP_PUBLISH_PORT={port}\n"
                f"SERVERFS_HTTP_API_KEY={token}\n"
                f"SERVERFS_CLOUDFLARE_IMAGE_ID={image_id}\n"
                "SERVERFS_CLOUDFLARE_HOSTNAME=fixture.invalid\n"
                + (
                    f"SERVERFS_OPENAI_IMAGE_ID={image_id}\n"
                    f"SERVERFS_OPENAI_TUNNEL_ID=tunnel_{suffix}\n"
                    if openai
                    else ""
                )
            )
            (root / ".env").chmod(0o600)
            private_token = root / "cloudflare.token"
            private_token.write_text(secrets.token_urlsafe(32))
            private_token.chmod(0o600)
            if openai:
                for name, content in (
                    ("openai-control-plane.key", secrets.token_hex(32)),
                    ("openai-core-bearer.key", "Bearer " + token),
                ):
                    secret = root / name
                    secret.write_text(content)
                    secret.chmod(0o600)
            policy = root / "serverfs.toml"
            policy.write_text(
                f"[[workdirs]]\nalias = 'alpha'\npath = '{tmp_path / 'alpha'}'\nread_only = false\n"
            )
            policy.chmod(0o600)
            operator = LinuxOperator(instance, base=base)
            first = operator.restart()
            absent = operator._connector_identity()
            assert all(value[0] is None for value in absent.values())
            assert operator._container()["State"]["Running"]
            # Explicit native Connector startup, never part of Core restart.
            operator._compose(
                "up",
                "-d",
                "--no-deps",
                "--no-build",
                "--pull",
                "never",
                connector_service,
            )
            if openai:
                operator._compose(
                    "up",
                    "-d",
                    "--no-deps",
                    "--no-build",
                    "--pull",
                    "never",
                    "openai-tunnel",
                )
            identity = operator._connector_identity()
            assert all(value[0][1] is True for value in identity.values())
            connector_id = identity[connector_service][0][0]
            core_id = operator._container()["Id"]

            def route():
                output = docker(
                    "exec",
                    connector_id,
                    "python",
                    "-c",
                    "import urllib.request, urllib.error; "
                    "req=urllib.request.Request('http://serverfs-mcp:8000/mcp', "
                    "headers={'Host':'fixture.invalid'}); "
                    "op=urllib.request.build_opener(urllib.request.ProxyHandler({})); "
                    "exec('try:\\n op.open(req, timeout=3)\\n"
                    "except urllib.error.HTTPError as exc:\\n print(exc.code)')",
                )
                assert output == "401"
                if openai:
                    # Authenticate using the mounted bearer file, never command arguments.
                    output = docker(
                        "exec",
                        identity["openai-tunnel"][0][0],
                        "python",
                        "-B",
                        "-c",
                        """
import asyncio
from pathlib import Path
import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
async def probe():
    auth = Path('/run/secrets/serverfs-core-bearer').read_text()
    async with httpx2.AsyncClient(headers={'Authorization': auth}, trust_env=False) as http:
        transport = streamable_http_client(
            'http://serverfs-mcp:8000/mcp', http_client=http, terminate_on_close=False)
        async with Client(transport, mode='2026-07-28', raise_exceptions=True) as client:
            result = await client.call_tool('list_workdirs', {})
            assert not result.is_error
            assert result.structured_content['workdirs'][0]['alias'] == 'alpha'
    print('AUTHENTICATED_ROUTE_PASS')
asyncio.run(probe())
""",
                    )
                    assert output == "AUTHENTICATED_ROUTE_PASS"

            route()
            policy.write_text(policy.read_text() + "description = 'new description'\n")
            assert operator.restart()["effective_revision"] != first["effective_revision"]
            assert operator._container()["Id"] == core_id
            assert operator._connector_identity() == identity
            route()
            policy.write_text(policy.read_text().replace("read_only = false", "read_only = true"))
            operator.restart()
            assert operator._container()["Id"] != core_id
            assert operator._connector_identity() == identity
            route()
            assert verify_file_core(port, token, (("alpha", "read-only"),))
            # Stopped connector stays stopped, including after a Core restart.
            docker("stop", "-t", "2", connector_id)
            stopped = operator._connector_identity()
            assert stopped[connector_service][0][1] is False
            if openai:
                assert stopped["openai-tunnel"] == identity["openai-tunnel"]
            operator.restart()
            assert operator._connector_identity() == stopped
            print("PASS independent Connector absent/active/stopped preservation and origin route")
            return
        if ingress:
            root = base / instance
            root.mkdir(mode=0o700)
            (root / "derived").mkdir(mode=0o700)
            (root / ".env").write_text(
                f"SERVERFS_INSTALLATION_ID={secrets.token_hex(16)}\n"
                f"SERVERFS_IMAGE_ID={image_id}\nSERVERFS_HTTP_PUBLISH_PORT={port}\n"
                f"SERVERFS_HTTP_API_KEY={token}\nSERVERFS_FILE_INGRESS_ENABLED=true\n"
                "SERVERFS_FILE_INGRESS_ALLOWED_HOSTS=files.example.invalid\n"
                "SERVERFS_FILE_INGRESS_MAX_BYTES=1024\n"
            )
            (root / ".env").chmod(0o600)
            policy = root / "serverfs.toml"
            policy.write_text(
                f"[[workdirs]]\nalias = 'alpha'\npath = '{tmp_path / 'alpha'}'\n"
                "read_only = true\nbinary_transfer_enabled = true\n"
                "max_binary_transfer_bytes = 1024\n"
                f"[[workdirs]]\nalias = 'beta'\npath = '{tmp_path / 'beta'}'\n"
                "read_only = false\nbinary_transfer_enabled = true\n"
                "max_binary_transfer_bytes = 1024\n"
            )
            policy.chmod(0o600)
            operator = LinuxOperator(instance, base=base)
            first = operator.restart()
            core_id = operator._container()["Id"]
            sidecar = operator._ingress_record()
            sidecar_id = sidecar["Id"]
            sidecar_start = sidecar["State"]["StartedAt"]
            assert operator._ingress_ready((sidecar_id, sidecar_start))
            asyncio.run(exercise_binary(enabled=True, filename="with-ingress.bin"))
            policy.write_text(
                policy.read_text().replace(
                    "binary_transfer_enabled = true", "binary_transfer_enabled = false"
                )
            )
            second = operator.restart()
            assert first["effective_revision"] != second["effective_revision"]
            assert operator._container()["Id"] == core_id
            current = operator._ingress_record()
            assert (current["Id"], current["State"]["StartedAt"]) == (sidecar_id, sidecar_start)
            asyncio.run(exercise_binary(enabled=False, filename="unused.bin"))
            policy.write_text(policy.read_text().replace("read_only = false", "read_only = true"))
            operator.restart()
            assert operator._container()["Id"] != core_id
            current = operator._ingress_record()
            assert (current["Id"], current["State"]["StartedAt"]) == (sidecar_id, sidecar_start)
            assert operator._ingress_ready((sidecar_id, sidecar_start))
            assert verify_file_core(port, token, (("alpha", "read-only"), ("beta", "read-only")))
            print(
                "PASS isolated File Ingress, SSRF refusal, "
                "Core restart/recreation preserves sidecar"
            )
            return
        docker(*compose, "up", "-d", "--no-deps", "--no-build", "--pull", "never", "serverfs-mcp")
        old_id = docker("ps", "-aq", "--filter", label).strip()
        assert old_id and "\n" not in old_id
        for _ in range(20):
            if verify_file_core(port, token, expected):
                break
            time.sleep(1)
        else:
            pytest.fail("legacy HTTP Core not ready")
        asyncio.run(exercise_binary(enabled=True, filename="before.bin"))
        if legacy_cf:
            docker(
                *compose, "up", "-d", "--no-deps", "--no-build", "--pull", "never", "cloudflared"
            )
            cf_id = docker(
                "ps",
                "-aq",
                "--filter",
                label,
                "--filter",
                "label=com.docker.compose.service=cloudflared",
            )
            assert cf_id and "\n" not in cf_id
            assert json.loads(docker("inspect", cf_id))[0]["State"]["Running"]
        if legacy_oa:
            docker(
                *compose, "up", "-d", "--no-deps", "--no-build", "--pull", "never", "openai-tunnel"
            )
            oa_id = docker(
                "ps",
                "-aq",
                "--filter",
                label,
                "--filter",
                "label=com.docker.compose.service=openai-tunnel",
            )
            assert oa_id and "\n" not in oa_id
            assert json.loads(docker("inspect", oa_id))[0]["State"]["Running"]
        with pytest.raises(LegacyMigrationError, match="must be stopped"):
            stage_legacy_file_core(instance, image_id, base=base)
        assert not (base / instance).exists()
        docker("stop", "-t", "10", old_id)
        original = json.loads(docker("inspect", old_id))[0]
        if legacy_cf:
            with pytest.raises(LegacyMigrationError):
                stage_legacy_file_core(instance, image_id, base=base)
            assert not (base / instance).exists()
            docker("stop", "-t", "2", cf_id)
            original_cf = json.loads(docker("inspect", cf_id))[0]
        if legacy_oa:
            with pytest.raises(LegacyMigrationError):
                stage_legacy_file_core(instance, image_id, base=base)
            assert not (base / instance).exists()
            docker("stop", "-t", "2", oa_id)
            original_oa = json.loads(docker("inspect", oa_id))[0]
            old_bearer.write_bytes(b"Bearer " + secrets.token_urlsafe(32).encode())
            with pytest.raises(LegacyMigrationError, match="OpenAI Connector"):
                stage_legacy_file_core(instance, image_id, base=base)
            assert not (base / instance).exists()
            old_bearer.write_bytes(original_bearer)
        if legacy_cf and legacy_oa:
            # Reuse the actual disposable published dual-Connector project
            # to prove the stricter Bridge migration inhibition contract.
            # This is Connector evidence only, not a Bridge activation.
            from types import SimpleNamespace

            from serverfs_mcp.linux_legacy_migration import _capture_legacy_bridge_connector_plan

            owner_base = tmp_path / "fixture-owner-storage"
            owner_base.mkdir(mode=0o700)
            owner_root = owner_base / "instances/fixture-owner"

            def capture_connector_plan():
                core = json.loads(docker("inspect", old_id))[0]
                peers = tuple(json.loads(docker("inspect", i))[0] for i in (cf_id, oa_id))
                return _capture_legacy_bridge_connector_plan(
                    SimpleNamespace(core_id=instance, record=core, connectors=peers),
                    plan_legacy_file_policy(core, cloudflare=True),
                    base / instance,
                    owner_root,
                )

            with pytest.raises(LegacyMigrationError, match="Cloudflare Connector"):
                capture_connector_plan()
            try:
                for identifier in (old_id, cf_id, oa_id):
                    docker("update", "--restart", "no", identifier)
                seal = capture_connector_plan()
                assert seal == capture_connector_plan()
                assert set(seal["connectors"]) == {"cloudflared", "openai-tunnel"}
                assert seal["credential_sha256"] == {
                    "cloudflare.token": hashlib.sha256(original_token).hexdigest(),
                    "openai-control-plane.key": hashlib.sha256(original_control).hexdigest(),
                    "openai-core-bearer.key": hashlib.sha256(original_bearer).hexdigest(),
                }
                # Credential changes must alter the seal, without ever
                # printing or copying the private bytes into it.
                old_token.write_bytes(secrets.token_urlsafe(32).encode())
                try:
                    assert capture_connector_plan() != seal
                finally:
                    old_token.write_bytes(original_token)
                assert capture_connector_plan() == seal
                docker("update", "--restart", "unless-stopped", oa_id)
                with pytest.raises(LegacyMigrationError, match="OpenAI Connector"):
                    capture_connector_plan()
            finally:
                for identifier in (old_id, cf_id, oa_id):
                    docker("update", "--restart", "unless-stopped", identifier)
            assert _migration_identity(json.loads(docker("inspect", old_id))[0]) == (
                _migration_identity(original)
            )
            assert _migration_identity(json.loads(docker("inspect", cf_id))[0]) == (
                _migration_identity(original_cf)
            )
            assert _migration_identity(json.loads(docker("inspect", oa_id))[0]) == (
                _migration_identity(original_oa)
            )
            print("LEGACY_DUAL_CONNECTOR_INHIBITED_AUTHORITY_SEAL=PASS", flush=True)
        if documented:
            assert set(original["NetworkSettings"]["Networks"]) == {
                f"{project}_{name}"
                for name in ("serverfs_internal", "serverfs_file_ingress", "serverfs_http_ingress")
            }
            print("PUBLISHED_V0270_COMPOSE_NETWORK_LAYOUT_VERIFIED=PASS", flush=True)
        # Crash after durable policy and journal publication, before .env
        # selects the new managed installation. Retry must not adopt, rewrite
        # or start the old project; the staged policy must be identical.
        crashed = subprocess.run(
            [
                sys.executable,
                "-B",
                "-c",
                """
import os, sys
from pathlib import Path
from serverfs_mcp import instance_operator
from serverfs_mcp.linux_legacy_migration import stage_legacy_file_core
publish = instance_operator._publish
def crash_before_selector(directory, name, raw):
    if name == ".env":
        os._exit(17)
    return publish(directory, name, raw)
instance_operator._publish = crash_before_selector
stage_legacy_file_core(sys.argv[1], sys.argv[2], base=Path(sys.argv[3]))
""",
                instance,
                image_id,
                str(base),
            ],
            capture_output=True,
            timeout=60,
        )
        assert crashed.returncode == 17
        root = base / instance
        assert not (root / ".env").exists()
        old_backup = (root / "legacy-v0270.json").read_bytes()
        old_gate = (root / "derived/activation.json").read_bytes()
        policy = root / "serverfs.toml"
        old_policy = policy.read_bytes()
        with pytest.raises(OperatorRefusal):
            LinuxOperator(instance, base=base)
        policy.write_bytes(old_policy + b"# changed\n")
        with pytest.raises(LegacyMigrationError, match="artifact differs"):
            stage_legacy_file_core(instance, image_id, base=base)
        assert not (root / ".env").exists()
        policy.write_bytes(old_policy)
        if legacy_cf:
            old_token.write_bytes(secrets.token_urlsafe(32).encode())
            with pytest.raises(LegacyMigrationError, match="backup differs"):
                stage_legacy_file_core(instance, image_id, base=base)
            assert not (root / ".env").exists()
            old_token.write_bytes(original_token)
        if legacy_oa:
            old_control.write_bytes(secrets.token_urlsafe(32).encode())
            with pytest.raises(LegacyMigrationError, match="backup differs"):
                stage_legacy_file_core(instance, image_id, base=base)
            assert not (root / ".env").exists()
            old_control.write_bytes(original_control)
        report = stage_legacy_file_core(instance, image_id, base=base)
        assert (root / "legacy-v0270.json").read_bytes() == old_backup
        assert (root / "derived/activation.json").read_bytes() == old_gate
        if documented:
            assert json.loads(old_backup)["schema"] == (4 if legacy_oa else 3 if legacy_cf else 2)
            assert b"SERVERFS_HTTP_INTERNAL_ORIGIN_ENABLED=true\n" in (root / ".env").read_bytes()
        print("PASS interrupted migration retries exact private candidate")
        assert report["staged"] and report["requires_legacy_compose_down"]
        assert _migration_identity(json.loads(docker("inspect", old_id))[0]) == (
            _migration_identity(original)
        )
        assert (
            read_migration_slots(base / instance)
            == plan_legacy_file_policy(original, cloudflare=legacy_cf).bindings
        )
        if legacy_cf or legacy_oa:
            assert report["connectors"] == (
                (["cloudflared"] if legacy_cf else []) + (["openai-tunnel"] if legacy_oa else [])
            )
        if legacy_oa:
            assert (root / "openai-control-plane.key").read_bytes() == original_control
            assert (root / "openai-core-bearer.key").read_bytes() == original_bearer
            assert _migration_identity(json.loads(docker("inspect", oa_id))[0]) == (
                _migration_identity(original_oa)
            )
        if legacy_cf:
            assert (root / "cloudflare.token").read_bytes() == original_token
            assert old_token.read_bytes() == original_token
            assert _migration_identity(json.loads(docker("inspect", cf_id))[0]) == (
                _migration_identity(original_cf)
            )
        operator = LinuxOperator(instance, base=base)
        with pytest.raises(OperatorRefusal):
            operator.restart()
        assert _migration_identity(json.loads(docker("inspect", old_id))[0]) == (
            _migration_identity(original)
        )
        docker(*compose, "down")
        assert not docker("ps", "-aq", "--filter", label)
        assert not docker("network", "ls", "-q", "--filter", label)
        result = operator.restart()
        assert result["effective_revision"]
        assert not result["configuration_changed"]
        assert operator.status()["configuration_state"] == "applied"
        assert verify_file_core(port, token, expected)
        new_id = docker("ps", "-aq", "--filter", label).strip()
        assert new_id and new_id != old_id
        observed = json.loads(docker("inspect", new_id))[0]
        assert observed["Image"] == image_id
        if documented:
            values = dict(item.split("=", 1) for item in observed["Config"]["Env"])
            assert set(values["SERVERFS_HTTP_ALLOWED_HOSTS"].split(",")) == (
                {f"127.0.0.1:{port}", "serverfs-mcp:8000"}
                | ({"fixture.invalid"} if legacy_cf else set())
            )
            print("PUBLISHED_V0270_COMPOSE_HOST_AUTHORITIES_RETAINED=PASS", flush=True)
        assert {
            m["Destination"]: (m["Source"], m["RW"])
            for m in observed["Mounts"]
            if m["Destination"].startswith("/workdirs/")
        } == {
            m["Destination"]: (m["Source"], m["RW"])
            for m in original["Mounts"]
            if m["Destination"] in {"/workdirs/03", "/workdirs/09"}
        }
        asyncio.run(exercise_binary(enabled=True, filename="after.bin"))
        if legacy_cf:
            assert operator._connector_identity()["cloudflared"][0] is None
            operator._compose(
                "up", "-d", "--no-deps", "--no-build", "--pull", "never", "cloudflared"
            )
            cf_after = operator._connector_identity()
            assert cf_after["cloudflared"][0][1] is True
            assert operator.connectors["cloudflared"].image == original_cf["Image"]

            def verify_connector_origin():
                container_id = cf_after["cloudflared"][0][0]
                assert (
                    docker(
                        "exec",
                        container_id,
                        "python",
                        "-B",
                        "-c",
                        "import hashlib; from pathlib import Path; "
                        "print(hashlib.sha256(Path('/run/secrets/cloudflare-tunnel-token')"
                        ".read_bytes()).hexdigest())",
                    )
                    == hashlib.sha256(original_token).hexdigest()
                )
                assert (
                    docker(
                        "exec",
                        container_id,
                        "python",
                        "-B",
                        "-c",
                        "import urllib.request, urllib.error; "
                        "op=urllib.request.build_opener(urllib.request.ProxyHandler({})); "
                        "req=urllib.request.Request('http://serverfs-mcp:8000/mcp', "
                        "headers={'Host':'fixture.invalid'}); "
                        "exec('try:\\n op.open(req, timeout=3)\\n"
                        "except urllib.error.HTTPError as exc:\\n print(exc.code)')",
                    )
                    == "401"
                )

            verify_connector_origin()
            print("PUBLISHED_V0270_CLOUDFLARE_CREDENTIAL_AND_IMAGE_RETAINED=PASS", flush=True)
        if legacy_oa:
            assert operator._connector_identity()["openai-tunnel"][0] is None
            operator._compose(
                "up", "-d", "--no-deps", "--no-build", "--pull", "never", "openai-tunnel"
            )
            oa_after = operator._connector_identity()
            assert oa_after["openai-tunnel"][0][1] is True
            assert operator.connectors["openai-tunnel"].image == original_oa["Image"]

            def verify_openai_origin():
                identifier = oa_after["openai-tunnel"][0][0]
                assert (
                    docker(
                        "exec",
                        identifier,
                        "python",
                        "-B",
                        "-c",
                        "import hashlib; from pathlib import Path; "
                        "print(hashlib.sha256(Path('/run/secrets/openai-control-plane-key')"
                        ".read_bytes()).hexdigest())",
                    )
                    == hashlib.sha256(original_control).hexdigest()
                )
                assert (
                    docker(
                        "exec",
                        identifier,
                        "python",
                        "-B",
                        "-c",
                        "import hashlib; from pathlib import Path; "
                        "print(hashlib.sha256(Path('/run/secrets/serverfs-core-bearer')"
                        ".read_bytes()).hexdigest())",
                    )
                    == hashlib.sha256(original_bearer).hexdigest()
                )
                assert (
                    docker(
                        "exec",
                        identifier,
                        "python",
                        "-B",
                        "-c",
                        """
import asyncio
from pathlib import Path
import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

async def probe():
    auth = Path('/run/secrets/serverfs-core-bearer').read_text()
    async with httpx2.AsyncClient(
        headers={'Authorization': auth}, timeout=5, trust_env=False
    ) as http:
        transport = streamable_http_client(
            'http://serverfs-mcp:8000/mcp', http_client=http, terminate_on_close=False
        )
        async with Client(transport, mode='2026-07-28', raise_exceptions=True) as client:
            result = await client.call_tool('list_workdirs', {})
            assert not result.is_error
            rows = result.structured_content['workdirs']
            assert sorted((row['alias'], row['access']) for row in rows) == [
                ('alpha', 'read-only'), ('beta', 'read-write')
            ]
    print('AUTHENTICATED_ROUTE_PASS')

asyncio.run(probe())
""",
                    )
                    == "AUTHENTICATED_ROUTE_PASS"
                )

            verify_openai_origin()
            print("PUBLISHED_V0270_OPENAI_CREDENTIALS_AND_ORIGIN_RETAINED=PASS", flush=True)
            if legacy_cf:
                assert oa_after["cloudflared"] == cf_after["cloudflared"]
                cf_after = oa_after
        policy = operator.config_path()
        policy.write_text(
            policy.read_text().replace(
                "binary_transfer_enabled = true", "binary_transfer_enabled = false"
            )
        )
        restarted = operator.restart()
        assert restarted["effective_revision"] != result["effective_revision"]
        assert operator._container()["Id"] == observed["Id"]
        if legacy_cf:
            assert operator._connector_identity() == cf_after
            assert old_token.read_bytes() == original_token
            verify_connector_origin()
            print("PUBLISHED_V0270_MIGRATED_CONNECTOR_RESTART_ISOLATION=PASS", flush=True)
        if legacy_oa:
            assert operator._connector_identity() == oa_after
            assert old_control.read_bytes() == original_control
            assert old_bearer.read_bytes() == original_bearer
            verify_openai_origin()
            print("PUBLISHED_V0270_MIGRATED_OPENAI_RESTART_ISOLATION=PASS", flush=True)
        asyncio.run(exercise_binary(enabled=False, filename="unused.bin"))
        assert (tmp_path / "beta" / "before.bin").read_bytes() == (
            tmp_path / "beta" / "after.bin"
        ).read_bytes()
        print("PASS local binary migration, limits, RO denial and scoped revocation")
        assert json.loads(docker("image", "inspect", base_image))[0]["Id"] == old_image
        print("PASS native legacy Compose migration, retained bearer and slots")
    finally:
        # The unique project/tag were proven absent before this test.
        for container in docker("ps", "-aq", "--filter", label).splitlines():
            docker("rm", "-f", container)
        for network in docker("network", "ls", "-q", "--filter", label).splitlines():
            docker("network", "rm", network)
        if docker("image", "ls", "-q", cf_tag).strip():
            docker("image", "rm", cf_tag)
        if docker("image", "ls", "-q", oa_tag).strip():
            docker("image", "rm", oa_tag)
        if docker("image", "ls", "-q", tag).strip():
            docker("image", "rm", tag)
        assert not docker("ps", "-aq", "--filter", label)
        assert not docker("network", "ls", "-q", "--filter", label)
        assert not docker("image", "ls", "-q", tag)
        assert not docker("image", "ls", "-q", cf_tag)
        assert not docker("image", "ls", "-q", oa_tag)
        print("PASS migration fixture cleanup")
