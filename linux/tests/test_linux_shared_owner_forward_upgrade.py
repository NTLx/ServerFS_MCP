"""Exact predecessor-managed Shared Owner forward upgrade on a hosted runner.

No provider calls, external ingress, source overlays, or substituted service
locator. The installed native template and both actual release venvs are used.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from serverfs_mcp.agent_lifecycle import render_request_from_config
from serverfs_mcp.instance_identity import InstanceIdentity
from serverfs_mcp.instance_operator import LinuxOperator
from serverfs_mcp.linux_managed_upgrade import upgrade_core
from serverfs_mcp.linux_shared_owner_operator import LinuxSharedOwnerOperator
from serverfs_mcp.managed_activation import read_record, read_shared_commit
from serverfs_mcp.managed_operator import OperatorRefusal
from serverfs_mcp.native_config import parse_managed_config
from test_linux_v0250_http_e2e import _port, _tool


def exercise_shared_owner_upgrade(tmp_path, sources, images, baseline_python, suffix):
    import pwd

    assert os.environ.get("GITHUB_ACTIONS") == "true"
    assert os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
    assert os.getuid() != 0
    home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    assert Path.home() == home == home.resolve(strict=True)
    assert Path(os.environ["HOME"]) == home
    assert not os.environ.get("XDG_CONFIG_HOME") or (
        Path(os.environ["XDG_CONFIG_HOME"]) == home / ".config"
    )
    app_parent = home / ".local/share/serverfs-agent-bridge"
    config_parent = home / ".config/serverfs-agent-bridge"
    core_parent = home / ".config/serverfs"
    template = home / ".config/systemd/user/serverfs-agent-bridge@.service"
    for path in (app_parent, config_parent, core_parent, template):
        assert not os.path.lexists(path), "existing ServerFS installation surface"
        for parent in path.parents:
            assert not parent.is_symlink()
    bridge_id = "v29owner-" + suffix
    core_ids = ("v29a-" + suffix, "v29b-" + suffix)
    unit = f"serverfs-agent-bridge@{bridge_id}.service"
    labels = {
        i: f"label=com.docker.compose.project={InstanceIdentity(i).linux_compose_project()}"
        for i in core_ids
    }
    docker = LinuxOperator._docker
    for label in labels.values():
        assert not docker("ps", "-aq", "--filter", label)
        assert not docker("network", "ls", "-q", "--filter", label)
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "XDG_RUNTIME_DIR": f"/run/user/{os.getuid()}",
        "UV_PYTHON": str(Path(sys._base_executable).resolve(strict=True)),
    }

    def run(args, *, cwd=None, input_text=None, timeout=120):
        result = subprocess.run(
            args,
            cwd=cwd,
            env=env,
            input=input_text,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        assert result.returncode == 0, f"fixture command refused: {args[0]}"
        return result.stdout.strip()

    def ctl(*args):
        return run(["systemctl", "--user", *args])

    assert not any(
        line.startswith("serverfs-agent-bridge@")
        for line in ctl("list-unit-files", "--no-legend", "--no-pager").splitlines()
    )
    linux = Path(__file__).resolve().parents[1]
    candidate_bridge = linux / "agent_bridge/.venv/bin/python"
    baseline_source = sources[0] / "agent_bridge"
    uv = shutil.which("uv")
    assert uv and candidate_bridge.is_file()
    run([uv, "sync", "--frozen"], cwd=baseline_source, timeout=300)
    old_python = baseline_source / ".venv/bin/python"
    data = tmp_path / "owner-forward"
    data.mkdir(mode=0o700)
    policies = {}
    entries = []
    ports = {}
    for index, core_id in enumerate(core_ids):
        alias = f"docs{index}"
        workspace = data / alias
        workspace.mkdir(mode=0o700)
        (workspace / "marker.txt").write_text(alias)
        policy = data / f"{alias}.toml"
        policy.write_text(
            f"[[workdirs]]\nalias='{alias}'\npath='{workspace}'\n"
            "read_only=true\nrepo_ops_enabled=true\n"
        )
        policy.chmod(0o600)
        policies[core_id] = policy
        ports[core_id] = _port()
        entries.append(
            {
                "instance_id": core_id,
                "alias": alias,
                "host_path": str(workspace),
                "container_path": "/workdirs/01",
                "methods": ["bridge.ping", "repo.inspect"],
            }
        )
    assert len(set(ports.values())) == len(core_ids)
    owner = config_parent / "instances" / bridge_id
    app = app_parent / "instances" / bridge_id
    config = data / "bridge.json"
    owner_input = b"\n".join(p.read_bytes() for p in policies.values())
    manifest = {
        "bridge_id": bridge_id,
        "root": str(owner),
        "bridge_config": str(config),
        "expected_uid": os.getuid(),
        "expected_gid": os.getgid(),
        "existing_writable_roots": [],
        "cores": entries,
    }
    provision = """
