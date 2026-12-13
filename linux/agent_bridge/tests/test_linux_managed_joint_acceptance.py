"""Opt-in real Docker + isolated user-systemd acceptance.

Uses a uniquely owned disposable instance and image derived from an explicitly
selected local base. No production registration, image, policy or provider
session is changed. A uniquely named runtime template under the user systemd
runtime directory keeps service registration persistent while allowing the
inactive Unit object to be garbage-collected. Only the fixture unit name,
template path and service-action seam are substituted; Docker, cgroup/pidfd,
owner worker, signed IPC and MCP are real. Launchers use development venvs,
not a staged release or v0.27 migration.
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest


def _run(*argv, timeout=35, env=None):
    result = subprocess.run(
        argv, capture_output=True, text=True, timeout=timeout, check=False, env=env
    )
    if result.returncode:
        # No rendered Compose declaration, config, secret or env in output.
        raise RuntimeError(f"fixture {argv[0]} {argv[1]} failed: {result.returncode}")
    return result.stdout.strip()


def _docker(*args, **kwargs):
    return _run("docker", "--host", "unix:///run/docker.sock", *args, **kwargs)


def _ctl(*args):
    return _run("systemctl", "--user", *args)


def _private(path, content, mode=0o600):
    path.write_text(content, encoding="utf-8")
    path.chmod(mode)


def _wait(check, message, timeout=30):
    from serverfs_mcp.core_bridge_client_v2 import CoreBridgeUnavailable

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if check():
                return
        except (ValueError, OSError, RuntimeError, CoreBridgeUnavailable):
            pass
        time.sleep(0.25)
    pytest.fail(message)


@pytest.fixture
def isolated_home(monkeypatch):
    if not os.environ.get("SERVERFS_MANAGED_ACCEPTANCE_BASE"):
        pytest.skip("explicit disposable Docker/systemd acceptance opt-in required")
    # The real operator HOME can have group-writable ancestors. Never chmod
    # those directories to make the fixture pass. A short private path also
    # respects the native AF_UNIX socket pathname limit.
    with tempfile.TemporaryDirectory(prefix="sf28-") as value:
        home = Path(value)
        monkeypatch.setenv("HOME", value)
        monkeypatch.setenv(
            "XDG_RUNTIME_DIR", os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
        )
        for relative in (
            ".config",
            ".config/serverfs-agent-bridge",
            ".config/serverfs-agent-bridge/instances",
            ".local",
            ".local/share",
            ".local/share/serverfs-agent-bridge",
            ".local/share/serverfs-agent-bridge/instances",
        ):
            (home / relative).mkdir(mode=0o700)
        yield home


def _shared_update_acceptance(
    root,
    operator,
    peer,
    policy,
    fixture_service,
    signed,
    bridge_python,
    tmp_path,
    unit_template,
    *,
    formal=False,
    crash_after=None,
):
    from contextlib import ExitStack

    from serverfs_mcp.agent_lifecycle import render_request_from_config
    from serverfs_mcp.core_bridge_client_v2 import CoreBridgeClientV2, CoreBridgeRemoteError
    from serverfs_mcp.instance_operator import _private_bytes, _publish
    from serverfs_mcp.managed_activation import (
        ActivationFailed,
        ActivationRecord,
        apply_shared_activation,
        hold_activation,
        read_record,
    )
    from serverfs_mcp.managed_http_probe import verify_owned_core
    from serverfs_mcp.managed_policy_input import capture_policy
    from serverfs_mcp.native_config import parse_managed_config

    from serverfs_agent_bridge.config import BridgeConfig
    from serverfs_agent_bridge.linux_managed_owner_process import (
        capture_running_owner,
        require_owner_stopped,
    )
    from serverfs_agent_bridge.linux_managed_owner_update import _hold_existing_leases
    from serverfs_agent_bridge.linux_managed_shared_update import (
        capture_shared_update,
        discover_shared_attachments,
        publish_stopped_shared_update,
        require_shared_idle,
        shared_service_action,
    )
    from serverfs_agent_bridge.linux_managed_stop_proof import (
        capture_owner_stop_context,
        issue_owner_stop_proof,
    )
    from serverfs_agent_bridge.linux_v0250_provision import provision
    from serverfs_agent_bridge.managed_owner_gate import generation_revision
    from serverfs_agent_bridge.managed_owner_state import INSTALLATION
    from serverfs_agent_bridge.managed_shared_owner_state import read_shared_owner_state
    from serverfs_agent_bridge.render_config import build_policy_document

    bridge_id = operator.bridge_id
    primary_id = operator.identity.instance_id
    peer_id = peer.identity.instance_id
    ops = {primary_id: operator, peer_id: peer}
    state = root / "bridge/state"
    initial = read_shared_owner_state(root, bridge_id=bridge_id)
    installed = (root / INSTALLATION).read_bytes()

    def binding(core_id):
        return json.loads(
            _private_bytes(
                root / "core-bindings" / core_id,
                "core-bridge-binding.json",
                mode=0o400,
            )
        )

    old = {i: binding(i) for i in ops}
    old_peer_grant = next(g for g in initial.expected_grants() if g.core_id == peer_id)
    peer_container = peer._container()["Id"]
    peer_policy = capture_policy(peer.root)
    narrowed = (
        policy.replace("read_only = false", "read_only = true")
        .replace("agent_mode = 'workspace-write'", "agent_mode = 'review'")
        .replace("agent_runtimes = ['claude']", "agent_runtimes = []")
    )
    _private(root / "serverfs.toml", narrowed)
    _private(operator.config_path(), narrowed)
    _private(
        root / "attachments.json",
        json.dumps(
            {
                "attachments": [
                    {"core_id": a.core_id, "aliases": list(a.aliases), "methods": ["bridge.ping"]}
                    for a in initial.prepared_attachments
                ]
            }
        ),
    )

    # Reject incomplete/foreign/duplicate inventory before any lifecycle action.
    attachment_file = root / "attachments.json"
    valid = attachment_file.read_text()
    rows = json.loads(valid)["attachments"]
    prior_gate = read_record(state)
    prior_ids = {i: op._container()["Id"] for i, op in ops.items()}
    for invalid in (
        rows[:-1],
        [*rows, rows[0]],
        [{**rows[0], "core_id": "foreign-core"}, *rows[1:]],
        [{**rows[0], "aliases": []}, *rows[1:]],
        [{**rows[0], "methods": ["bridge.ping", "foreign.method"]}, *rows[1:]],
    ):
        _private(attachment_file, json.dumps({"attachments": invalid}))
        with pytest.raises(ValueError):
            discover_shared_attachments(root, bridge_id=bridge_id)
    revoked_rows = [{**rows[0], "aliases": [], "methods": []}, *rows[1:]]
    _private(attachment_file, json.dumps({"attachments": revoked_rows}))
    revoked = {
        item.core_id: item for item in discover_shared_attachments(root, bridge_id=bridge_id)
    }
    assert revoked[rows[0]["core_id"]].aliases == ()
    assert not revoked[rows[0]["core_id"]].methods
    _private(attachment_file, valid)
    attachment_file.chmod(0o644)
    with pytest.raises(ValueError):
        discover_shared_attachments(root, bridge_id=bridge_id)
    attachment_file.chmod(0o600)
    foreign = root / "core-bindings" / "foreign-core"
    foreign.mkdir(mode=0o700)
    try:
        with pytest.raises(ValueError):
            discover_shared_attachments(root, bridge_id=bridge_id)
    finally:
        foreign.rmdir()
    assert read_record(state) == prior_gate
    assert all(
        op._container()["Id"] == prior_ids[i] and op._container()["State"]["Running"]
        for i, op in ops.items()
    )
    print("SHARED_ATTACHMENT_PREFLIGHT_REFUSALS=PASS", flush=True)

    # The independent operator discovers all native Core installations through
    # the pinned Bridge worker. It must not use the test's ops dictionary as
    # the authoritative attachment list or modify any running component.
    from serverfs_mcp.linux_shared_owner_operator import LinuxSharedOwnerOperator
    from serverfs_mcp.managed_operator import OperatorRefusal

    manager = LinuxSharedOwnerOperator(bridge_id, base=operator.base)
    protected = {
        path: path.read_bytes()
        for path in (
            root / INSTALLATION,
            root / "owner-scope.json",
            root / "config.json",
            state / "activation.json",
            state / "core-grants.json",
            *(op.derived / "activation.json" for op in ops.values()),
            *(op.derived / "core.json" for op in ops.values()),
            *(op.root / "compose.json" for op in ops.values()),
        )
    }
    before = {
        i: (op._container()["Id"], op._container()["State"]["StartedAt"]) for i, op in ops.items()
    }
    prepared = manager.validate()
    assert set(prepared.cores) == set(ops)
    assert prepared.generation == initial.prepared_generation
    assert prepared.next_generation != prepared.generation
    assert prepared.owner_change_required
    assert prepared.plans[primary_id].recreate_core
    assert not prepared.plans[peer_id].recreate_core
    # Native installation inventory must independently agree with the
    # retained owner ledger, even when its own request is complete.
    extra = operator.base / "foreign-core"
    extra.mkdir(mode=0o700)
    try:
        _private(extra / ".env", operator.raw.decode())
        with pytest.raises(OperatorRefusal, match="OWNER_AUTH_REQUIRED"):
            manager.validate()
    finally:
        (extra / ".env").unlink()
        extra.rmdir()
    assert all(p.read_bytes() == value for p, value in protected.items())
    assert all(
        (op._container()["Id"], op._container()["State"]["StartedAt"]) == before[i]
        for i, op in ops.items()
    )
    print("SHARED_OWNER_NATIVE_MANAGER_PREFLIGHT=PASS", flush=True)

    # Independent real managed Bridge with its own policy, credentials, state
    # and systemd unit; never address a production service in this fixture.
    suffix = secrets.token_hex(5)
    other_id, other_core = "v28u-" + suffix, "v28x-" + suffix
    other_root = root.parent / other_id
    other_state = other_root / "bridge/state"
    other_unit = "serverfs-v28-independent-fixture-" + suffix + ".service"
    other_work = tmp_path / "independent"
    other_work.mkdir()
    assert not other_root.exists()
    assert _ctl("show", other_unit, "--property=LoadState", "--value") == "not-found"
    other_doc = build_policy_document(
        render_request_from_config(
            *parse_managed_config(
                narrowed.split("[[workdirs]]", 1)[0].encode()
                + f"[[workdirs]]\nalias = 'Other'\npath = '{other_work}'\n"
                "read_only = true\nagent_mode = 'review'\nagent_runtimes = []\n".encode()
            )
        )
    )
    other_doc.update(
        bridge_id=other_id,
        protocol_mode="v2",
        state_dir=str(other_state),
        lock_dir=str(other_root / "bridge/locks"),
        socket_path=str(other_root / "bridge/run/bridge.sock"),
        allowed_peer_uid=os.getuid(),
        allowed_peer_gid=os.getgid(),
    )
    other_source = tmp_path / "independent-owner.json"
    _private(other_source, json.dumps(other_doc))
    provision(
        {
            "bridge_id": other_id,
            "root": str(other_root),
            "bridge_config": str(other_source),
            "expected_uid": os.getuid(),
            "expected_gid": os.getgid(),
            "cores": [
                {
                    "instance_id": other_core,
                    "workdirs": [
                        {
                            "alias": "Other",
                            "host_path": str(other_work),
                            "container_path": "/workdirs/01",
                        }
                    ],
                    "methods": ["bridge.ping"],
                }
            ],
            "existing_writable_roots": [],
        },
        managed_owned=False,
        managed_shared=True,
    )
    other_binding = json.loads(
        (other_root / "core-bindings" / other_core / "core-bridge-binding.json").read_text()
    )
    other_gen = other_binding["generation"]
    other_client = CoreBridgeClientV2(
        other_root / "bridge/run/bridge.sock",
        bridge_id=other_id,
        core_id=other_core,
        key_id=other_binding["key_id"],
        secret=bytes.fromhex(other_binding["secret_hex"]),
        workdir_alias="Other",
        policy_revision=other_binding["workdirs"][0]["policy_revision"],
        managed_generation=other_gen,
        timeout_seconds=3,
    )
    other_started = False
    try:
        with hold_activation(other_state) as write:
            write(ActivationRecord("authorized", generation_revision(other_gen), other_gen))
            other_started = True
            _run(
                "systemd-run",
                "--user",
                "--unit",
                other_unit,
                "--property=Type=exec",
                "--property=KillMode=control-group",
                "--property=SendSIGKILL=yes",
                "--property=Delegate=no",
                "--setenv=HOME=" + str(Path.home()),
                str(bridge_python),
                "-I",
                "-B",
                "-m",
                "serverfs_agent_bridge.main",
                "--config",
                str(other_root / "config.json"),
            )
            _wait(
                lambda: asyncio.run(other_client.call("bridge.ping", {})) == {"status": "ok"},
                "independent owner readiness missing",
            )
            write(ActivationRecord("applied", generation_revision(other_gen), other_gen))
        other_identity = _ctl("show", other_unit, "--property=MainPID,InvocationID,ActiveState")
        other_files = {
            path: path.read_bytes()
            for path in (
                other_root / "config.json",
                other_root / INSTALLATION,
                other_state / "core-grants.json",
                other_state / "activation.json",
            )
        }

        def verify_independent():
            assert _ctl("show", other_unit, "--property=MainPID,InvocationID,ActiveState") == (
                other_identity
            )
            assert all(p.read_bytes() == raw for p, raw in other_files.items())
            assert asyncio.run(other_client.call("bridge.ping", {})) == {"status": "ok"}

        if crash_after is not None:
            # Hard death in a fresh CLI process at a real durable journal
            # publication, not an exception handled by the coordinator.
            # The fixture worker, native service, Docker and HTTP/IPC are real.
            import signal
            import urllib.error
            import urllib.request

            from serverfs_mcp.managed_activation import read_shared_commit, read_shared_probe_token

            assert crash_after in {"owner", "last-core", "committed"}
            committed = crash_after == "committed"
            boundary = (
                root / "bridge/run"
                if committed
                else state
                if crash_after == "owner"
                else ops[sorted(ops)[-1]].derived
            )
            child_code = """
