"""Exact predecessor-managed Owner forward upgrade on a hosted runner.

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
import time
import traceback
from functools import wraps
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


def _trace_core_upgrade(instance_id, image):
    """Observe actual activation callbacks without bypassing their failure fence."""
    from serverfs_mcp import linux_managed_upgrade as module

    apply = module.apply_activation

    def trace(name, callback):
        @wraps(callback)
        def observed(*args, **kwargs):
            try:
                result = callback(*args, **kwargs)
            except Exception as exc:
                frames = [
                    (Path(frame.filename).name, frame.name, frame.lineno)
                    for frame in traceback.extract_tb(exc.__traceback__)
                ]
                # No exception messages, arguments, environment or private data.
                print(
                    f"CORE_UPGRADE_CALLBACK_FAILED {name} {type(exc).__name__} {frames}",
                    flush=True,
                )
                raise
            if name == "verify" and result is False:
                print("CORE_UPGRADE_CALLBACK_FAILED verify false", flush=True)
            return result

        return observed

    def traced_apply(*args, **kwargs):
        for name in ("capture", "revision_of", "stop", "publish", "start", "verify"):
            kwargs[name] = trace(name, kwargs[name])
        return apply(*args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(module, "apply_activation", traced_apply)
        return upgrade_core(instance_id, image)


def exercise_shared_owner_upgrade(
    tmp_path, sources, images, baseline_python, suffix, *, mode="shared", legacy=None
):
    assert mode in {"owned", "shared"}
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
    # Different systemd unit identities and Docker project names across
    # modes, even when both fixtures run in the same test process.
    prefix = "v29s" if mode == "shared" else "v29o"
    if legacy:
        prefix = "m" + prefix[1:]
    bridge_id = f"{prefix}-{suffix}"
    core_ids = (
        (f"{prefix}a-{suffix}", f"{prefix}b-{suffix}")
        if mode == "shared"
        else (f"{prefix}a-{suffix}",)
    )
    socket_path = config_parent / "instances" / bridge_id / "bridge/run/bridge.sock"
    # Both installed releases must fit Linux's 107-byte pathname limit.
    assert len(os.fsencode(socket_path)) <= 107, "fixture AF_UNIX pathname too long"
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
        if result.returncode and "traceback.extract_tb" in " ".join(args):
            print(result.stderr, flush=True)  # fixed type/code and source locations only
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
    data = tmp_path / (("migrated-owner-" if legacy else "owner-forward-") + mode)
    data.mkdir(mode=0o700)
    policies = {}
    entries = []
    ports = {}
    for index, core_id in enumerate(core_ids):
        alias = f"docs{index}"
        workspace = data / alias
        workspace.mkdir(mode=0o700)
        (workspace / "marker.txt").write_text(alias)
        private_dir = data / (alias + "-private")
        private_dir.mkdir(mode=0o700)
        policy = private_dir / "serverfs.toml"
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
    }
    if mode == "shared":
        manifest["cores"] = entries
    else:
        manifest["core"] = entries[0]
    provision = """
import json, os, sys
from pathlib import Path
from serverfs_agent_bridge.linux_v0250_provision import main
from serverfs_agent_bridge.render_config import build_policy_document
from serverfs_agent_bridge.sync_config import _merge_derived_policy
manifest, request, legacy = json.load(sys.stdin)
# The v0.27 provisioner creates the intermediate bridge directory via
# mkdir(parents=True). Establish a private umask at original installation;
# never repair a deployed tree during the migration itself.
if legacy:
    os.umask(0o077)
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
sys.argv = ["provision", str(manifest_path)]
if not legacy:
    sys.argv.append("--managed-owned" if "core" in manifest else "--managed-shared")
assert main() == 0 and root.is_dir()
"""

    def install(*args, python=candidate_bridge):
        run(
            [str(python), "-I", "-B", "-m", "serverfs_agent_bridge.linux_v0250_install", *args],
            timeout=300,
        )

    def baseline(*args):
        return run([str(baseline_python), "-I", "-B", "-m", "serverfs_mcp.cli", *args])

    def baseline_stage(core_id):
        # Call the exact released stage implementation, not a source overlay.
        # Report only type and code on refusal, never private values.
        script = """
import sys, traceback
from pathlib import Path
from serverfs_mcp.linux_managed_install import stage_owned, stage_shared
mode, i, config, image, port, owner = sys.argv[1:]
try:
    (stage_shared if mode == "shared" else stage_owned)(i, Path(config), image, int(port), owner)
except Exception as exc:
    print(type(exc).__name__, getattr(exc, "reason_code", ""),
          [(Path(f.filename).name, f.name, f.lineno) for f in
           traceback.extract_tb(exc.__traceback__)], file=sys.stderr)
    raise SystemExit(2)
