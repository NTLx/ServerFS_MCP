"""Completed v0.27 -> v0.28 migration followed by same-instance v0.29 upgrade."""

from __future__ import annotations

import asyncio
import json
import os
import secrets

import pytest

from serverfs_mcp.instance_identity import InstanceIdentity
from serverfs_mcp.instance_operator import LinuxOperator
from serverfs_mcp.linux_managed_upgrade import upgrade_core
from serverfs_mcp.managed_activation import read_record
from serverfs_mcp.managed_operator import OperatorRefusal
from test_linux_v0250_http_e2e import _port, _tool


def exercise_migrated_core_upgrade(tmp_path, legacy_image, images, baseline_python, suffix, run):
    root = tmp_path / "migrated-forward"
    root.mkdir(mode=0o700)
    base = root / "instances"
    base.mkdir(mode=0o700)
    workspace = root / "workspace"
    workspace.mkdir(mode=0o700)
    (workspace / "marker.txt").write_text("historical-migrated-content")
    empty = root / "empty"
    empty.mkdir(mode=0o700)
    (empty / ".serverfs-disabled").touch()
    instance = "v29mig-" + suffix
    project = InstanceIdentity(instance).linux_compose_project()
    label = f"label=com.docker.compose.project={project}"
    docker = LinuxOperator._docker
    assert not docker("ps", "-aq", "--filter", label)
    assert not docker("network", "ls", "-q", "--filter", label)
    port = _port()
    token = secrets.token_urlsafe(32)
    env = {
        "SERVERFS_HTTP_API_KEY": token,
        "SERVERFS_HTTP_HOST": "0.0.0.0",
        "SERVERFS_HTTP_PORT": "8000",
        "SERVERFS_HTTP_ALLOWED_HOSTS": f"127.0.0.1:{port}",
        "WORKDIR_03_ALIAS": "archive",
    }
    mounts = []
    for slot in range(1, 17):
        env[f"WORKDIR_{slot:02d}_READ_ONLY"] = "true"
        mounts.append(
            {
                "type": "bind",
                "source": str(workspace if slot == 3 else empty),
                "target": f"/workdirs/{slot:02d}",
                "read_only": True,
            }
        )
    document = {
        "services": {
            "serverfs-mcp": {
                "image": legacy_image,
                "user": f"{os.getuid()}:{os.getgid()}",
                "command": ["python", "-m", "serverfs_mcp"],
                "environment": env,
                "ports": [f"127.0.0.1:{port}:8000"],
                "volumes": mounts,
            }
        }
    }
    compose_file = root / "legacy.json"
    compose_file.write_text(json.dumps(document))
    compose_file.chmod(0o600)
    compose = ("compose", "-p", project, "-f", str(compose_file))
    try:
        docker(*compose, "up", "-d", "--no-build", "--pull", "never")
        docker(*compose, "stop", "serverfs-mcp")
        old_id = docker("ps", "-aq", "--no-trunc", "--filter", label)
        assert len(old_id) == 64
        run(
            [
                str(baseline_python),
                "-I",
                "-B",
                "-c",
                "import sys; from pathlib import Path; "
                "from serverfs_mcp.linux_legacy_migration import stage_legacy_file_core; "
                "i, image, base = sys.argv[1:]; "
                "stage_legacy_file_core(i, image, base=Path(base))",
                instance,
                images[0],
                str(base),
            ],
            timeout=120,
        )
        installed = base / instance
        receipt = installed / "legacy-v0270.json"
        historical = receipt.read_bytes()
        assert json.loads(historical)["legacy"]["Id"] == old_id
        assert json.loads(historical)["schema"] == 1
        docker(*compose, "down")
        assert not docker("ps", "-aq", "--filter", label)
        assert not docker("network", "ls", "-q", "--filter", label)
        run(
            [
                str(baseline_python),
                "-I",
                "-B",
                "-c",
                "import sys; from pathlib import Path; "
                "from serverfs_mcp.instance_operator import LinuxOperator; "
                "LinuxOperator(sys.argv[1], base=Path(sys.argv[2])).restart()",
                instance,
                str(base),
            ],
            timeout=120,
        )
        before = LinuxOperator(instance, base=base)
        assert before.status()["configuration_state"] == "applied"
        record = before._container()
        assert record["Id"] != old_id and record["Image"] == images[0]
        bindings = before._previous(record)
        assert [(b.slot, b.alias) for b in bindings] == [(3, "archive")]
        gate = read_record(before.derived)
        policy = before.config_path().read_bytes()
        projection = (before.derived / "core.json").read_bytes()
        # A malformed or unsupported historical receipt refuses without fencing.
        for raw in (b"{}", json.dumps({**json.loads(historical), "schema": 4}).encode()):
            receipt.write_bytes(raw)
            try:
                with pytest.raises(OperatorRefusal):
                    upgrade_core(instance, images[1], base=base)
                assert read_record(before.derived) == gate
                assert before._container()["Id"] == record["Id"]
                assert (installed / ".env").read_bytes() == before.raw
            finally:
                receipt.write_bytes(historical)
        assert upgrade_core(instance, images[1], base=base)["configuration_state"] == "applied"
        after = LinuxOperator(instance, base=base)
        assert after.deployment == {**before.deployment, "SERVERFS_IMAGE_ID": images[1]}
        assert after._container()["Id"] != record["Id"]
        assert after._previous(after._container()) == bindings
        assert receipt.read_bytes() == historical
        assert after.config_path().read_bytes() == policy
        assert (after.derived / "core.json").read_bytes() == projection
        assert read_record(after.derived).revision == gate.revision
        result = asyncio.run(
            _tool(port, token, "read_text_file", {"workdir": "archive", "path": "marker.txt"})
        )
        assert not result.is_error and "historical-migrated-content" in str(result.content)
        denied = asyncio.run(
            _tool(
                port,
                token,
                "create_text_file",
                {"workdir": "archive", "path": "denied.txt", "content": "denied"},
            )
        )
        assert denied.is_error and not (workspace / "denied.txt").exists()
        after.restart()
        assert after.status()["configuration_state"] == "applied"
        assert receipt.read_bytes() == historical
        print("SAME_INSTANCE_MIGRATED_FILE_ONLY_FORWARD_UPGRADE=PASS", flush=True)
    finally:
        for cid in docker("ps", "-aq", "--no-trunc", "--filter", label).splitlines():
            row = json.loads(docker("inspect", cid))[0]
            assert row["Config"]["Labels"]["com.docker.compose.project"] == project
            assert row["Image"] in {legacy_image, *images}
            docker("rm", "-f", cid)
        for nid in docker("network", "ls", "-q", "--filter", label).splitlines():
            docker("network", "rm", nid)
        assert not docker("ps", "-aq", "--filter", label)
        assert not docker("network", "ls", "-q", "--filter", label)