import contextlib, os, signal, sys
from pathlib import Path
from serverfs_mcp import managed_activation as activation
from serverfs_mcp.cli import main
target = Path(sys.argv[1])
bridge, boundary = sys.argv[2:4]
root = Path.home()
assert root.name.startswith('sf28-') and target.is_relative_to(root)
assert bridge.startswith('v28b-')
original = activation.hold_activation
@contextlib.contextmanager
def wrapped(directory, *args, **kwargs):
    with original(directory, *args, **kwargs) as write:
        def publish(record):
            write(record)
            if directory == target and record.phase == 'applied':
                print('NATIVE_JOURNAL_CRASH_BOUNDARY', flush=True)
                os.kill(os.getpid(), signal.SIGKILL)
        yield publish
if boundary == 'committed':
    original_commit = activation.write_shared_commit
    def commit(directory, record):
        original_commit(directory, record)
        if directory == target and record.phase == 'committed':
            print('NATIVE_JOURNAL_CRASH_BOUNDARY', flush=True)
            os.kill(os.getpid(), signal.SIGKILL)
    activation.write_shared_commit = commit
else:
    activation.hold_activation = wrapped
raise SystemExit(main(['owner', 'restart', '--bridge-id', bridge]))
"""
            result = subprocess.run(
                [sys.executable, "-B", "-c", child_code, str(boundary), bridge_id, crash_after],
                capture_output=True,
                text=True,
                timeout=180,
                close_fds=True,
            )
            assert result.returncode == -signal.SIGKILL, "formal restart did not hit crash boundary"
            assert "NATIVE_JOURNAL_CRASH_BOUNDARY" in result.stdout
            marker = read_shared_commit(root / "bridge/run")
            assert marker.phase == ("committed" if committed else "pending")
            assert marker.core_ids == tuple(sorted(ops))
            assert read_record(state).phase == "applied"
            if crash_after == "owner":
                assert all(read_record(op.derived).phase == "authorized" for op in ops.values())
            else:
                assert all(read_record(op.derived).phase == "applied" for op in ops.values())
            _, probe = read_shared_probe_token(root / "bridge/run")
            frozen = {
                p: p.read_bytes()
                for p in (
                    state / "activation.json",
                    root / "bridge/run/shared-commit.json",
                    *(op.derived / "activation.json" for op in ops.values()),
                )
            }
            # Processes actually remain running after the manager is killed.
            # Test public authentication as well as the abandoned private probe.
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            for i, op in ops.items():
                assert op._container()["State"]["Running"]
                if committed:
                    candidate = op._capture()
                    assert verify_owned_core(
                        op.port, op.deployment["SERVERFS_HTTP_API_KEY"], candidate.workdirs
                    )
                    assert op.status()["configuration_state"] == "applied"
                denied_headers = [{"X-ServerFS-Managed-Probe": probe}]
                if not committed:
                    denied_headers.append({})
                for extra_headers in denied_headers:
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{op.port}/mcp",
                        data=json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "id": 1,
                                "method": "tools/call",
                                "params": {"name": "list_workdirs", "arguments": {}},
                            }
                        ).encode(),
                        headers={
                            "Authorization": "Bearer " + op.deployment["SERVERFS_HTTP_API_KEY"],
                            "Content-Type": "application/json",
                            "Accept": "application/json, text/event-stream",
                            "MCP-Protocol-Version": "2026-07-28",
                            **extra_headers,
                        },
                        method="POST",
                    )
                    with pytest.raises(urllib.error.HTTPError) as error:
                        opener.open(req, timeout=5)
                    assert error.value.code == 503
                    error.value.close()
                current = binding(i)
                alias = "Repo" if i == primary_id else "Revoked"
                assert current["generation"] != old[i]["generation"]
                with pytest.raises(CoreBridgeRemoteError, match="CORE_NOT_AUTHORIZED"):
                    asyncio.run(signed(old[i], alias).call("bridge.ping", {}))
                if committed:
                    assert asyncio.run(signed(current, alias).call("bridge.ping", {})) == {
                        "status": "ok"
                    }
                else:
                    with pytest.raises(CoreBridgeRemoteError, match="CORE_NOT_AUTHORIZED"):
                        asyncio.run(signed(current, alias).call("bridge.ping", {}))
                with pytest.raises(CoreBridgeRemoteError, match="CORE_NOT_AUTHORIZED"):
                    asyncio.run(
                        signed(current, alias).call(
                            "bridge.ping",
                            {"managed_probe_token": probe},
                        )
                    )
            # The independently installed Bridge worker must itself reject
            # pending topology; do not rely on the later Core HTTP check.
            from serverfs_agent_bridge.linux_managed_attachment import inspect_attachment

            if not committed:
                with pytest.raises(OperatorRefusal, match="OWNER_AUTH_REQUIRED"):
                    manager._inventory()
                for i, op in ops.items():
                    candidate = op._capture()
                    with pytest.raises(ValueError, match="owner activation"):
                        inspect_attachment(
                            bridge_id,
                            i,
                            render_request_from_config(candidate.workdirs, candidate.settings),
                            shared=True,
                        )
                print("SHARED_PENDING_OWNER_AND_ATTACHMENT_PREFLIGHT_REFUSED=PASS", flush=True)
            # Fresh manager has no inherited locks or stop evidence; read-only
            # validate must refuse without repairing journals or stopping peers.
            fresh = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-m",
                    "serverfs_mcp.cli",
                    "owner",
                    "validate",
                    "--bridge-id",
                    bridge_id,
                ],
                capture_output=True,
                text=True,
                timeout=90,
                close_fds=True,
            )
            report = json.loads(fresh.stdout)
            if committed:
                assert fresh.returncode == 0 and report["configuration_state"] == "applied"
            else:
                assert fresh.returncode != 0 and report["outcome"] == "refused"
            assert all(p.read_bytes() == raw for p, raw in frozen.items())
            verify_independent()
            if committed:
                print("SHARED_NATIVE_HARD_CRASH_COMMITTED_ADMITTED=PASS", flush=True)
            else:
                print(f"SHARED_NATIVE_HARD_CRASH_{crash_after.upper()}_FENCED=PASS", flush=True)
            return

        if formal:
            from contextlib import redirect_stdout
            from io import StringIO

            from serverfs_mcp.cli import main as cli_main

            for operation in ("status", "validate"):
                output = StringIO()
                with redirect_stdout(output):
                    code = cli_main(["owner", operation, "--bridge-id", bridge_id, "--json"])
                observed = json.loads(output.getvalue())
                assert code == 0, observed
                assert observed["configuration_state"] == "pending"
                assert observed["operation"] == operation
                assert bool(observed["affected_components"]) == (operation == "validate")
                assert all(c["state"] == "ready" for c in observed["components"])
            assert all(p.read_bytes() == value for p, value in protected.items())
            assert all(
                (op._container()["Id"], op._container()["State"]["StartedAt"]) == before[i]
                for i, op in ops.items()
            )
            assert manager.status().invocation == prepared.invocation
            print("SHARED_OWNER_READ_ONLY_CLI_PENDING=PASS", flush=True)

            # A real held owner lease must not block observation or authorize
            # any lifecycle mutation. Use only this fixture's existing locks.
            with _hold_existing_leases(
                BridgeConfig.from_document(json.loads((root / "config.json").read_bytes())),
                initial,
            ):
                for operation in ("status", "validate", "restart"):
                    output = StringIO()
                    with redirect_stdout(output):
                        code = cli_main(["owner", operation, "--bridge-id", bridge_id, "--json"])
                    observed = json.loads(output.getvalue())
                    if operation == "status":
                        assert code == 0 and observed["configuration_state"] == "pending"
                        assert all(c["state"] == "ready" for c in observed["components"])
                    else:
                        assert code != 0 and observed["outcome"] == "refused"
                assert all(p.read_bytes() == value for p, value in protected.items())
                assert all(binding(i) == old[i] for i in ops)
                assert all(
                    (op._container()["Id"], op._container()["State"]["StartedAt"]) == before[i]
                    for i, op in ops.items()
                )
                assert manager.status().invocation == prepared.invocation
                verify_independent()
            print("SHARED_OWNER_HELD_LEASE_STATUS_AND_REFUSAL=PASS", flush=True)
            output = StringIO()
            with redirect_stdout(output):
                code = cli_main(["owner", "restart", "--bridge-id", bridge_id, "--json"])
            envelope = json.loads(output.getvalue())
            assert code == 0, envelope
            assert envelope["operation"] == "restart"
            assert envelope["configuration_state"] == "applied"
            assert {c["id"] for c in envelope["components"]} == {bridge_id, *ops}
            assert all(c["state"] == "ready" for c in envelope["components"])
            assert read_record(state).phase == "applied"
            observed = manager.status()
            assert not observed.configuration_changed
            assert observed.invocation != prepared.invocation
            assert observed.generation == manager.validate().generation
            print("SHARED_OWNER_READ_ONLY_CLI_APPLIED=PASS", flush=True)
            applied = read_shared_owner_state(root, bridge_id=bridge_id)
            for i, op in ops.items():
                current = binding(i)
                assert current["generation"] == applied.prepared_generation
                assert current["generation"] != old[i]["generation"]
                for key in ("core_id", "key_id", "secret_hex"):
                    assert current[key] == old[i][key]
                alias = "Repo" if i == primary_id else "Revoked"
                with pytest.raises(CoreBridgeRemoteError, match="CORE_NOT_AUTHORIZED"):
                    asyncio.run(signed(old[i], alias).call("bridge.ping", {}))
                assert asyncio.run(signed(current, alias).call("bridge.ping", {})) == {
                    "status": "ok"
                }
                assert op.status()["configuration_state"] == "applied"
            with pytest.raises(CoreBridgeRemoteError, match="CORE_NOT_AUTHORIZED"):
                asyncio.run(signed(binding(primary_id)).call("runtime.list", {}))
            assert all(b.read_only for b in operator._previous(operator._container()))
            assert operator._container()["Id"] != prior_ids[primary_id]
            assert peer._container()["Id"] == peer_container
            assert capture_policy(peer.root) == peer_policy
            assert (root / INSTALLATION).read_bytes() == installed
            assert next(g for g in applied.expected_grants() if g.core_id == peer_id) == (
                old_peer_grant
            )
            verify_independent()
            print("SHARED_OWNER_FORMAL_CLI_RESTART=PASS", flush=True)
            print("SHARED_FORMAL_RESTART_ISOLATION=PASS", flush=True)
            return

        from serverfs_agent_bridge.linux_managed_start_fence import (
            OWNER_STOP_PROOF,
            RECEIPT,
            hold_start_fence,
            read_start_generation,
        )
        from serverfs_agent_bridge.managed_owner_gate import _directory

        def native_start_marker(running):
            with _directory(state) as parent:
                record = read_start_generation(parent)
            with pytest.raises(ValueError, match="owner start fence busy"):
                with hold_start_fence(state):
                    pytest.fail("live native Owner did not retain its execution fence")
            fields = (
                Path(f"/proc/{running.main_pid}/stat")
                .read_text(encoding="ascii")
                .rpartition(") ")[2]
                .split()
            )
            assert record["pid"] == running.main_pid
            assert record["start_ticks"] == fields[19]
            assert record["boot_id"] == (
                Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
            )
            assert not (state / RECEIPT).exists()
            assert not (state / OWNER_STOP_PROOF).exists()
            return record

        with ExitStack() as processes:
            running = processes.enter_context(capture_running_owner(bridge_id))
            start_marker = native_start_marker(running)
            print("SHARED_REAL_OWNER_START_IDENTITY=PASS", flush=True)
            print("SHARED_REAL_OWNER_LIFETIME_FENCE=PASS", flush=True)

            def transition(*, recovery, fail):
                nonlocal running, start_marker
                generation = secrets.token_hex(16)
                prior = read_shared_owner_state(root, bridge_id=bridge_id)
                phase = "failed" if recovery else "applied"
                assert read_record(state).phase == phase
                assert all(read_record(op.derived).phase == phase for op in ops.values())
                if recovery:
                    require_owner_stopped(running)

                def capture():
                    return (
                        capture_policy(root),
                        _private_bytes(root, "attachments.json"),
                        {i: op._capture() for i, op in ops.items()},
                    )

                inputs = capture()
                snapshot, _, candidates = inputs
                request = render_request_from_config(*parse_managed_config(snapshot.raw))
                attachments = discover_shared_attachments(root, bridge_id=bridge_id)
                requests = {
                    i: render_request_from_config(c.workdirs, c.settings)
                    for i, c in candidates.items()
                }
                args = dict(
                    owner_request=request,
                    attachments=attachments,
                    core_requests=requests,
                    generation=generation,
                    recovery=recovery,
                )
                update = capture_shared_update(root, bridge_id=bridge_id, **args)
                config = BridgeConfig.from_document(update.old_config)
                require_shared_idle(config, update)
                with _hold_existing_leases(config, prior):
                    pass
                assert set(update.plan.affected_core_ids) == set(ops)
                plans, old_ids, slots = {}, {}, {}
                for i, op in ops.items():
                    op._image_check()
                    op._network_check()
                    record = op._container()
                    assert record["State"]["Running"] is not recovery
                    old_ids[i] = record["Id"]
                    slots[i] = {
                        x["alias"]: x["workdir_path"] for x in update.old_bindings[i]["workdirs"]
                    }
                    plans[i] = op._plan_candidate(
                        candidates[i],
                        op._previous(record),
                        {
                            "slots": slots[i],
                            "generation": prior.prepared_generation,
                            "next_generation": generation,
                        },
                    )
                    op._validate_compose(plans[i])
                first = True

                def capture_locked():
                    nonlocal first
                    observed = capture()
                    if first:
                        assert discover_shared_attachments(root, bridge_id=bridge_id) == attachments
                        assert capture_shared_update(root, bridge_id=bridge_id, **args) == update
                        assert all(read_record(op.derived).phase == phase for op in ops.values())
                        assert read_record(state).phase == phase
                        first = False
                    return observed

                def stop_core(i):
                    op = ops[i]
                    record = op._container()
                    op._previous(record)
                    if record["State"]["Running"]:
                        op._docker("stop", "-t", "10", record["Id"])
                    assert not op._container()["State"]["Running"]

                stop_contexts = []

                def stop_owner():
                    if _ctl("show", running.unit, "--property=ActiveState", "--value") == "active":
                        assert _ctl("show", running.unit, "--property=InvocationID", "--value") == (
                            running.invocation
                        )
                        gate = read_record(state)
                        if gate.phase == "failed":
                            from serverfs_agent_bridge import linux_managed_owner_update

                            original_service_action = linux_managed_owner_update._service_action

                            def fixture_service_action(
                                _bridge_id, action, *, require_disabled=False
                            ):
                                if action is None:
                                    from serverfs_agent_bridge import linux_managed_owner_process

                                    if (
                                        linux_managed_owner_process._show(running.unit)[
                                            "ActiveState"
                                        ]
                                        == "inactive"
                                    ):
                                        linux_managed_owner_process.require_inactive_owner(
                                            bridge_id
                                        )
                                    else:
                                        with linux_managed_owner_process.capture_running_owner(
                                            bridge_id
                                        ) as observed:
                                            assert observed.invocation == running.invocation
                                else:
                                    fixture_service(action)

                            linux_managed_owner_update._service_action = fixture_service_action
                            try:
                                shared_service_action(
                                    bridge_id,
                                    "stop",
                                    generation=generation,
                                    transaction=gate.transaction,
                                )
                            except Exception as exc:
                                print(
                                    f"SHARED_SERVICE_STOP_ERROR={type(exc).__name__}:{exc}",
                                    flush=True,
                                )
                                raise
                            finally:
                                linux_managed_owner_update._service_action = original_service_action
                            require_owner_stopped(running)
                            assert (state / OWNER_STOP_PROOF).is_file()
                            print("SHARED_REAL_OWNER_STOP_PROOF_ISSUED=PASS", flush=True)
                        else:
                            context = processes.enter_context(
                                capture_owner_stop_context(
                                    bridge_id,
                                    state,
                                    generation=generation,
                                    transaction=gate.transaction,
                                )
                            )
                            assert context.running.invocation == running.invocation
                            fixture_service("stop")
                            require_owner_stopped(context.running)
                            stop_contexts.append(context)
                    else:
                        require_owner_stopped(running)

                def publish(value, transaction):
                    assert value == inputs
                    assert all(not op._container()["State"]["Running"] for op in ops.values())
                    assert (
                        publish_stopped_shared_update(
                            root,
                            expected=update,
                            transaction=transaction,
                            evidence=running,
                            **{
                                key: args[key]
                                for key in (
                                    "owner_request",
                                    "attachments",
                                    "core_requests",
                                    "recovery",
                                )
                            },
                        )
                        == update.prepared
                    )
                    for i, op in ops.items():
                        _publish(op.derived, "core.json", plans[i].payload)
                        _publish(op.root, "compose.json", op._validate_compose(plans[i]).encode())
                    if stop_contexts and stop_contexts[-1].transaction == transaction:
                        try:
                            issue_owner_stop_proof(stop_contexts[-1])
                        except Exception as exc:
                            print(
                                f"SHARED_STOP_PROOF_ISSUE_ERROR={type(exc).__name__}:{exc}",
                                flush=True,
                            )
                            raise
                        print("SHARED_REAL_OWNER_STOP_PROOF_ISSUED=PASS", flush=True)

                def start_owner():
                    nonlocal running, start_marker
                    fixture_service("start")
                    running = processes.enter_context(capture_running_owner(bridge_id))

                    def marker_advanced():
                        with _directory(state) as parent:
                            return (
                                read_start_generation(parent)["token"] != start_marker["token"]
                                and not (state / RECEIPT).exists()
                            )

                    _wait(marker_advanced, "new Shared owner start marker missing")
                    marker = native_start_marker(running)
                    assert marker["token"] != start_marker["token"]
                    start_marker = marker
                    assert not (state / OWNER_STOP_PROOF).exists()
                    print("SHARED_REAL_OWNER_START_FENCE=PASS", flush=True)
                    print("SHARED_REAL_OWNER_STOP_PROOF_INVALIDATED=PASS", flush=True)
                    _wait(
                        lambda: all(
                            op._signed_owner_ready(generation, slots[i]) for i, op in ops.items()
                        ),
                        "new Shared owner readiness missing",
                    )

                verifications = 0

                def verify_owner(revision):
                    nonlocal verifications
                    verifications += 1
                    assert revision == generation_revision(generation)
                    assert _ctl("show", running.unit, "--property=InvocationID", "--value") == (
                        running.invocation
                    )
                    assert all(
                        op._signed_owner_ready(generation, slots[i]) for i, op in ops.items()
                    )
                    verify_independent()
                    # Inject failure only after real owner and both real Core
                    # readiness proofs, not by mocking native operations.
                    return not (fail and verifications == 2)

                def start_core(i):
                    op, plan = ops[i], plans[i]
                    assert op._container()["Id"] == old_ids[i]
                    compose = op._validate_compose(plan)
                    assert _private_bytes(op.root, "compose.json") == compose.encode()
                    if plan.recreate_core:
                        op._compose(
                            "up",
                            "-d",
                            "--no-deps",
                            "--no-build",
                            "--pull",
                            "never",
                            "--force-recreate",
                            "serverfs-mcp",
                            document=compose,
                        )
                    else:
                        op._docker("start", old_ids[i])

                def verify_core(i, revision):
                    from serverfs_mcp.managed_activation import read_shared_probe_token

                    op, plan = ops[i], plans[i]
                    assert revision == plan.revision
                    _, probe_token = read_shared_probe_token(root / "bridge/run")
                    _wait(
                        lambda: (
                            op._anonymous_401()
                            and verify_owned_core(
                                op.port,
                                op.deployment["SERVERFS_HTTP_API_KEY"],
                                candidates[i].workdirs,
                                probe_token=probe_token,
                            )
                        ),
                        "new Shared Core readiness missing",
                    )
                    record = op._container()
                    assert record["State"]["Running"] and op._receipt(record) == revision
                    assert op._previous(record) == plan.bindings
                    assert (record["Id"] != old_ids[i]) == plan.recreate_core
                    return op._signed_owner_ready(generation, slots[i])

                def apply():
                    return apply_shared_activation(
                        {i: op.derived for i, op in ops.items()},
                        state,
                        commit_directory=root / "bridge/run",
                        capture=capture_locked,
                        revisions_of=lambda _: (
                            {i: p.revision for i, p in plans.items()},
                            generation_revision(generation),
                        ),
                        stop_core=stop_core,
                        stop_owner=stop_owner,
                        publish=publish,
                        start_owner=start_owner,
                        verify_owner=verify_owner,
                        start_core=start_core,
                        verify_core=verify_core,
                    )

                if fail:
                    with pytest.raises(ActivationFailed, match="final readiness"):
                        apply()
                    assert verifications == 2
                    assert read_record(state).phase == "failed"
                    assert all(
                        read_record(op.derived).phase == "failed"
                        and not op._container()["State"]["Running"]
                        for op in ops.values()
                    )
                    require_owner_stopped(running)
                    assert not (root / "bridge/run/bridge.sock").exists()
                    print("SHARED_UPDATE_FAILED_FENCED_AND_STOPPED=PASS", flush=True)
                else:
                    result = apply()
                    assert set(result) == set(ops)
                    assert all(not r.configuration_changed for r in result.values())
                    assert read_record(state).phase == "applied"
                    assert all(
                        op.status()["configuration_state"] == "applied" for op in ops.values()
                    )
                    print("SHARED_UPDATE_FRESH_GENERATION_APPLIED=PASS", flush=True)
                verify_independent()
                assert read_shared_owner_state(root, bridge_id=bridge_id) == update.prepared
                assert (root / INSTALLATION).read_bytes() == installed
                assert capture_policy(peer.root) == peer_policy
                assert peer._container()["Id"] == peer_container
                return {i: binding(i) for i in ops}

            failed = transition(recovery=False, fail=True)
            assert (state / OWNER_STOP_PROOF).is_file()
            # Prove that the durable receipt remains independently verifiable
            # after systemd has garbage-collected the inactive Unit object.
            time.sleep(65)
            from serverfs_agent_bridge import linux_managed_stop_proof

            manager = linux_managed_stop_proof._manager_identity()
            unloaded = subprocess.run(
                [
                    "busctl",
                    "--user",
                    "--no-pager",
                    "call",
                    manager[3],
                    "/org/freedesktop/systemd1",
                    "org.freedesktop.systemd1.Manager",
                    "GetUnit",
                    "s",
                    running.unit,
                ],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            assert unloaded.returncode != 0
            assert unloaded.stderr.strip() == f"Call failed: Unit {running.unit} not loaded."
            print("SHARED_OWNER_STOP_PROOF_UNIT_GC=PASS", flush=True)
            failed_gate = read_record(state)
            failed_generation = read_shared_owner_state(
                root, bridge_id=bridge_id
            ).prepared_generation
            repo = Path(__file__).resolve().parents[3]
            env = os.environ.copy()
            env["PYTHONPATH"] = os.pathsep.join(
                [
                    str(repo / "linux/src"),
                    str(repo / "linux/agent_bridge/src"),
                    env.get("PYTHONPATH", ""),
                ]
            )
            script = """