"""
        run(
            [
                str(baseline_python),
                "-I",
                "-B",
                "-c",
                script,
                mode,
                core_id,
                str(policies[core_id]),
                images[0],
                str(ports[core_id]),
                bridge_id,
            ]
        )

    def identity():
        invocation = ctl("show", unit, "--property=InvocationID", "--value")
        pid = int(ctl("show", unit, "--property=MainPID", "--value"))
        assert pid > 1 and len(invocation) == 32
        return invocation, Path(f"/proc/{pid}/cwd").resolve(strict=True)

    legacy_source, legacy_image = legacy if legacy else (None, None)
    legacy_ids, legacy_tokens = {}, {}
    if legacy:
        legacy_bridge = legacy_source / "agent_bridge"
        run([uv, "sync", "--frozen"], cwd=legacy_bridge, timeout=300)
        legacy_python = legacy_bridge / ".venv/bin/python"

    template_created = False
    try:
        config_parent.mkdir(mode=0o700, parents=True)
        (config_parent / "instances").mkdir(mode=0o700)
        core_parent.mkdir(mode=0o700, parents=True)
        (core_parent / "instances").mkdir(mode=0o700)
        run(
            [str(legacy_python if legacy else old_python), "-I", "-B", "-c", provision],
            input_text=json.dumps(
                [
                    manifest,
                    render_request_from_config(*parse_managed_config(owner_input)),
                    bool(legacy),
                ]
            ),
        )
        if legacy:
            assert (owner / "bridge").stat().st_mode & 0o777 == 0o700
        if mode == "shared":
            (owner / "serverfs.toml").write_bytes(owner_input)
            (owner / "serverfs.toml").chmod(0o600)
        for name, source in (("baseline", baseline_source), ("candidate", linux / "agent_bridge")):
            install("stage", bridge_id, name, "--source", str(source), "--uv", uv)
        if legacy:
            install("stage", bridge_id, "legacy", "--source", str(legacy_bridge), "--uv", uv)
        install("select", bridge_id, "legacy" if legacy else "baseline", python=old_python)
        install(
            "install-template",
            "--source",
            str(sources[0] / "deployment/linux/serverfs-agent-bridge@.service"),
            python=old_python,
        )
        template_created = True
        template_bytes = template.read_bytes()
        ctl("daemon-reload")
        if legacy:
            from test_linux_migrated_owner_baseline import (
                capture_old_scope,
                publish_migration,
                start_legacy_core,
            )

            scope = capture_old_scope(old_python, owner, run)
            assert len(scope) == len(core_ids)
            ctl("start", unit)
            deadline = time.monotonic() + 20
            while not socket_path.exists() and time.monotonic() < deadline:
                time.sleep(0.25)
            assert socket_path.is_socket()
            assert identity()[1] == app / "releases/legacy"
            directories = {i: core_parent / "instances" / i for i in core_ids}
            for entry in entries:
                i = entry["instance_id"]
                legacy_ids[i], legacy_tokens[i] = start_legacy_core(
                    data,
                    owner,
                    bridge_id,
                    entry,
                    ports[i],
                    legacy_image,
                    policies[i],
                    directories[i],
                )
            publish_migration(
                baseline_python,
                old_python,
                baseline_source,
                run,
                bridge_id,
                mode,
                images[0],
                entries,
                scope,
                directories,
            )
            assert ctl("show", unit, "--property=MainPID", "--value") == "0"
            install("select", bridge_id, "baseline", python=old_python)
        else:
            for i in core_ids:
                baseline_stage(i)
        if mode == "shared":
            baseline("owner", "restart", "--bridge-id", bridge_id)
        else:
            baseline("instance", "restart", "--instance", core_ids[0])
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
        if legacy:
            historical = {i: (op.root / "legacy-v0270.json").read_bytes() for i, op in ops.items()}
            for i, op in ops.items():
                receipt = json.loads(historical[i])
                assert receipt["schema"] == 1 and receipt["legacy"]["Id"] == legacy_ids[i]
                assert receipt["target_image"] == images[0]
                assert containers[i] != legacy_ids[i]
                assert op.deployment["SERVERFS_HTTP_API_KEY"] == legacy_tokens[i]
                assert op.status()["configuration_state"] == "applied"
                assert read_record(op.derived).phase == "applied"
            assert old_gate.phase == "applied"
            if mode == "shared":
                assert read_shared_commit(owner / "bridge/run").phase == "committed"
            print(f"HISTORICAL_MIGRATED_{mode.upper()}_BASELINE=PASS", flush=True)
            # A changed private historical receipt must refuse without
            # stopping the already applied native topology.
            path = ops[core_ids[0]].root / "legacy-v0270.json"
            raw = historical[core_ids[0]]
            modified = json.loads(raw)
            modified["network_id"] = "0" * 64
            path.write_text(json.dumps(modified))
            try:
                with pytest.raises(OperatorRefusal):
                    if mode == "shared":
                        LinuxSharedOwnerOperator(bridge_id).upgrade("candidate")
                    else:
                        ops[core_ids[0]].upgrade_owned("candidate")
                assert identity() == before
                assert read_record(owner / "bridge/state") == old_gate
            finally:
                path.write_bytes(raw)
        private_owner = {
            name: (owner / name).read_bytes()
            for name in (
                ("serverfs.toml", "attachments.json")
                if mode == "shared"
                else ("config.json", "bridge/state/core-grants.json")
            )
        }
        state = owner / "bridge/state"
        state_id = (state.stat().st_dev, state.stat().st_ino)

        def upgrade_owner(release):
            if mode == "shared":
                return LinuxSharedOwnerOperator(bridge_id).upgrade(release)
            return ops[core_ids[0]].upgrade_owned(release)

        # A pending Core policy must not be silently applied with an
        # executable upgrade. Verify refusal before any journal or stop.
        changed_core = ops[core_ids[0]]
        changed_policy = changed_core.config_path()
        original_policy = changed_policy.read_bytes()
        original_gates = {i: read_record(op.derived) for i, op in ops.items()}
        original_commit = read_shared_commit(owner / "bridge/run") if mode == "shared" else None
        changed_policy.write_bytes(original_policy + b"\ndescription = 'pending fixture edit'\n")
        try:
            with pytest.raises(OperatorRefusal):
                upgrade_owner("candidate")
            assert identity() == before and (app / "current").resolve() == before[1]
            assert read_record(state) == old_gate
            if mode == "shared":
                assert read_shared_commit(owner / "bridge/run") == original_commit
            assert all(read_record(op.derived) == original_gates[i] for i, op in ops.items())
            assert all(op._container()["Id"] == containers[i] for i, op in ops.items())
        finally:
            changed_policy.write_bytes(original_policy)
        result = upgrade_owner("candidate")
        assert not (
            result.configuration_changed if mode == "shared" else result["configuration_changed"]
        )
        after = identity()
        assert after[0] != before[0] and after[1] == app / "releases/candidate"
        assert (app / "current").resolve() == after[1]
        assert template.read_bytes() == template_bytes
        assert read_record(state).phase == "applied"
        assert (read_record(state).revision != old_gate.revision) == (mode == "shared")
        if mode == "shared":
            assert read_shared_commit(owner / "bridge/run").phase == "committed"
        assert (state.stat().st_dev, state.stat().st_ino) == state_id
        assert all((owner / name).read_bytes() == raw for name, raw in private_owner.items())
        # Neither a same-version retry nor reverse release selection may
        # disrupt the newly applied topology.
        applied_gate = read_record(state)
        committed = read_shared_commit(owner / "bridge/run") if mode == "shared" else None
        for release in ("candidate", "baseline"):
            with pytest.raises(OperatorRefusal):
                upgrade_owner(release)
            assert identity() == after
            assert read_record(state) == applied_gate
            if mode == "shared":
                assert read_shared_commit(owner / "bridge/run") == committed
        for i, op in ops.items():
            assert (op.root / ".env").read_bytes() == selectors[i]
            assert op.config_path().read_bytes() == private[i]
            assert op._container()["Id"] == containers[i]
            assert op._container()["Image"] == images[0]
            assert op.status()["configuration_state"] == "applied"
            current = json.loads(
                (owner / "core-bindings" / i / "core-bridge-binding.json").read_text()
            )
            assert (current["generation"] != bindings[i]["generation"]) == (mode == "shared")
            assert {k: v for k, v in current.items() if k != "generation"} == {
                k: v for k, v in bindings[i].items() if k != "generation"
            }
            print(f"CANONICAL_CORE_UPGRADE_START {mode} {core_ids.index(i)}", flush=True)
            assert _trace_core_upgrade(i, images[1])["configuration_state"] == "applied"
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
            assert not response.is_error and entries[core_ids.index(i)]["alias"] in str(
                response.content
            )
            denied = asyncio.run(
                _tool(
                    ports[i],
                    updated.deployment["SERVERFS_HTTP_API_KEY"],
                    "create_text_file",
                    {
                        "workdir": entries[core_ids.index(i)]["alias"],
                        "path": "denied.txt",
                        "content": "must not be written",
                    },
                )
            )
            assert denied.is_error
            assert not (Path(entries[core_ids.index(i)]["host_path"]) / "denied.txt").exists()
            assert identity() == after
        if legacy:
            for i, op in ops.items():
                assert (op.root / "legacy-v0270.json").read_bytes() == historical[i]
            print(
                f"SAME_INSTANCE_MIGRATED_{mode.upper()}_OWNER_AND_CORES_FORWARD_UPGRADE=PASS",
                flush=True,
            )
        else:
            print(
                f"SAME_INSTANCE_MANAGED_{mode.upper()}_OWNER_AND_CORES_FORWARD_UPGRADE=PASS",
                flush=True,
            )
    finally:
        for i, label in labels.items():
            for cid in docker("ps", "-aq", "--no-trunc", "--filter", label).splitlines():
                if legacy:
                    row = json.loads(docker("inspect", cid))[0]
                    assert row["Config"]["Labels"]["com.docker.compose.project"] == (
                        InstanceIdentity(i).linux_compose_project()
                    )
                    assert row["Config"]["Labels"]["com.docker.compose.service"] == "serverfs-mcp"
                    assert row["Image"] in {legacy_image, *images}
                else:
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
