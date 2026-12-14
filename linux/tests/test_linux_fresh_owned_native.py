"""Opt-in disposable first Owned/Shared activation: real Docker, signed IPC, user systemd.

Only the installed worker/unit locator is substituted for this fixture; it does
not prove the canonical installed release or unit template. The local opt-in
uses a source overlay; the hosted historical rollback gate can reuse its
already built exact candidate image without rebuilding or retagging it.
"""

from __future__ import annotations

import io
import json
import os
import secrets
import shutil
import socket
import subprocess
import tempfile
from contextlib import redirect_stdout
from pathlib import Path

import pytest

from serverfs_mcp import instance_operator, linux_managed_install, linux_shared_owner_operator
from serverfs_mcp.agent_lifecycle import render_request_from_config
from serverfs_mcp.instance_identity import InstanceIdentity
from serverfs_mcp.instance_operator import LinuxOperator
from serverfs_mcp.linux_shared_owner_operator import LinuxSharedOwnerOperator
from serverfs_mcp.managed_activation import read_record, read_shared_commit
from serverfs_mcp.managed_operator import OperatorRefusal
from serverfs_mcp.native_config import parse_managed_config

WORKER = """
import subprocess, sys
from pathlib import Path
from serverfs_agent_bridge import linux_managed_owner_process as process
from serverfs_agent_bridge import linux_managed_owner_update as update
bridge, unit, config, systemd_run, module = sys.argv[1:6]
assert unit.startswith("serverfs-v28-fresh-fixture-")
def unit_name(identifier):
    assert identifier == bridge
    return unit
def action(identifier, operation, *, require_disabled=False):
    assert identifier == bridge and operation in {None, "start", "stop"}
    if require_disabled or operation == "start":
        process.require_inactive_owner(bridge)
    if operation == "start":
        subprocess.run(
            [systemd_run, "--user", "--unit", unit, "--property=Type=exec",
             "--property=KillMode=control-group", "--property=SendSIGKILL=yes",
             "--property=Delegate=no", "--property=Restart=no",
             "--setenv=HOME=" + str(Path.home()), sys.executable, "-I", "-B", "-m",
             "serverfs_agent_bridge.main", "--config", config],
            capture_output=True, check=True, timeout=30,
        )
    elif operation == "stop":
        subprocess.run(["systemctl", "--user", "stop", unit],
                       capture_output=True, check=True, timeout=30)
process.owner_unit_name = unit_name
update._service_action = action
# Report only exception type and module/function/line from the disposable
# fixture, never private policy or credential values.
from serverfs_agent_bridge import linux_managed_attachment as attachment
def traced(original):
    def inspect(*args, **kwargs):
        import traceback
        try:
            return original(*args, **kwargs)
        except Exception as exc:
            print("FRESH_STAGED_REFUSED", type(exc).__name__,
                  [(Path(f.filename).name, f.name, f.lineno)
                   for f in traceback.extract_tb(exc.__traceback__)], file=sys.stderr)
            raise
    return inspect
attachment.inspect_staged_owned_attachment = traced(attachment.inspect_staged_owned_attachment)
attachment.inspect_staged_shared_attachment = traced(attachment.inspect_staged_shared_attachment)
if module == "linux_managed_shared_update":
    from serverfs_agent_bridge import linux_managed_shared_update as shared
    shared.inspect_staged_shared_owner = traced(shared.inspect_staged_shared_owner)
    shared.shared_service_action = traced(shared.shared_service_action)
    shared.inspect_shared_owner = traced(shared.inspect_shared_owner)
    update = shared
else:
    assert module == "linux_managed_owner_update"
sys.argv = ["owner-update", *sys.argv[6:]]
raise SystemExit(update.main())
"""


@pytest.mark.parametrize("mode", ["owned", "shared"])
def test_fresh_owned_native(tmp_path, monkeypatch, mode):
    base = os.environ.get("SERVERFS_MANAGED_ACCEPTANCE_BASE")
    if not base:
        pytest.skip("explicit disposable native acceptance required")
    exercise_fresh_bridge_topology(tmp_path, monkeypatch, mode, base, overlay=True)