import sys
from pathlib import Path
from serverfs_agent_bridge import (
    linux_managed_owner_process,
    linux_managed_shared_update,
    linux_managed_stop_proof,
)
state_dir = Path(sys.argv[1])
bridge_id, generation, transaction = sys.argv[2:5]
unit, unit_template = sys.argv[5], Path(sys.argv[6])
def fixture_unit(identifier):
    if identifier != bridge_id:
        raise ValueError("foreign fixture owner")
    return unit
def fixture_template(identifier):
    if identifier != bridge_id:
        raise ValueError("foreign fixture unit template")
    return unit_template
linux_managed_owner_process.owner_unit_name = fixture_unit
linux_managed_stop_proof._owner_unit_template_path = fixture_template
with linux_managed_shared_update._hold_stopped_shared_scope(
    state_dir.parents[1], bridge_id=bridge_id, generation=generation
):
    linux_managed_stop_proof.verify_owner_stop_proof(
        state_dir, bridge_id, generation=generation, transaction=transaction
    )
"""

            def independent_verify():
                return subprocess.run(
                    [
                        str(bridge_python),
                        "-B",
                        "-c",
                        script,
                        str(state),
                        bridge_id,
                        failed_generation,
                        failed_gate.transaction,
                        running.unit,
                        str(unit_template),
                    ],
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                    env=env,
                    close_fds=True,
                    cwd=repo,
                )

            with ExitStack() as locks:
                for core_id in sorted(ops):
                    locks.enter_context(hold_activation(ops[core_id].derived))
                locks.enter_context(hold_activation(state))
                failed_owner = read_shared_owner_state(root, bridge_id=bridge_id)
                failed_config = BridgeConfig.from_document(
                    json.loads((root / "config.json").read_text(encoding="utf-8"))
                )
                original_proof = (state / OWNER_STOP_PROOF).read_bytes()
                with _hold_existing_leases(failed_config, failed_owner):
                    result = independent_verify()
                    assert result.returncode != 0
                    assert "writer lease remains held" in result.stderr
                print("SHARED_STOPPED_SCOPE_HELD_LEASE_REFUSED=PASS", flush=True)
                guard = failed_config.lock_dir / "active" / "fixture-unresolved.json"
                assert not guard.exists()
                _private(guard, "{}")
                try:
                    result = independent_verify()
                    assert result.returncode != 0
                    assert "owner recovery guard is unresolved" in result.stderr
                    assert guard.read_text(encoding="utf-8") == "{}"
                finally:
                    guard.unlink()
                print("SHARED_STOPPED_SCOPE_GUARD_REFUSED=PASS", flush=True)
                assert (state / OWNER_STOP_PROOF).read_bytes() == original_proof
                result = independent_verify()
                assert result.returncode == 0, result.stderr
            print("SHARED_OWNER_STOP_PROOF_INDEPENDENT_VERIFY=PASS", flush=True)
            # Deliberately NOT a stop-proof receipt: a private fixture sentinel
            # tests invalidation on the next real Bridge start only.
            with hold_start_fence(state) as parent:
                assert read_start_generation(parent) == start_marker
                _private(
                    state / RECEIPT,
                    json.dumps({"fixture_only": True, "start": start_marker}),
                )
            current = transition(recovery=True, fail=False)
            assert not (state / RECEIPT).exists()
            print("SHARED_REAL_OWNER_STALE_SENTINEL_INVALIDATED=PASS", flush=True)
            for i in ops:
                assert (
                    len({old[i]["generation"], failed[i]["generation"], current[i]["generation"]})
                    == 3
                )
                for key in ("core_id", "key_id", "secret_hex"):
                    assert old[i][key] == failed[i][key] == current[i][key]
                alias = "Repo" if i == primary_id else "Revoked"
                for obsolete in (old[i], failed[i]):
                    with pytest.raises(CoreBridgeRemoteError, match="CORE_NOT_AUTHORIZED"):
                        asyncio.run(signed(obsolete, alias).call("bridge.ping", {}))
                assert asyncio.run(signed(current[i], alias).call("bridge.ping", {})) == {
                    "status": "ok"
                }
            with pytest.raises(CoreBridgeRemoteError, match="CORE_NOT_AUTHORIZED"):
                asyncio.run(signed(current[primary_id]).call("runtime.list", {}))
            assert all(b.read_only for b in operator._previous(operator._container()))
            applied = read_shared_owner_state(root, bridge_id=bridge_id)
            assert next(g for g in applied.expected_grants() if g.core_id == peer_id) == (
                old_peer_grant
            )
            assert current[peer_id]["workdirs"] == old[peer_id]["workdirs"]
            print("SHARED_UPDATE_OLD_GENERATIONS_AND_REVOKED_METHOD_REFUSED=PASS", flush=True)
            print("SHARED_UPDATE_PEER_IDENTITY_AND_GRANT_RETAINED=PASS", flush=True)

            # Exercise the local JSON entry after recovery: no pending edit,
            # no new persisted generation, no service action.
            from contextlib import redirect_stdout
            from io import StringIO

            from serverfs_mcp.cli import main as cli_main

            gate = read_record(state)
            output = StringIO()
            with redirect_stdout(output):
                assert cli_main(["owner", "validate", "--bridge-id", bridge_id]) == 0
            envelope = json.loads(output.getvalue())
            assert envelope["operation"] == "validate"
            assert envelope["target_kind"] == "bridge"
            assert envelope["configuration_state"] == "applied"
            assert envelope["effective_revision"] == gate.revision
            assert envelope["configured_revision"] == gate.revision
            assert {c["id"] for c in envelope["components"]} == {bridge_id, *ops}
            assert all(c["state"] == "ready" for c in envelope["components"])
            assert read_record(state) == gate
            print("SHARED_OWNER_NATIVE_VALIDATE_APPLIED=PASS", flush=True)
            print("SHARED_OWNER_FORMAL_CLI_VALIDATE=PASS", flush=True)
            verify_independent()
            print("SHARED_UPDATE_INDEPENDENT_OWNER_UNCHANGED=PASS", flush=True)
    finally:
        if other_started:
            _ctl("stop", other_unit)
            assert _ctl("show", other_unit, "--property=MainPID", "--value") == "0"
            assert _ctl("show", other_unit, "--property=ActiveState", "--value") == "inactive"
        shutil.rmtree(other_root)
        assert not other_root.exists()
        print("SHARED_INDEPENDENT_FIXTURE_CLEANUP=PASS", flush=True)


@pytest.mark.parametrize(
    ("shared", "with_connectors"),
    [
        (False, False),
        (True, False),
        ("update", False),
        ("operator", False),
        ("operator-connectors", True),
        (False, True),
        ("crash-owner", False),
        ("crash-last-core", False),
        ("crash-committed", False),
    ],
    ids=[
        "owned",
        "shared",
        "shared-update",
        "shared-operator",
        "shared-operator-connectors",
        "owned-operator-connectors",
        "shared-crash-owner",
        "shared-crash-last-core",
        "shared-crash-committed",
    ],
)
# Run from linux/.venv, not agent_bridge/.venv: this live test probes the real
# Core via managed_http_probe, which requires the Core's pinned MCP SDK dependency.
def test_real_joint_managed_restart(tmp_path, isolated_home, monkeypatch, shared, with_connectors):
    from serverfs_mcp.agent_lifecycle import render_request_from_config
    from serverfs_mcp.core_bridge_client_v2 import (
        CoreBridgeClientV2,
        CoreBridgeRemoteError,
    )
    from serverfs_mcp.instance_identity import InstanceIdentity
    from serverfs_mcp.instance_operator import _OWNER, _PROJECT, LinuxOperator, _publish
    from serverfs_mcp.linux_managed_core import OwnedCoreIdentity, plan_owned_core
    from serverfs_mcp.managed_activation import (
        ActivationRecord,
        hold_activation,
        remove_shared_probe_token,
        write_shared_probe_token,
    )
    from serverfs_mcp.managed_http_probe import verify_owned_core
    from serverfs_mcp.native_config import parse_managed_config

    from serverfs_agent_bridge import (
        linux_managed_owner_process,
        linux_managed_shared_update,
        linux_managed_stop_proof,
    )
    from serverfs_agent_bridge.linux_managed_attachment import inspect_attachment
    from serverfs_agent_bridge.linux_v0250_provision import provision
    from serverfs_agent_bridge.managed_owner_gate import generation_revision
    from serverfs_agent_bridge.managed_owner_state import INSTALLATION, read_owner_state
    from serverfs_agent_bridge.render_config import build_policy_document

    base_image = os.environ.get("SERVERFS_MANAGED_ACCEPTANCE_BASE")
    if not base_image:
        pytest.skip("explicit disposable Docker/systemd acceptance opt-in required")
    if os.getuid() == 0 or sys.platform != "linux":
        pytest.fail("non-root Linux acceptance required")
    linux = Path(__file__).resolve().parents[2]
    home = isolated_home
    assert home == Path.home()
    assert shutil.disk_usage("/var/lib/docker").free >= 2 * 1024**3
    base = json.loads(_docker("image", "inspect", base_image))[0]
    assert base["Config"]["Labels"]["io.modelcontextprotocol.server.name"] == (
        "io.github.NTLx/serverfs-mcp"
    )
    suffix = secrets.token_hex(5)
    core_id, bridge_id = "v28c-" + suffix, "v28b-" + suffix
    project = InstanceIdentity(core_id).linux_compose_project()
    peer_id = "v28p-" + suffix
    peer_project = InstanceIdentity(peer_id).linux_compose_project()
    projects = (project, peer_project) if shared else (project,)
    runtime_dir = Path(f"/run/user/{os.getuid()}/systemd/user")
    unit_template = runtime_dir / f"serverfs-v28-joint-fixture-{suffix}@.service"
    unit = f"serverfs-v28-joint-fixture-{suffix}@{bridge_id}.service"
    created_runtime_dir = None
    unit_template_identity = None

    def fixture_unit(identifier):
        assert identifier == bridge_id
        return unit

    monkeypatch.setattr(linux_managed_owner_process, "owner_unit_name", fixture_unit)
    monkeypatch.setattr(linux_managed_shared_update, "owner_unit_name", fixture_unit)
    monkeypatch.setattr(
        linux_managed_stop_proof,
        "_owner_unit_template_path",
        lambda identifier: (
            unit_template
            if identifier == bridge_id
            else pytest.fail("foreign fixture Owner unit template")
        ),
    )
    tag = "serverfs-managed-fixture:" + suffix
    owner = secrets.token_hex(16)
    token = secrets.token_urlsafe(32)
    root = home / ".config/serverfs-agent-bridge/instances" / bridge_id
    app = home / ".local/share/serverfs-agent-bridge/instances" / bridge_id
    assert not root.exists() and not root.is_symlink()
    assert not app.exists() and not app.is_symlink()
    assert root.parent.is_dir() and app.parent.is_dir()
    for fixture_project in projects:
        assert not _docker("ps", "-aq", "--filter", f"label={_PROJECT}={fixture_project}")
        assert not _docker("network", "ls", "-q", "--filter", f"label={_PROJECT}={fixture_project}")
    assert not _docker("image", "ls", "-q", tag)
    assert _ctl("show", unit, "--property=ActiveState", "--value") == "inactive"
    assert _ctl("show", unit, "--property=MainPID", "--value") == "0"
    assert _ctl("show", unit, "--property=LoadState", "--value") == "not-found"
    assert not unit_template.exists() and not unit_template.is_symlink()
    # No image pull or dependency install. Overlay only current Core package
    # onto the explicitly selected existing runtime image.
    context = tmp_path / "build-context"
    context.mkdir()
    shutil.copytree(
        linux / "src/serverfs_mcp",
        context / "serverfs_mcp",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    (context / "Dockerfile").write_text(
        "FROM " + base_image + "\n"
        "COPY serverfs_mcp/ /app/.venv/lib/python3.12/site-packages/serverfs_mcp/\n",
        encoding="utf-8",
    )
    if with_connectors:
        # Stub processes only: actual Docker networks, mounted credentials and
        # native Core/Owner lifecycles; no external tunnel calls.
        stub = context / "connector-fixture"
        stub.write_text(
            "#!/app/.venv/bin/python\n"
            "import sys, time\n"
            "from pathlib import Path\n"
            "if sys.argv[1] == 'tunnel':\n"
            "    assert Path(sys.argv[-1]).is_file()\n"
            "else:\n"
            "    assert sys.argv[1] == 'run'\n"
            "    assert Path('/run/secrets/openai-control-plane-key').is_file()\n"
            "    assert Path('/run/secrets/serverfs-core-bearer').is_file()\n"
            "while True: time.sleep(1)\n"
        )
        stub.chmod(0o755)
        with (context / "Dockerfile").open("a") as stream:
            stream.write("COPY connector-fixture /usr/local/bin/cloudflared\n")
            stream.write("COPY connector-fixture /usr/bin/tunnel-client\n")
    image_id = None
    operator = None
    own_root = False
    own_app = False
    started = False
    try:
        runtime_parent = runtime_dir.parent
        if (
            not runtime_parent.is_dir()
            or runtime_parent.is_symlink()
            or runtime_parent.resolve() != runtime_parent
            or runtime_parent.stat().st_uid != os.getuid()
            or runtime_parent.stat().st_mode & 0o022
        ):
            pytest.skip("trusted user systemd runtime parent unavailable")
        try:
            runtime_dir.mkdir(mode=0o700)
        except FileExistsError:
            pass
        else:
            info = runtime_dir.stat()
            created_runtime_dir = (runtime_dir, info.st_dev, info.st_ino)
        if (
            not runtime_dir.is_dir()
            or runtime_dir.is_symlink()
            or runtime_dir.resolve() != runtime_dir
            or runtime_dir.stat().st_uid != os.getuid()
            or runtime_dir.stat().st_mode & 0o022
        ):
            pytest.skip("user systemd runtime unit directory is not trusted")
        assert not unit_template.exists() and not unit_template.is_symlink()
        # Legacy local builder avoids registry resolution of the existing
        # tagged image; the fixture layer contains only the current source.
        _docker(
            "build",
            "--pull=false",
            "--network=none",
            "-t",
            tag,
            str(context),
            timeout=120,
            env={**os.environ, "DOCKER_BUILDKIT": "0"},
        )
        image = json.loads(_docker("image", "inspect", tag))[0]
        image_id = image["Id"]
        assert image_id != base["Id"]
        assert json.loads(_docker("image", "inspect", base_image))[0]["Id"] == base["Id"]
        # The fixture's release launcher uses the isolated development venv.
        # Only systemd unit selection is substituted in the worker subprocess;
        # owner planning, publishing, native exit proof and grant verification
        # execute the actual implementation.
        app.mkdir(mode=0o700)
        own_app = True
        releases = app / "releases"
        releases.mkdir(mode=0o700)
        release = releases / "acceptance"
        release.mkdir(mode=0o700)
        bindir = release / ".venv/bin"
        bindir.mkdir(parents=True, mode=0o700)
        bridge_python = linux / "agent_bridge/.venv/bin/python"
        assert bridge_python.is_file()
        executable = shlex.quote(str(bridge_python))
        helper = release / "fixture-worker.py"
        _private(
            helper,
            f"""