import json, os, sys
from pathlib import Path
from serverfs_agent_bridge.linux_v0250_provision import main
from serverfs_agent_bridge.render_config import build_policy_document
from serverfs_agent_bridge.sync_config import _merge_derived_policy
manifest, request = json.load(sys.stdin)
root = Path(manifest["root"])
config = _merge_derived_policy({
    "socket_path": str(root / "bridge/run/bridge.sock"),
    "state_dir": str(root / "bridge/state"),
    "lock_dir": str(root / "bridge/locks"),
    "allowed_peer_uid": os.getuid(), "allowed_peer_gid": os.getgid(),
    "protocol_mode": "v2", "lease_key": "alias", "bridge_id": manifest["bridge_id"],
}, build_policy_document(request))
path = Path(manifest["bridge_config"])
path.write_text(json.dumps(config))
path.chmod(0o600)
manifest_path = path.parent / "manifest.json"
manifest_path.write_text(json.dumps(manifest))
manifest_path.chmod(0o600)
sys.argv = ["provision", str(manifest_path), "--managed-shared"]
assert main() == 0 and root.is_dir()
"""

    def install(*args, python=candidate_bridge):
        run(
            [str(python), "-I", "-B", "-m", "serverfs_agent_bridge.linux_v0250_install", *args],
            timeout=300,
        )

    def baseline(*args):
        return run([str(baseline_python), "-I", "-B", "-m", "serverfs_mcp.cli", *args])

    def identity():
        invocation = ctl("show", unit, "--property=InvocationID", "--value")
        pid = int(ctl("show", unit, "--property=MainPID", "--value"))
        assert pid > 1 and len(invocation) == 32
        return invocation, Path(f"/proc/{pid}/cwd").resolve(strict=True)

    template_created = False
    try:
        config_parent.mkdir(mode=0o700, parents=True)
        (config_parent / "instances").mkdir(mode=0o700)
        core_parent.mkdir(mode=0o700, parents=True)
        (core_parent / "instances").mkdir(mode=0o700)
        run(
            [str(old_python), "-I", "-B", "-c", provision],
            input_text=json.dumps(
                [manifest, render_request_from_config(*parse_managed_config(owner_input))]
            ),
        )
        (owner / "serverfs.toml").write_bytes(owner_input)
        (owner / "serverfs.toml").chmod(0o600)
        for name, source in (("baseline", baseline_source), ("candidate", linux / "agent_bridge")):
            install("stage", bridge_id, name, "--source", str(source), "--uv", uv)
        install("select", bridge_id, "baseline", python=old_python)
        install(
            "install-template",
            "--source",
            str(sources[0] / "deployment/linux/serverfs-agent-bridge@.service"),
            python=old_python,
        )
        template_created = True
        template_bytes = template.read_bytes()
        ctl("daemon-reload")
        for i in core_ids:
            baseline(
                "stage-shared",
                "--instance",
                i,
                "--config",
                str(policies[i]),
                "--image-id",
                images[0],
                "--http-port",
                str(ports[i]),
                "--bridge-id",
                bridge_id,
            )
        baseline("owner", "restart", "--bridge-id", bridge_id)
        before = identity()
        assert before[1] == app / "releases/baseline"
        ops = {i: LinuxOperator(i) for i in core_ids}
        containers = {i: op._container()["Id"] for i, op in ops.items()}
        selectors = {i: op.raw for i, op in ops.items()}
        private = {i: op.config_path().read_bytes() for i, op in ops.items()}
        bindings = {
            i: json.loads((owner / "core-bindings" / i / "core-bridge-binding.json").read_text())
            for i in core_ids
        }
        old_gate = read_record(owner / "bridge/state")
        owner_policy = (owner / "serverfs.toml").read_bytes()
        attachments = (owner / "attachments.json").read_bytes()
        state = owner / "bridge/state"
        state_id = (state.stat().st_dev, state.stat().st_ino)
        result = LinuxSharedOwnerOperator(bridge_id).upgrade("candidate")
        assert not result.configuration_changed
        after = identity()
        assert after[0] != before[0] and after[1] == app / "releases/candidate"
        assert (app / "current").resolve() == after[1]
        assert template.read_bytes() == template_bytes
        assert read_record(state).phase == "applied"
        assert read_record(state).revision != old_gate.revision
        assert read_shared_commit(owner / "bridge/run").phase == "committed"
        assert (state.stat().st_dev, state.stat().st_ino) == state_id
        assert (owner / "serverfs.toml").read_bytes() == owner_policy
        assert (owner / "attachments.json").read_bytes() == attachments
        # Neither a same-version retry nor reverse release selection may
        # disrupt the newly applied topology.
        applied_gate = read_record(state)
        committed = read_shared_commit(owner / "bridge/run")
        for release in ("candidate", "baseline"):
            with pytest.raises(OperatorRefusal):
                LinuxSharedOwnerOperator(bridge_id).upgrade(release)
            assert identity() == after
            assert read_record(state) == applied_gate
            assert read_shared_commit(owner / "bridge/run") == committed
        for i, op in ops.items():
            assert op.raw == selectors[i] and op.config_path().read_bytes() == private[i]
            assert op._container()["Id"] == containers[i]
            assert op._container()["Image"] == images[0]
            assert op.status()["configuration_state"] == "applied"
            current = json.loads(
                (owner / "core-bindings" / i / "core-bridge-binding.json").read_text()
            )
            assert current["generation"] != bindings[i]["generation"]
            assert {k: v for k, v in current.items() if k != "generation"} == {
                k: v for k, v in bindings[i].items() if k != "generation"
            }
            assert upgrade_core(i, images[1])["configuration_state"] == "applied"
            updated = LinuxOperator(i)
            assert updated.image == images[1]
            response = asyncio.run(
                _tool(
                    ports[i],
                    updated.deployment["SERVERFS_HTTP_API_KEY"],
                    "read_text_file",
                    {"workdir": entries[core_ids.index(i)]["alias"], "path": "marker.txt"},
                )
            )
            assert not response.is_error
            assert identity() == after
        print("SAME_INSTANCE_MANAGED_SHARED_OWNER_AND_CORES_FORWARD_UPGRADE=PASS", flush=True)
    finally:
        for i, label in labels.items():
            for cid in docker("ps", "-aq", "--filter", label).splitlines():
                assert LinuxOperator(i)._project_records()["serverfs-mcp"]["Id"] == cid
                docker("rm", "-f", cid)
            for nid in docker("network", "ls", "-q", "--filter", label).splitlines():
                docker("network", "rm", nid)
            assert not docker("ps", "-aq", "--filter", label)
            assert not docker("network", "ls", "-q", "--filter", label)
        if template_created:
            assert template.read_bytes() == template_bytes
            ctl("stop", unit)
            assert ctl("show", unit, "--property=MainPID", "--value") == "0"
            assert not (owner / "bridge/run/bridge.sock").exists()
            template.unlink()
            ctl("daemon-reload")
        for path in (app_parent, config_parent, core_parent):
            if path.exists():
                assert not path.is_symlink()
                shutil.rmtree(path)