def exercise_fresh_bridge_topology(tmp_path, monkeypatch, mode, base, *, overlay, upgrade_to=None):
    assert mode in {"owned", "shared"}
    if not overlay:
        assert os.environ.get("GITHUB_ACTIONS") == "true"
        assert os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
        assert base.startswith("sha256:") and len(base) == 71
    assert os.getuid() != 0
    linux = Path(__file__).resolve().parents[1]
    python = linux / "agent_bridge/.venv/bin/python"
    assert python.is_file()
    systemd_run = shutil.which("systemd-run")
    assert systemd_run
    suffix = secrets.token_hex(5)
    core_id, bridge_id = "v28f-" + suffix, "b-" + suffix
    core_ids = [core_id] if mode == "owned" else [core_id, "v28p-" + suffix]
    projects = {i: InstanceIdentity(i).linux_compose_project() for i in core_ids}
    labels = {i: f"label=com.docker.compose.project={project}" for i, project in projects.items()}
    unit = "serverfs-v28-fresh-fixture-" + suffix + ".service"
    tag = "serverfs-v28-fresh-" + mode + ":" + suffix
    docker = LinuxOperator._docker
    original_image = json.loads(docker("image", "inspect", base))[0]["Id"]
    assert not docker("image", "ls", "-q", tag)
    for label in labels.values():
        assert not docker("ps", "-aq", "--filter", label)
        assert not docker("network", "ls", "-q", "--filter", label)

    def ctl(*args):
        return subprocess.run(
            ["systemctl", "--user", *args], capture_output=True, text=True, timeout=30
        )

    assert ctl("show", unit, "--property=LoadState", "--value").stdout.strip() == "not-found"
    context = tmp_path / "context"
    if overlay:
        context.mkdir()
        shutil.copytree(
            linux / "src/serverfs_mcp",
            context / "serverfs_mcp",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
        (context / "Dockerfile").write_text(
            f"FROM {original_image}\n"
            "COPY serverfs_mcp/ /app/.venv/lib/python3.12/site-packages/serverfs_mcp/\n"
        )
    else:
        assert original_image == base
    data = tmp_path / "data"
    data.mkdir(mode=0o700)
    source = tmp_path / "private"
    source.mkdir(mode=0o700)
    policy = source / "serverfs.toml"
    policy.write_text(
        f"[[workdirs]]\nalias = 'docs'\npath = '{data}'\n"
        "read_only = true\nrepo_ops_enabled = true\n"
    )
    policy.chmod(0o600)
    policies = {core_id: policy}
    roots = {core_id: data}
    aliases = {core_id: "docs"}
    if mode == "shared":
        peer_id = core_ids[1]
        peer_data = tmp_path / "peer-data"
        peer_data.mkdir(mode=0o700)
        peer_source = tmp_path / "peer-private"
        peer_source.mkdir(mode=0o700)
        peer_policy = peer_source / "serverfs.toml"
        peer_policy.write_text(
            f"[[workdirs]]\nalias = 'peer'\npath = '{peer_data}'\n"
            "read_only = true\nrepo_ops_enabled = true\n"
        )
        peer_policy.chmod(0o600)
        policies[peer_id], roots[peer_id], aliases[peer_id] = peer_policy, peer_data, "peer"
    owner_input = b"\n".join(p.read_bytes() for p in policies.values())
    request = render_request_from_config(*parse_managed_config(owner_input))
    ports = {}
    for i in core_ids:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            ports[i] = sock.getsockname()[1]
    assert len(set(ports.values())) == len(ports)
    port = ports[core_id]
    with tempfile.TemporaryDirectory(prefix="sfo-") as directory:
        home = Path(directory)
        monkeypatch.setenv("HOME", str(home))
        for name in (
            ".config",
            ".config/serverfs",
            ".config/serverfs/instances",
            ".config/serverfs-agent-bridge",
            ".config/serverfs-agent-bridge/instances",
            ".local",
            ".local/share",
            ".local/share/serverfs-agent-bridge",
            ".local/share/serverfs-agent-bridge/instances",
            ".local/share/serverfs-agent-bridge/instances/" + bridge_id,
        ):
            (home / name).mkdir(mode=0o700)
        owner = home / ".config/serverfs-agent-bridge/instances" / bridge_id
        cfg = source / "bridge.json"
        manifest = {
            "bridge_id": bridge_id,
            "root": str(owner),
            "bridge_config": str(cfg),
            "expected_uid": os.getuid(),
            "expected_gid": os.getgid(),
            "existing_writable_roots": [],
        }
        entries = [
            {
                "instance_id": i,
                "alias": aliases[i],
                "host_path": str(roots[i]),
                "container_path": "/workdirs/01",
                "methods": ["bridge.ping", "repo.inspect"],
            }
            for i in core_ids
        ]
        if mode == "owned":
            manifest["core"] = entries[0]
        else:
            manifest["cores"] = entries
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
sys.argv = ["provision", str(manifest_path),
            "--managed-owned" if "core" in manifest else "--managed-shared"]
assert main() == 0 and root.is_dir()
"""
        result = subprocess.run(
            [str(python), "-I", "-B", "-c", provision],
            input=json.dumps([manifest, request]),
            text=True,
            capture_output=True,
            timeout=60,
        )
        assert result.returncode == 0, "private owner provision refused"
        if mode == "shared":
            (owner / "serverfs.toml").write_bytes(owner_input)
            (owner / "serverfs.toml").chmod(0o600)

        def worker(identifier, module, arguments, payload, *, timeout=25):
            assert identifier == bridge_id
            assert module in {
                "serverfs_agent_bridge.linux_managed_owner_update",
                "serverfs_agent_bridge.linux_managed_shared_update",
            }
            result = subprocess.run(
                [
                    str(python),
                    "-I",
                    "-B",
                    "-c",
                    WORKER,
                    bridge_id,
                    unit,
                    str(owner / "config.json"),
                    systemd_run,
                    module.rsplit(".", 1)[1],
                    *arguments,
                    "--bridge-id",
                    bridge_id,
                ],
                input=json.dumps(payload),
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            if result.returncode:
                for line in result.stderr.splitlines():
                    if line.startswith("FRESH_STAGED_REFUSED"):
                        print(line, flush=True)
                raise ValueError("fixture owner worker refused")
            return json.loads(result.stdout)

        monkeypatch.setattr(linux_managed_install, "_installed_owner_worker", worker)
        monkeypatch.setattr(instance_operator, "_installed_owner_worker", worker)
        monkeypatch.setattr(linux_shared_owner_operator, "_installed_owner_worker", worker)
        ops = {}

        def upgrade_installed_core():
            from serverfs_mcp.linux_managed_upgrade import upgrade_core

            before = {i: op._container() for i, op in ops.items()}
            gates = {i: read_record(op.derived) for i, op in ops.items()}
            owner_gate = read_record(owner / "bridge/state")
            invocation = ctl("show", unit, "--property=InvocationID", "--value").stdout.strip()
            private = [
                owner / "config.json",
                owner / "bridge/state/core-grants.json",
                *(owner / "core-bindings" / i / "core-bridge-binding.json" for i in core_ids),
            ]
            saved = {p: p.read_bytes() for p in private}
            selected = ops[core_id]
            selector = selected.deployment.copy()
            policy_bytes = selected.config_path().read_bytes()
            projection = (selected.derived / "core.json").read_bytes()
            shared = read_shared_commit(owner / "bridge/run") if mode == "shared" else None
            assert upgrade_core(core_id, upgrade_to)["configuration_state"] == "applied"
            ops[core_id] = updated = LinuxOperator(core_id)
            assert updated.deployment == {**selector, "SERVERFS_IMAGE_ID": upgrade_to}
            assert updated._container()["Id"] != before[core_id]["Id"]
            assert updated._container()["Image"] == upgrade_to
            assert updated.config_path().read_bytes() == policy_bytes
            assert (updated.derived / "core.json").read_bytes() == projection
            assert read_record(updated.derived).revision == gates[core_id].revision
            assert updated.status()["configuration_state"] == "applied"
            assert all(p.read_bytes() == raw for p, raw in saved.items())
            assert read_record(owner / "bridge/state") == owner_gate
            assert (
                ctl("show", unit, "--property=InvocationID", "--value").stdout.strip() == invocation
            )
            if mode == "shared":
                assert read_shared_commit(owner / "bridge/run") == shared
                peer = core_ids[1]
                record = ops[peer]._container()
                assert record["Id"] == before[peer]["Id"]
                assert record["State"]["StartedAt"] == before[peer]["State"]["StartedAt"]
                assert read_record(ops[peer].derived) == gates[peer]
                assert ops[peer].status()["configuration_state"] == "applied"
            print(f"SAME_INSTANCE_MANAGED_{mode.upper()}_CORE_FORWARD_UPGRADE=PASS", flush=True)

        try:
            image = original_image
            if overlay:
                built = subprocess.run(
                    [
                        "docker",
                        "--host",
                        "unix:///run/docker.sock",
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
                image = json.loads(docker("image", "inspect", tag))[0]["Id"]
            from serverfs_mcp.cli import main

            if mode == "shared":
                manager = LinuxSharedOwnerOperator(bridge_id)

                def stage(i):
                    return main(
                        [
                            "stage-shared",
                            "--instance",
                            i,
                            "--config",
                            str(policies[i]),
                            "--image-id",
                            image,
                            "--http-port",
                            str(ports[i]),
                            "--bridge-id",
                            bridge_id,
                        ]
                    )

                assert stage(core_id) == 0
                ops[core_id] = LinuxOperator(core_id)
                with pytest.raises(OperatorRefusal):
                    ops[core_id].restart()
                assert main(["owner", "restart", "--bridge-id", bridge_id]) != 0
                assert not (owner / "bridge/run/shared-commit.required").exists()
                assert read_record(owner / "bridge/state").phase == "blocked"
                assert not docker("ps", "-aq", "--filter", labels[core_id])
                assert ctl("show", unit, "--property=MainPID", "--value").stdout.strip() == "0"
                print("FRESH_SHARED_INCOMPLETE_AND_CORE_AUTHORITY_REFUSED=PASS", flush=True)
                peer_id = core_ids[1]
                assert stage(peer_id) == 0
                ops[peer_id] = LinuxOperator(peer_id)
                for verb in ("validate", "status"):
                    output = io.StringIO()
                    with redirect_stdout(output):
                        assert main(["owner", verb, "--bridge-id", bridge_id]) == 0
                    staged = json.loads(output.getvalue())
                    assert staged["configuration_state"] == "pending"
                    assert staged["effective_revision"] is None
                    assert {c["id"] for c in staged["components"]} == {bridge_id, *core_ids}
                    assert all(c["state"] == "stopped" for c in staged["components"])
                assert main(["owner", "restart", "--bridge-id", bridge_id]) == 0
                print("FRESH_SHARED_PUBLIC_PROVISION_STAGE_OWNER=PASS", flush=True)
                result = manager.validate()
                assert not result.configuration_changed
                assert set(result.cores) == set(core_ids)
                marker = read_shared_commit(owner / "bridge/run")
                assert marker.phase == "committed"
                assert tuple(sorted(core_ids)) == marker.core_ids
                assert all(op.status()["configuration_state"] == "applied" for op in ops.values())
                assert all(read_record(op.derived).phase == "applied" for op in ops.values())
                before = ctl("show", unit, "--property=InvocationID", "--value").stdout.strip()
                native = {i: op._container() for i, op in ops.items()}
                assert all(record["Image"] == image for record in native.values())
                ops[core_id].config_path().write_text(
                    policy.read_text() + "description = 'updated'\n"
                )
                ops[core_id].restart()
                assert ops[core_id].status()["configuration_state"] == "applied"
                after = {i: op._container() for i, op in ops.items()}
                assert all(after[i]["Id"] == native[i]["Id"] for i in core_ids)
                assert after[peer_id]["State"]["StartedAt"] == native[peer_id]["State"]["StartedAt"]
                assert (
                    ctl("show", unit, "--property=InvocationID", "--value").stdout.strip() == before
                )
                assert read_shared_commit(owner / "bridge/run") == marker
                print("FRESH_SHARED_NATIVE_STAGE_ACTIVATE_CORE_ONLY=PASS", flush=True)
                if upgrade_to is not None:
                    upgrade_installed_core()
                return

            assert (
                main(
                    [
                        "stage-owned",
                        "--instance",
                        core_id,
                        "--config",
                        str(policy),
                        "--image-id",
                        image,
                        "--http-port",
                        str(port),
                        "--bridge-id",
                        bridge_id,
                    ]
                )
                == 0
            )
            print("FRESH_OWNED_PUBLIC_STAGE=PASS", flush=True)
            op = ops[core_id] = LinuxOperator(core_id)
            label = labels[core_id]
            assert op.validate()["configuration_state"] == "pending"
            assert not docker("ps", "-aq", "--filter", label)
            assert ctl("show", unit, "--property=MainPID", "--value").stdout.strip() == "0"
            result = op.restart()
            assert op.status()["configuration_state"] == "applied"
            assert op.status()["effective_revision"] == result["effective_revision"]
            assert read_record(owner / "bridge/state").phase == "applied"
            record = op._container()
            assert record["Image"] == image and record["State"]["Running"]
            assert op._signed_owner_ready(
                read_record(owner / "bridge/state").transaction, {"docs": "/workdirs/01"}
            )
            before = ctl("show", unit, "--property=InvocationID", "--value").stdout.strip()
            op.config_path().write_text(policy.read_text() + "description = 'updated'\n")
            op.restart()
            assert op.status()["configuration_state"] == "applied"
            assert op._container()["Id"] == record["Id"]
            assert ctl("show", unit, "--property=InvocationID", "--value").stdout.strip() == before
            print("FRESH_OWNED_NATIVE_STAGE_ACTIVATE_CORE_ONLY=PASS", flush=True)
            if upgrade_to is not None:
                upgrade_installed_core()
        finally:
            for i, label in labels.items():
                for identifier in docker("ps", "-aq", "--filter", label).splitlines():
                    row = json.loads(docker("inspect", identifier))[0]
                    assert (
                        i in ops
                        and row["Config"]["Labels"]["io.github.ntlx.serverfs.installation"]
                        == ops[i].owner
                    )
                    docker("rm", "-f", identifier)
                for identifier in docker("network", "ls", "-q", "--filter", label).splitlines():
                    row = json.loads(docker("network", "inspect", identifier))[0]
                    assert i in ops and (
                        row["Labels"]["io.github.ntlx.serverfs.installation"] == ops[i].owner
                    )
                    docker("network", "rm", identifier)
            if ctl("show", unit, "--property=LoadState", "--value").stdout.strip() != "not-found":
                ctl("stop", unit)
            assert ctl("show", unit, "--property=MainPID", "--value").stdout.strip() == "0"
            assert not (owner / "bridge/run/bridge.sock").exists()
            if overlay and docker("image", "ls", "-q", tag):
                docker("image", "rm", tag)
            if not overlay:
                assert not docker("image", "ls", "-q", tag)
            for label in labels.values():
                assert not docker("ps", "-aq", "--filter", label)
                assert not docker("network", "ls", "-q", "--filter", label)
            assert json.loads(docker("image", "inspect", base))[0]["Id"] == original_image
            print(f"FRESH_{mode.upper()}_NATIVE_CLEANUP=PASS", flush=True)