import os, subprocess, sys
from pathlib import Path
from serverfs_agent_bridge import linux_managed_owner_process as process
from serverfs_agent_bridge import linux_managed_owner_update as update
from serverfs_agent_bridge import linux_managed_shared_update as shared
from serverfs_agent_bridge import linux_managed_stop_proof as stop_proof
BRIDGE_ID = {bridge_id!r}
UNIT = {unit!r}
HOME = {str(home)!r}
UNIT_TEMPLATE = {str(unit_template)!r}
CONFIG = {str(root / "config.json")!r}
def unit_name(identifier):
    if identifier != BRIDGE_ID:
        raise ValueError("foreign fixture owner")
    return UNIT
def unit_template_path(identifier):
    if identifier != BRIDGE_ID:
        raise ValueError("foreign fixture Owner template")
    return Path(UNIT_TEMPLATE)
def service_action(identifier, action):
    name = unit_name(identifier)
    if action is None:
        if process._show(name)["ActiveState"] == "inactive":
            process.require_inactive_owner(identifier)
            return
        with process.capture_running_owner(identifier):
            return
    if action not in {"start", "stop"}:
        raise ValueError("unsupported fixture service action")
    subprocess.run(
        ["systemctl", "--user", action, name],
        check=True,
        capture_output=True,
        timeout=65,
    )
process.owner_unit_name = update.owner_unit_name = shared.owner_unit_name = unit_name
stop_proof._owner_unit_template_path = unit_template_path
update._service_action = service_action
if os.environ.get("HOME") != HOME:
    raise ValueError("foreign fixture home")
if sys.argv[1:] == ["fixture-start"]:
    service_action(BRIDGE_ID, "start")
elif sys.argv[1:] == ["fixture-stop"]:
    service_action(BRIDGE_ID, "stop")
elif sys.argv[1:] == ["--config", CONFIG]:
    from serverfs_agent_bridge.main import main
    raise SystemExit(main())
else:
    if sys.argv[1:4] != ["-I", "-B", "-m"]:
        raise ValueError("foreign fixture worker invocation")
    module = sys.argv[4]
    sys.argv = sys.argv[4:]
    if module == "serverfs_agent_bridge.linux_managed_owner_update":
        raise SystemExit(update.main())
    if module == "serverfs_agent_bridge.linux_managed_shared_update":
        raise SystemExit(shared.main())
    raise ValueError("foreign fixture worker module")
""",
        )
        _private(
            bindir / "python",
            f'#!/bin/sh\nexec {executable} -I -B {shlex.quote(str(helper))} "$@"\n',
            0o700,
        )
        _private(
            bindir / "serverfs-agent-bridge",
            f'#!/bin/sh\nexec {executable} -I -B {shlex.quote(str(helper))} "$@"\n',
            0o700,
        )

        def fixture_service(action):
            _run(str(bridge_python), "-I", "-B", str(helper), "fixture-" + action)

        _private(
            release / ".serverfs-release-ready",
            json.dumps({"bridge_id": bridge_id, "release": release.name}),
            0o400,
        )
        (app / "current").symlink_to(release.relative_to(app), target_is_directory=True)
        work = tmp_path / "repo"
        work.mkdir()
        (work / "hello.txt").write_text("fixture\n")
        revoked = tmp_path / "revoked"
        revoked.mkdir()
        (revoked / "retained.txt").write_text("retained\n")
        extra = tmp_path / "extra"
        extra.mkdir()
        (extra / "note.txt").write_text("extra\n")
        # Use the local CLI runtime with an unavailable synthetic binary.
        # Unlike daemon-backed Codex, discovery cannot reach an external owner.
        # No task methods are granted; native runtimes require workspace-write.
        (home / ".codex").mkdir(mode=0o700)
        policy = (
            "[agent]\nenabled = true\n[agent.claude]\nenabled = true\n"
            f"claude_bin = '{tmp_path / 'missing-claude'}'\nuse_proxy = false\n"
            f"[[workdirs]]\nalias = 'Repo'\npath = '{work}'\n"
            "read_only = false\nagent_mode = 'workspace-write'\nagent_runtimes = ['claude']\n"
        )
        revoked_policy = (
            f"[[workdirs]]\nalias = 'Revoked'\npath = '{revoked}'\n"
            "read_only = true\nagent_mode = 'review'\nagent_runtimes = []\n"
        )
        policy += revoked_policy
        workdirs, settings = parse_managed_config(policy.encode())
        request = render_request_from_config(workdirs, settings)
        doc = build_policy_document(request)
        doc.update(
            bridge_id=bridge_id,
            protocol_mode="v2",
            state_dir=str(root / "bridge/state"),
            lock_dir=str(root / "bridge/locks"),
            socket_path=str(root / "bridge/run/bridge.sock"),
            allowed_peer_uid=os.getuid(),
            allowed_peer_gid=os.getgid(),
        )
        source = tmp_path / "owner-source.json"
        _private(source, json.dumps(doc))
        manifest = {
            "bridge_id": bridge_id,
            "root": str(root),
            "bridge_config": str(source),
            "expected_uid": os.getuid(),
            "expected_gid": os.getgid(),
            "core": {
                "instance_id": core_id,
                "workdirs": [
                    {"alias": "Repo", "host_path": str(work), "container_path": "/workdirs/01"},
                    {
                        "alias": "Revoked",
                        "host_path": str(revoked),
                        "container_path": "/workdirs/02",
                    },
                ],
                "methods": ["bridge.ping", "runtime.list"],
            },
            "existing_writable_roots": [],
        }
        if shared:
            first = manifest.pop("core")
            manifest["cores"] = [
                first,
                {
                    "instance_id": peer_id,
                    "workdirs": [
                        {
                            "alias": "Revoked",
                            "host_path": str(revoked),
                            "container_path": "/workdirs/01",
                        }
                    ],
                    "methods": ["bridge.ping"],
                },
            ]
        provision(manifest, managed_owned=not shared, managed_shared=bool(shared))
        own_root = True
        state = root / "bridge/state"
        if shared:
            from serverfs_agent_bridge.managed_shared_owner_state import read_shared_owner_state

            generation = read_shared_owner_state(root, bridge_id=bridge_id).prepared_generation
        else:
            generation = read_owner_state(
                root, bridge_id=bridge_id, core_id=core_id
            ).prepared_generation
        installed = (root / INSTALLATION).read_bytes()
        binding_file = root / "core-bindings" / core_id / "core-bridge-binding.json"
        original_binding = json.loads(binding_file.read_text())
        executable_path = app / "current/.venv/bin/serverfs-agent-bridge"
        config_path = root / "config.json"
        assert all(
            " " not in str(path)
            for path in (app / "current", executable_path, config_path, home, unit_template)
        )
        unit_text = (
            "[Unit]\n"
            "Description=ServerFS v0.28 disposable managed Owner fixture\n"
            "After=default.target\n"
            "\n[Service]\n"
            "Type=simple\n"
            f"WorkingDirectory={app / 'current'}\n"
            "Environment=PYTHONUNBUFFERED=1\n"
            f"Environment=HOME={home}\n"
            f"ExecStart={executable_path} --config {config_path}\n"
            "Restart=on-failure\n"
            "RestartSec=2s\n"
            "TimeoutStopSec=45s\n"
            "KillMode=control-group\n"
            "SendSIGKILL=yes\n"
            "Delegate=no\n"
        )
        with unit_template.open("x", encoding="utf-8") as stream:
            stream.write(unit_text)
            stream.flush()
            os.fsync(stream.fileno())
        unit_template.chmod(0o600)
        unit_info = unit_template.lstat()
        assert unit_info.st_uid == os.getuid() and unit_info.st_nlink == 1
        unit_template_identity = (unit_info.st_dev, unit_info.st_ino)

        def signed(binding, alias="Repo"):
            entry = next(item for item in binding["workdirs"] if item["alias"] == alias)
            return CoreBridgeClientV2(
                root / "bridge/run/bridge.sock",
                bridge_id=bridge_id,
                core_id=binding["core_id"],
                key_id=binding["key_id"],
                secret=bytes.fromhex(binding["secret_hex"]),
                workdir_alias=alias,
                policy_revision=entry["policy_revision"],
                managed_generation=binding["generation"],
                timeout_seconds=3,
            )

        with hold_activation(state) as write:
            write(ActivationRecord("authorized", generation_revision(generation), generation))
            started = True
            fixture_service("start")
            _wait(
                lambda: (
                    asyncio.run(signed(original_binding).call("bridge.ping", {}))
                    == {"status": "ok"}
                ),
                "initial signed Bridge readiness missing",
            )
            write(ActivationRecord("applied", generation_revision(generation), generation))
        original_owner = inspect_attachment(bridge_id, core_id, request, shared=bool(shared))
        base_parent = home / ".config/serverfs"
        base_parent.mkdir(mode=0o700)
        base_dir = base_parent / "instances"
        base_dir.mkdir(mode=0o700)
        core_root = base_dir / core_id
        core_root.mkdir(mode=0o700)
        (core_root / "derived").mkdir(mode=0o700)
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        _private(
            core_root / ".env",
            f"SERVERFS_INSTALLATION_ID={owner}\nSERVERFS_IMAGE_ID={image_id}\n"
            f"SERVERFS_HTTP_PUBLISH_PORT={port}\nSERVERFS_HTTP_API_KEY={token}\n"
            f"SERVERFS_BRIDGE_ID={bridge_id}\n"
            f"SERVERFS_BRIDGE_MODE={'shared' if shared else 'owned'}\n"
            + (
                f"SERVERFS_CLOUDFLARE_IMAGE_ID={image_id}\n"
                "SERVERFS_CLOUDFLARE_HOSTNAME=fixture.invalid\n"
                f"SERVERFS_OPENAI_IMAGE_ID={image_id}\n"
                f"SERVERFS_OPENAI_TUNNEL_ID=tunnel_{suffix}\n"
                if with_connectors
                else ""
            ),
        )
        if with_connectors:
            _private(core_root / "cloudflare.token", secrets.token_urlsafe(32))
            _private(core_root / "openai-control-plane.key", secrets.token_hex(32))
            _private(core_root / "openai-core-bearer.key", "Bearer " + token)
        _private(core_root / "serverfs.toml", policy)
        operator = LinuxOperator(core_id, base=base_dir)
        candidate = operator._capture()
        plan = plan_owned_core(
            candidate, (), owner=OwnedCoreIdentity(core_id, bridge_id, generation)
        )
        # Initial staging is deliberately explicit; the restart path below
        # invokes the actual operator without monkeypatches or fake Docker.
        with hold_activation(operator.derived) as write:
            write(ActivationRecord("blocked", plan.revision, generation))
            _publish(operator.derived, "core.json", plan.payload)
            compose = operator._validate_compose(plan)
            _publish(core_root, "compose.json", compose.encode())
            probe_token = write_shared_probe_token(operator.derived, generation) if shared else None
            write(ActivationRecord("authorized", plan.revision, generation))
            operator._compose(
                "up",
                "-d",
                "--no-deps",
                "--no-build",
                "--pull",
                "never",
                "serverfs-mcp",
                document=compose,
            )
            diagnosed = False
            diagnostic_after = time.monotonic() + 5

            def initial_core_ready():
                nonlocal diagnosed
                anonymous = operator._anonymous_401()
                owned_ready = verify_owned_core(
                    port, token, candidate.workdirs, probe_token=probe_token
                )
                if (
                    with_connectors
                    and not (anonymous and owned_ready)
                    and (not diagnosed and time.monotonic() >= diagnostic_after)
                ):
                    diagnosed = True

                    async def diagnose_mcp():
                        import httpx2
                        from mcp import Client
                        from mcp.client.streamable_http import streamable_http_client

                        try:
                            async with httpx2.AsyncClient(
                                headers={"Authorization": f"Bearer {token}"},
                                timeout=5,
                                trust_env=False,
                                follow_redirects=False,
                            ) as http:
                                transport = streamable_http_client(
                                    f"http://127.0.0.1:{port}/mcp",
                                    http_client=http,
                                    terminate_on_close=False,
                                )
                                async with Client(
                                    transport, mode="2026-07-28", raise_exceptions=True
                                ) as client:
                                    tools = {
                                        item.name for item in (await client.list_tools()).tools
                                    }
                                    print(
                                        "OWNED_CONNECTOR_MCP_TOOLS",
                                        sorted(tools),
                                        flush=True,
                                    )
                                    result = await client.call_tool("list_workdirs", {})
                                    items = (
                                        result.structured_content.get("workdirs")
                                        if isinstance(result.structured_content, dict)
                                        else None
                                    )
                                    observed = (
                                        sorted(
                                            (
                                                item.get("alias"),
                                                item.get("access"),
                                                item.get("agent_mode"),
                                                tuple(item.get("agent_runtimes") or ()),
                                                item.get("repo_ops"),
                                            )
                                            for item in items
                                        )
                                        if isinstance(items, list)
                                        else None
                                    )
                                    expected = sorted(
                                        (
                                            wd.alias,
                                            wd.access,
                                            wd.agent_mode,
                                            tuple(sorted(wd.agent_runtimes)),
                                            wd.policy.repo_ops_enabled,
                                        )
                                        for wd in candidate.workdirs
                                    )
                                    print(
                                        "OWNED_CONNECTOR_MCP_WORKDIRS",
                                        "is_error=",
                                        result.is_error,
                                        "observed=",
                                        observed,
                                        "expected=",
                                        expected,
                                        flush=True,
                                    )
                        except Exception as exc:  # noqa: BLE001 - fixture diagnostic only
                            print(
                                "OWNED_CONNECTOR_MCP_EXCEPTION",
                                type(exc).__name__,
                                str(exc)[:300],
                                flush=True,
                            )

                    asyncio.run(diagnose_mcp())
                    identifiers = operator._docker(
                        "ps", "-aq", "--filter", f"label={_PROJECT}={operator.project}"
                    ).splitlines()
                    print(
                        "OWNED_CONNECTOR_CORE_DIAGNOSTIC",
                        "anonymous_401=",
                        anonymous,
                        "owned_probe=",
                        owned_ready,
                        "containers=",
                        len(identifiers),
                        flush=True,
                    )
                    if identifiers:
                        record = json.loads(operator._docker("inspect", identifiers[0]))[0]
                        state = record["State"]
                        print(
                            "OWNED_CONNECTOR_CORE_STATE",
                            state.get("Status"),
                            state.get("ExitCode"),
                            state.get("Error"),
                            "networks=",
                            sorted(record["NetworkSettings"]["Networks"]),
                            flush=True,
                        )
                        logs = operator._docker("logs", identifiers[0])
                        for secret in (token, owner, bridge_id, core_id):
                            logs = logs.replace(secret, "<redacted>")
                        print("OWNED_CONNECTOR_CORE_LOG_TAIL", logs[-2500:], flush=True)
                return anonymous and owned_ready

            _wait(initial_core_ready, "initial authenticated Core readiness missing")
            if shared:
                remove_shared_probe_token(operator.derived)
            write(ActivationRecord("applied", plan.revision, generation))
        original_core = operator._container()["Id"]
        assert operator.status()["configuration_state"] == "applied"
        print("JOINT_INITIAL=PASS", flush=True)
        connector_before = None
        if with_connectors:
            for service in operator.connectors:
                operator._compose("up", "-d", "--no-deps", "--no-build", "--pull", "never", service)
            snapshot = operator._connector_identity()
            assert all(value[0][1] for value in snapshot.values())
            _docker("stop", "-t", "2", snapshot["openai-tunnel"][0][0])
            connector_before = operator._connector_identity()
            assert connector_before["cloudflared"][0][1]
            assert not connector_before["openai-tunnel"][0][1]

        def assert_connectors_preserved():
            if with_connectors:
                assert operator._connector_identity() == connector_before

        if shared:
            from serverfs_mcp.managed_operator import OperatorRefusal

            peer_binding_file = root / "core-bindings" / peer_id / "core-bridge-binding.json"
            peer_binding = json.loads(peer_binding_file.read_text())
            assert peer_binding["core_id"] == peer_id
            assert peer_binding["key_id"] != original_binding["key_id"]
            assert peer_binding["secret_hex"] != original_binding["secret_hex"]
            assert asyncio.run(signed(peer_binding, "Revoked").call("bridge.ping", {})) == {
                "status": "ok"
            }
            wrong = {**original_binding, "core_id": peer_id}
            with pytest.raises(CoreBridgeRemoteError, match="CORE_NOT_AUTHORIZED"):
                asyncio.run(signed(wrong).call("bridge.ping", {}))

            peer_root = base_dir / peer_id
            peer_root.mkdir(mode=0o700)
            (peer_root / "derived").mkdir(mode=0o700)
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                peer_port = listener.getsockname()[1]
            assert peer_port != port
            peer_token = secrets.token_urlsafe(32)
            _private(
                peer_root / ".env",
                f"SERVERFS_INSTALLATION_ID={owner}\nSERVERFS_IMAGE_ID={image_id}\n"
                f"SERVERFS_HTTP_PUBLISH_PORT={peer_port}\nSERVERFS_HTTP_API_KEY={peer_token}\n"
                f"SERVERFS_BRIDGE_ID={bridge_id}\nSERVERFS_BRIDGE_MODE=shared\n",
            )
            peer_policy = policy.split("[[workdirs]]", 1)[0] + revoked_policy
            _private(peer_root / "serverfs.toml", peer_policy)
            peer = LinuxOperator(peer_id, base=base_dir)
            peer_candidate = peer._capture()
            peer_request = render_request_from_config(
                peer_candidate.workdirs, peer_candidate.settings
            )
            peer_owner = inspect_attachment(bridge_id, peer_id, peer_request, shared=True)
            assert peer_owner["invocation"] == original_owner["invocation"]
            peer_plan = plan_owned_core(
                peer_candidate, (), owner=OwnedCoreIdentity(peer_id, bridge_id, generation)
            )
            with hold_activation(peer.derived) as write:
                write(ActivationRecord("blocked", peer_plan.revision, generation))
                _publish(peer.derived, "core.json", peer_plan.payload)
                compose = peer._validate_compose(peer_plan)
                _publish(peer_root, "compose.json", compose.encode())
                peer_probe = write_shared_probe_token(peer.derived, generation)
                write(ActivationRecord("authorized", peer_plan.revision, generation))
                peer._compose(
                    "up", "-d", "--no-deps", "--no-build", "--pull", "never", document=compose
                )
                _wait(
                    lambda: (
                        peer._anonymous_401()
                        and verify_owned_core(
                            peer_port, peer_token, peer_candidate.workdirs, probe_token=peer_probe
                        )
                    ),
                    "second authenticated Shared Core readiness missing",
                )
                remove_shared_probe_token(peer.derived)
                write(ActivationRecord("applied", peer_plan.revision, generation))
            peer_before = peer._container()
            assert peer.status()["configuration_state"] == "applied"
            print("SHARED_TWO_INDEPENDENT_CORES=PASS", flush=True)
            if shared in {
                "update",
                "operator",
                "operator-connectors",
                "crash-owner",
                "crash-last-core",
                "crash-committed",
            }:
                _shared_update_acceptance(
                    root,
                    operator,
                    peer,
                    policy,
                    fixture_service,
                    signed,
                    bridge_python,
                    tmp_path,
                    unit_template,
                    formal=shared in {"operator", "operator-connectors"},
                    crash_after=shared.removeprefix("crash-")
                    if isinstance(shared, str) and shared.startswith("crash-")
                    else None,
                )
                if with_connectors:
                    assert operator._connector_identity() == connector_before
                    active = connector_before["cloudflared"][0][0]
                    result = _docker(
                        "exec",
                        active,
                        "python",
                        "-c",
                        "import urllib.request,urllib.error; "
                        "op=urllib.request.build_opener(urllib.request.ProxyHandler({})); "
                        "req=urllib.request.Request('http://serverfs-mcp:8000/mcp'); "
                        "exec('try:\\n op.open(req, timeout=3)\\n"
                        "except urllib.error.HTTPError as exc:\\n print(exc.code)')",
                    )
                    assert result == "401"
                    assert peer._connector_identity() == {}
                    print("SHARED_OWNER_CONNECTOR_IDENTITIES_AND_ORIGIN=PASS", flush=True)
                return

            _private(operator.config_path(), policy + "description = 'metadata change'\n")
            operator.restart()
            assert operator._container()["Id"] == original_core
            assert operator.status()["configuration_state"] == "applied"
            after = peer._container()
            assert (after["Id"], after["State"]["StartedAt"]) == (
                peer_before["Id"],
                peer_before["State"]["StartedAt"],
            )
            assert inspect_attachment(bridge_id, core_id, request, shared=True) == original_owner
            assert inspect_attachment(bridge_id, peer_id, peer_request, shared=True) == peer_owner
            print("SHARED_CORE_ONLY_PEER_UNCHANGED=PASS", flush=True)

            _private(
                operator.config_path(),
                policy.replace("read_only = false", "read_only = true")
                .replace("agent_mode = 'workspace-write'", "agent_mode = 'review'")
                .replace("agent_runtimes = ['claude']", "agent_runtimes = []"),
            )
            primary_before = operator._container()
            with pytest.raises(OperatorRefusal):
                operator.restart()
            primary_after = operator._container()
            assert (primary_after["Id"], primary_after["State"]["StartedAt"]) == (
                primary_before["Id"],
                primary_before["State"]["StartedAt"],
            )
            after = peer._container()
            assert (after["Id"], after["State"]["StartedAt"]) == (
                peer_before["Id"],
                peer_before["State"]["StartedAt"],
            )
            assert inspect_attachment(bridge_id, peer_id, peer_request, shared=True) == peer_owner
            assert (root / INSTALLATION).read_bytes() == installed
            assert json.loads(binding_file.read_text()) == original_binding
            assert json.loads(peer_binding_file.read_text()) == peer_binding
            print("SHARED_UNAUTHORIZED_CHANGE_REFUSED=PASS", flush=True)
            return

        # Metadata changes preserve the exact Core container and Bridge invocation.
        policy += "description = 'metadata change'\n"
        _private(operator.config_path(), policy)
        result = operator.restart()
        assert not result["configuration_changed"]
        assert operator._container()["Id"] == original_core
        assert inspect_attachment(bridge_id, core_id, request) == original_owner
        assert operator.status()["configuration_state"] == "applied"
        assert_connectors_preserved()
        print("JOINT_CORE_ONLY=PASS", flush=True)

        # Independent read-only alias changes only the Docker mount set.
        policy += f"[[workdirs]]\nalias = 'Extra'\npath = '{extra}'\n"
        _private(operator.config_path(), policy)
        operator.restart()
        extra_core = operator._container()["Id"]
        assert extra_core != original_core
        assert inspect_attachment(bridge_id, core_id, request) == original_owner
        assert operator.status()["configuration_state"] == "applied"
        assert_connectors_preserved()
        print("JOINT_FILE_MOUNT=PASS", flush=True)

        # Coordinator must replace generation, stop/restart exact systemd
        # instance, and recreate only the dependent Core with read-only bind.
        # The existing native parser forbids review with a nonempty native
        # runtime allowlist. Revoke all runtime access as part of narrowing.
        policy = (
            policy.replace("read_only = false", "read_only = true")
            .replace("agent_mode = 'workspace-write'", "agent_mode = 'review'")
            .replace("agent_runtimes = ['claude']", "agent_runtimes = []")
        )
        checked, _ = parse_managed_config(policy.encode())
        assert checked[0].read_only and not checked[0].agent_runtimes
        _private(operator.config_path(), policy)
        operator.restart()
        current = operator._container()
        assert current["Id"] != extra_core
        changed = operator._capture()
        after = inspect_attachment(
            bridge_id, core_id, render_request_from_config(changed.workdirs, changed.settings)
        )
        assert after["generation"] != generation
        assert after["invocation"] != original_owner["invocation"]
        assert (root / INSTALLATION).read_bytes() == installed
        binding = json.loads(binding_file.read_text())
        assert binding["secret_hex"] == original_binding["secret_hex"]
        assert binding["key_id"] == original_binding["key_id"]
        assert asyncio.run(signed(binding).call("bridge.ping", {})) == {"status": "ok"}
        with pytest.raises(CoreBridgeRemoteError, match="CORE_NOT_AUTHORIZED"):
            asyncio.run(signed(original_binding).call("bridge.ping", {}))
        assert all(item.read_only for item in operator._previous(current))
        assert operator.status()["configuration_state"] == "applied"
        assert_connectors_preserved()
        print("JOINT_COORDINATED=PASS", flush=True)

        # Test actual kernel RO mount, independent of the MCP policy.
        result = subprocess.run(
            [
                "docker",
                "--host",
                "unix:///run/docker.sock",
                "exec",
                current["Id"],
                "python",
                "-B",
                "-c",
                "open('/workdirs/01/should-not-exist','x')",
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert result.returncode != 0 and not (work / "should-not-exist").exists()
        assert "Read-only file system" in result.stderr
        print("JOINT_KERNEL_RO=PASS", flush=True)

        # Remove one authorized workdir altogether, while another remains.
        # The old root and signing key stay in the retained installation
        # ledger; only the active grants, binding and Core mount disappear.
        assert asyncio.run(signed(binding, "Revoked").call("bridge.ping", {})) == {"status": "ok"}
        assert revoked_policy in policy
        policy = policy.replace(revoked_policy, "")
        # Metadata was appended to the last workdir. Removing its stanza
        # leaves this description attached to the preceding workdir.
        _private(operator.config_path(), policy)
        operator.restart()
        remaining = operator._container()
        assert remaining["Id"] != current["Id"]
        assert {item.alias for item in operator._previous(remaining)} == {"Repo", "Extra"}
        assert not any(item["Source"] == str(revoked) for item in remaining["Mounts"])
        next_binding = json.loads(binding_file.read_text())
        assert next_binding["key_id"] == binding["key_id"]
        assert next_binding["secret_hex"] == binding["secret_hex"]
        assert next_binding["generation"] != binding["generation"]
        assert [item["alias"] for item in next_binding["workdirs"]] == ["Repo"]
        retained = read_owner_state(root, bridge_id=bridge_id, core_id=core_id)
        assert {entry.alias for entry in retained.retained_scope} == {"Repo", "Revoked"}
        assert {entry.alias for entry in retained.prepared_scope} == {"Repo"}
        assert (root / INSTALLATION).read_bytes() == installed
        assert (revoked / "retained.txt").read_text() == "retained\n"
        assert asyncio.run(signed(next_binding).call("bridge.ping", {})) == {"status": "ok"}
        with pytest.raises(CoreBridgeRemoteError, match="CORE_NOT_AUTHORIZED"):
            asyncio.run(signed(binding, "Revoked").call("bridge.ping", {}))
        # Even a caller with the current generation and retained key cannot
        # sign for the removed alias.
        forged = {**binding, "generation": next_binding["generation"]}
        with pytest.raises(CoreBridgeRemoteError, match="CORE_NOT_AUTHORIZED"):
            asyncio.run(signed(forged, "Revoked").call("bridge.ping", {}))
        assert operator.status()["configuration_state"] == "applied"
        assert_connectors_preserved()
        print("JOINT_OWNER_ALIAS_REVOKED=PASS", flush=True)

        # A removed historical alias cannot be rebound to another root,
        # even when its new policy has no executable runtime.
        fresh = tmp_path / "fresh-review"
        fresh.mkdir()
        replacement = revoked_policy.replace(str(revoked), str(fresh))
        _private(operator.config_path(), policy + replacement)
        with pytest.raises(ValueError):
            operator.validate()
        assert operator._container()["Id"] == remaining["Id"]
        assert json.loads(binding_file.read_text()) == next_binding

        # Restore the historical root and add a new nonexecuting scope in
        # the same transaction. Slot assignment must follow actual Core
        # mounts, not assume a previously removed slot is still reserved.
        fresh_policy = revoked_policy.replace("Revoked", "Fresh").replace(str(revoked), str(fresh))
        policy += revoked_policy + fresh_policy
        _private(operator.config_path(), policy)
        operator.restart()
        restored = operator._container()
        assert restored["Id"] != remaining["Id"]
        by_alias = {item.alias: item for item in operator._previous(restored)}
        assert set(by_alias) == {"Repo", "Extra", "Revoked", "Fresh"}
        assert by_alias["Repo"].target == "/workdirs/01"
        assert by_alias["Extra"].target == "/workdirs/03"
        assert all(item.read_only for item in by_alias.values())
        restored_binding = json.loads(binding_file.read_text())
        assert restored_binding["key_id"] == next_binding["key_id"]
        assert restored_binding["secret_hex"] == next_binding["secret_hex"]
        assert restored_binding["generation"] != next_binding["generation"]
        assert {item["alias"]: item["workdir_path"] for item in restored_binding["workdirs"]} == {
            alias: by_alias[alias].target for alias in ("Repo", "Revoked", "Fresh")
        }
        for alias in ("Repo", "Revoked", "Fresh"):
            assert asyncio.run(signed(restored_binding, alias).call("bridge.ping", {})) == {
                "status": "ok"
            }
        with pytest.raises(CoreBridgeRemoteError, match="CORE_NOT_AUTHORIZED"):
            asyncio.run(signed(next_binding).call("bridge.ping", {}))
        restored_state = read_owner_state(root, bridge_id=bridge_id, core_id=core_id)
        assert {entry.alias for entry in restored_state.prepared_scope} == {
            "Repo",
            "Revoked",
            "Fresh",
        }
        assert {entry.alias for entry in restored_state.retained_scope} == {
            "Repo",
            "Revoked",
            "Fresh",
        }
        assert (root / INSTALLATION).read_bytes() == installed
        assert operator.status()["configuration_state"] == "applied"
        assert_connectors_preserved()
        print("JOINT_OWNER_ALIAS_ADDED_RESTORED=PASS", flush=True)

        # Disable the installed owner without dropping its identity or any
        # historical workdir record. The Core becomes genuinely file-only.
        disabled = (
            policy[policy.index("[[workdirs]]") :]
            .replace("agent_mode = 'review'\n", "")
            .replace("agent_runtimes = []\n", "")
        )
        assert not parse_managed_config(disabled.encode())[1].bridge_required
        _private(operator.config_path(), disabled)
        operator.restart()
        file_core = operator._container()
        assert file_core["Id"] != restored["Id"]
        assert operator._record_mode(file_core) == "managed-file-only"
        assert all(
            item["Destination"] not in operator._bridge_mounts() for item in file_core["Mounts"]
        )
        assert set(item.alias for item in operator._previous(file_core)) == set(by_alias)
        assert _ctl("show", unit, "--property=ActiveState", "--value") == "inactive"
        assert _ctl("show", unit, "--property=MainPID", "--value") == "0"
        inactive = inspect_attachment(bridge_id, core_id, None)
        assert inactive["slots"] == {} and inactive["invocation"] is None
        assert inactive["generation"] != restored_binding["generation"]
        empty = read_owner_state(root, bridge_id=bridge_id, core_id=core_id)
        assert empty.prepared_scope == () and empty.prepared_methods == frozenset()
        assert empty.retained_scope == restored_state.retained_scope
        assert empty.credential == restored_state.credential
        assert (root / INSTALLATION).read_bytes() == installed
        dormant_binding = json.loads(binding_file.read_text())
        assert (
            dormant_binding["workdirs"] == []
            and dormant_binding["secret_hex"] == restored_binding["secret_hex"]
        )
        assert operator.status()["configuration_state"] == "applied"
        assert_connectors_preserved()
        print("JOINT_OWNER_DISABLED=PASS", flush=True)

        # Re-enable exactly the installed provider settings and previously
        # authorized nonexecuting RO scopes. No release or key replacement.
        _private(operator.config_path(), policy)
        operator.restart()
        reenabled = operator._container()
        assert reenabled["Id"] != file_core["Id"]
        assert operator._record_mode(reenabled) == "managed-owned"
        assert len(operator._bridge_mounts()) == 3
        assert {item.alias: item.target for item in operator._previous(reenabled)} == {
            alias: item.target for alias, item in by_alias.items()
        }
        active_binding = json.loads(binding_file.read_text())
        assert active_binding["generation"] != dormant_binding["generation"]
        assert active_binding["key_id"] == original_binding["key_id"]
        assert active_binding["secret_hex"] == original_binding["secret_hex"]
        for alias in ("Repo", "Revoked", "Fresh"):
            assert asyncio.run(signed(active_binding, alias).call("bridge.ping", {})) == {
                "status": "ok"
            }
        with pytest.raises(CoreBridgeRemoteError, match="CORE_NOT_AUTHORIZED"):
            asyncio.run(signed(restored_binding).call("bridge.ping", {}))
        assert (root / INSTALLATION).read_bytes() == installed
        assert operator.status()["configuration_state"] == "applied"
        assert_connectors_preserved()
        print("JOINT_OWNER_REENABLED=PASS", flush=True)
    finally:
        # Cleanup may address only the random project with the exact fixture
        # installation label; never use prune, wildcard removal or --force.
        for fixture_project in projects:
            ids = _docker(
                "ps", "-aq", "--filter", f"label={_PROJECT}={fixture_project}"
            ).splitlines()
            for identifier in ids:
                obj = json.loads(_docker("inspect", identifier))[0]
                assert obj["Config"]["Labels"][_OWNER] == owner
                _docker("stop", "-t", "10", identifier)
                _docker("rm", identifier)
            networks = _docker(
                "network", "ls", "-q", "--filter", f"label={_PROJECT}={fixture_project}"
            ).splitlines()
            for identifier in networks:
                obj = json.loads(_docker("network", "inspect", identifier))[0]
                assert obj["Labels"][_OWNER] == owner
                _docker("network", "rm", identifier)
        if started:
            if _ctl("show", unit, "--property=ActiveState", "--value") != "inactive":
                fixture_service("stop")
            assert _ctl("show", unit, "--property=MainPID", "--value") == "0"
            assert _ctl("show", unit, "--property=ActiveState", "--value") == "inactive"
        if unit_template_identity is not None:
            unit_info = unit_template.lstat()
            assert (unit_info.st_dev, unit_info.st_ino) == unit_template_identity
            unit_template.unlink()
        if created_runtime_dir is not None:
            path, device, inode = created_runtime_dir
            info = path.lstat()
            assert (info.st_dev, info.st_ino) == (device, inode)
            if not any(path.iterdir()):
                path.rmdir()
        if own_root:
            shutil.rmtree(root)
        if own_app:
            shutil.rmtree(app)
        if image_id is not None:
            assert json.loads(_docker("image", "inspect", tag))[0]["Id"] == image_id
            _docker("image", "rm", tag)
        for fixture_project in projects:
            assert not _docker("ps", "-aq", "--filter", f"label={_PROJECT}={fixture_project}")
            assert not _docker(
                "network", "ls", "-q", "--filter", f"label={_PROJECT}={fixture_project}"
            )
        assert not root.exists() and not app.exists()
        print("JOINT_FIXTURE_CLEANUP=PASS", flush=True)
