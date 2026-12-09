"""Actual native dual HTTP Core/SMAppService acceptance with managed Shared owner.

Opt-in; only random named test Core and independent Owner jobs may be mutated.
Production launchd labels and the independent peer must stay intact.
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from contextlib import ExitStack
from pathlib import Path

import pytest

from serverfs_mcp.agent_lifecycle import render_request_from_config
from serverfs_mcp.core_bridge_client_v2 import CoreBridgeClientV2, CoreBridgeClientV2Error
from serverfs_mcp.darwin_instance_bridge_identity import named_owned_bridge_resources
from serverfs_mcp.darwin_instance_runtime import _manager, _wait_component_stopped
from serverfs_mcp.darwin_instance_shared_lifecycle import stop_shared_core
from serverfs_mcp.darwin_instances import APP_NAME, instance_service_home
from serverfs_mcp.darwin_managed_readiness import process_birth
from serverfs_mcp.darwin_shared_runtime import create_shared_core_runtime
from serverfs_mcp.instance_identity import InstanceIdentity
from serverfs_mcp.instance_operator import NativeOperator
from serverfs_mcp.managed_activation import (
    read_record,
    read_shared_commit,
    read_shared_probe_token,
)
from serverfs_mcp.managed_http_probe import verify_owned_core
from serverfs_mcp.native_config import load_native_config
from test_darwin_v0250_shared_smappservice_live_macos import (
    _active_shsm_labels,
    _drop_only_test_owner,
    _nothing_registered,
    _pin_test_candidate,
    _protected_launchd_snapshot,
    _registration_state,
    _shsm_residuals,
    _signed_preflight,
)
from test_darwin_v0250_shared_two_core_http_macos import _port, _private_json

pytestmark = pytest.mark.skipif(
    sys.platform != "darwin" or os.environ.get("SERVERFS_ENABLE_SHARED_SMAPP_LIVE_TEST") != "1",
    reason="explicit isolated native SMAppService acceptance required",
)


@pytest.mark.parametrize(
    "crash_after",
    [None, "last-core", "owner", "committed"],
    ids=["restart", "crash-last-core", "crash-owner", "crash-committed"],
)
def test_managed_shared_two_real_http_cores_and_core_only_restart(crash_after):
    from serverfs_mcp import darwin_service

    source = Path(__file__).resolve().parents[1]
    baseline = _protected_launchd_snapshot()
    assert baseline and any(pid is not None for pid, _ in baseline.values())
    assert not _active_shsm_labels() and not _shsm_residuals()
    suffix = secrets.token_hex(5)
    owner_id = "shsm-o-" + suffix
    identities = tuple(
        InstanceIdentity(f"shsm-{letter}-{suffix}", "shared", owner_id) for letter in ("a", "b")
    )
    owner_identity = InstanceIdentity(owner_id, "owned", owner_id)
    owner_label = owner_identity.macos_label("bridge")
    owner_service_home = instance_service_home(owner_identity)
    resources = named_owned_bridge_resources(owner_identity)
    labels = frozenset({owner_label, *(i.macos_label("core") for i in identities)})
    roots = tuple(instance_service_home(i) for i in identities)
    assert not owner_service_home.parent.exists()
    assert not owner_service_home.parent.is_symlink()
    assert not resources.socket_path.parent.exists()
    assert not resources.socket_path.parent.is_symlink()
    assert not labels.intersection(baseline)
    assert all(not root.parent.exists() and not root.parent.is_symlink() for root in roots)
    scratch = Path(tempfile.mkdtemp(prefix=f"shsm-{suffix}-", dir="/tmp")).resolve(strict=True)
    scratch.chmod(0o700)
    proofs = {}
    errors = []
    attempted = set()
    accepted = False
    owner_manifest = None
    owner_attempted = False
    owner_created = False

    try:
        runtime_dir = scratch / "run-times"
        runtime_dir.mkdir(mode=0o700)
        uv = shutil.which("uv")
        assert uv
        installed = create_shared_core_runtime(
            runtime_dir / "shared-python",
            source,
            Path(sys.executable),
            Path(uv).resolve(strict=True),
        )
        python = Path(installed["python"])
        subprocess.run(
            [
                "bash",
                str(source / "native/macos/service_manager/build.sh"),
                str(scratch / "native-build"),
            ],
            capture_output=True,
            check=True,
            timeout=180,
        )
        template = scratch / "native-build" / APP_NAME
        owner_root = resources.config_path.parent
        state = resources.state_dir
        socket = resources.socket_path
        owner_config = resources.config_path
        aliases = ("Alpha", "Beta")
        workdirs = tuple(scratch / alias for alias in aliases)
        for path in workdirs:
            path.mkdir(mode=0o700)
            (path / "hello.txt").write_text("fixture", encoding="utf-8")
        header = (
            "[agent]\nenabled = true\n[agent.claude]\nenabled = true\n"
            f"claude_bin = '{scratch / 'not-a-provider'}'\nuse_proxy = false\n"
        )
        sections = tuple(
            f"[[workdirs]]\nalias = '{alias}'\npath = '{path}'\n"
            "read_only = false\nagent_mode = 'workspace-write'\n"
            "agent_runtimes = ['claude']\n"
            for alias, path in zip(aliases, workdirs, strict=True)
        )
        owner_inputs = scratch / "owner-inputs"
        owner_inputs.mkdir(mode=0o700)
        source_toml = owner_inputs / "serverfs.toml"
        source_toml.write_text(header + "".join(sections), encoding="utf-8")
        source_toml.chmod(0o600)
        attachment_file = owner_inputs / "attachments.json"
        requested = [
            {
                "core_id": identity.instance_id,
                "aliases": [alias],
                "methods": ["bridge.ping", "task.list", "task.get"],
            }
            for identity, alias in zip(identities, aliases, strict=True)
        ]
        owner_prefix = [
            str(python),
            "-B",
            "-m",
            "serverfs_mcp.darwin_instance_cli",
            "--instance",
            owner_id,
        ]

        def owner_cli(action, *args, expected=0):
            result = subprocess.run(
                [*owner_prefix, action, *args],
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
            assert result.returncode == expected, f"Shared owner {action} refused"
            return json.loads(result.stdout) if expected == 0 else None

        owner_stage_args = (
            "--config",
            str(source_toml),
            "--attachments-file",
            str(attachment_file),
            "--template-app",
            str(template),
            "--supervisor-python",
            str(python),
            "--bridge-python",
            str(source / "agent_bridge/.venv/bin/python"),
        )
        _private_json(
            attachment_file,
            {
                "attachments": [
                    {**requested[0], "methods": ["bridge.ping", "task.submit"]},
                    requested[1],
                ]
            },
        )
        owner_cli("shared-owner-stage", *owner_stage_args, expected=2)
        assert not owner_service_home.parent.exists()
        attachment_file.unlink()
        _private_json(attachment_file, {"attachments": requested})
        try:
            report = owner_cli("shared-owner-stage", *owner_stage_args)
        finally:
            owner_created = owner_service_home.parent.exists()
        assert report["cores"] == sorted(i.instance_id for i in identities)
        binding_dir = Path(report["binding_directory"])
        assert binding_dir == owner_root / "initial-bindings"
        owner_manifest = (owner_service_home / "services.json").read_bytes()
        owner_toml = owner_root / "serverfs.toml"
        rows = [
            json.loads((binding_dir / (i.instance_id + ".json")).read_text()) for i in identities
        ]
        generation = rows[0]["generation"]
        assert all(row["generation"] == generation for row in rows)
        secrets_by_core = tuple(bytes.fromhex(row["secret_hex"]) for row in rows)
        clients = tuple(
            CoreBridgeClientV2(
                socket,
                bridge_id=owner_id,
                core_id=row["core_id"],
                key_id=row["key_id"],
                secret=secret,
                workdir_alias=alias,
                policy_revision=row["workdirs"][0]["policy_revision"],
                managed_generation=generation,
                timeout_seconds=4,
            )
            for row, secret, alias in zip(rows, secrets_by_core, aliases, strict=True)
        )
        ports = _port(), _port()
        assert ports[0] != ports[1]
        tokens = tuple(secrets.token_hex(20) for _ in identities)
        assert read_record(state).phase == "blocked"
        assert not darwin_service._launchd_job_present(owner_label)
        owner_cli("shared-owner-stage", *owner_stage_args, expected=2)
        with ExitStack():
            owner_attempted = True
            assert owner_cli("shared-owner-start")["configuration_state"] == "applied"
            owner_pid = darwin_service._launchd_job_pid(owner_label)
            print("MANAGED_SHARED_PUBLIC_OWNER_STAGE_START=PASS", flush=True)
            owner_birth = process_birth(owner_pid)
            assert owner_birth is not None
            print("MANAGED_SHARED_NATIVE_OWNER_REGISTERED=PASS", flush=True)
            owner_files = {
                path: path.read_bytes()
                for path in (
                    owner_config,
                    owner_root / "owner-installation.json",
                    state / "activation.json",
                    state / "core-grants.json",
                )
            }
            print("MANAGED_SHARED_OWNER_ADMITTED=PASS", flush=True)
            for identity, root, row, port, token, section in zip(
                identities, roots, rows, ports, tokens, sections, strict=True
            ):
                inputs = scratch / identity.instance_id
                inputs.mkdir(mode=0o700)
                toml = inputs / "input.toml"
                env = inputs / "http.env"
                binding = inputs / "binding.json"
                toml.write_text(header + section, encoding="utf-8")
                env.write_text(
                    f"SERVERFS_HTTP_API_KEY={token}\n"
                    f"SERVERFS_HTTP_ALLOWED_HOSTS=fixture.invalid,127.0.0.1:{port}\n",
                    encoding="utf-8",
                )
                env.chmod(0o600)
                _private_json(binding, row)
                prefix = [
                    str(python),
                    "-B",
                    "-m",
                    "serverfs_mcp.darwin_instance_cli",
                    "--instance",
                    identity.instance_id,
                ]

                def cli(operation, *args, expected=0, prefix=prefix):
                    result = subprocess.run(
                        [*prefix, operation, "--bridge-id", owner_id, "--managed-shared", *args],
                        capture_output=True,
                        text=True,
                        timeout=90,
                        check=False,
                    )
                    assert result.returncode == expected, f"Shared {operation} refused"
                    return json.loads(result.stdout) if expected == 0 else None

                cli(
                    "shared-stage",
                    "--config",
                    str(toml),
                    "--env-file",
                    str(env),
                    "--binding-file",
                    str(binding),
                    "--http-port",
                    str(port),
                    "--hostname",
                    "fixture.invalid",
                    "--template-app",
                    str(template),
                    "--core-python",
                    str(python),
                )
                proofs[identity.instance_id] = _pin_test_candidate(
                    identity, root / "serverfs.toml", port, python
                )
                _signed_preflight(identity)
                before_gate = (root / "activation.json").read_bytes()
                cli("shared-preflight", "--config", str(toml), "--http-port", str(port), expected=2)
                cli(
                    "shared-start",
                    "--config",
                    str(root / "serverfs.toml"),
                    "--http-port",
                    str(port + 1 if port < 65535 else port - 1),
                    expected=2,
                )
                assert (root / "activation.json").read_bytes() == before_gate
                assert _nothing_registered(identity)
                args = ("--config", str(root / "serverfs.toml"), "--http-port", str(port))
                assert cli("shared-preflight", *args)["state"] == "ready-to-register"
                assert (root / "activation.json").read_bytes() == before_gate
                attempted.add(identity.instance_id)
                assert cli("shared-start", *args)["configuration_state"] == "applied"
                print("MANAGED_SHARED_PUBLIC_CORE_STAGE_PREFLIGHT_START=PASS", flush=True)

            def verify():
                for identity, port, token, root, client in zip(
                    identities, ports, tokens, roots, clients, strict=True
                ):
                    work, _ = load_native_config(root / "serverfs.toml")
                    assert verify_owned_core(port, token, work)
                    assert (
                        NativeOperator(identity.instance_id).status()["configuration_state"]
                        == "applied"
                    )
                    assert asyncio.run(client.call("bridge.ping", {})) == {"status": "ok"}
                assert darwin_service._launchd_job_pid(owner_label) == owner_pid
                assert process_birth(owner_pid) == owner_birth
                assert all(p.read_bytes() == raw for p, raw in owner_files.items())
                assert _protected_launchd_snapshot(labels) == baseline

            verify()
            first_pids = tuple(
                darwin_service._launchd_job_pid(label)
                for label in (i.macos_label("core") for i in identities)
            )
            assert all(pid is not None for pid in first_pids)
            first_births = tuple(process_birth(pid) for pid in first_pids)
            assert all(birth is not None for birth in first_births)
            before_peer = (roots[1] / "activation.json").read_bytes()
            bindings = tuple((root / "shared-bridge-binding.json").read_bytes() for root in roots)
            assert (
                rows[0]["key_id"] != rows[1]["key_id"] and secrets_by_core[0] != secrets_by_core[1]
            )
            print("MANAGED_SHARED_TWO_HTTP_CORES=PASS", flush=True)

            primary = roots[0] / "serverfs.toml"
            with primary.open("a", encoding="utf-8") as stream:
                stream.write("description = 'Core-only metadata update'\n")
            try:
                result = NativeOperator(identities[0].instance_id).restart()
            except Exception:
                from serverfs_mcp import darwin_instance_runtime as runtime
                from serverfs_mcp.darwin_instance_shared_lifecycle import shared_core_status
                from serverfs_mcp.darwin_managed_readiness import effective_revision
                from serverfs_mcp.darwin_managed_shared_core import (
                    capture_installed_shared_core,
                    managed_shared_status,
                )

                identity = identities[0]
                native = shared_core_status(identity)
                pid = native["core_pid"]
                try:
                    captured = capture_installed_shared_core(identity)
                except Exception as exc:
                    print(
                        "SHARED_CAPTURE_FAILURE",
                        type(exc).__name__,
                        str(exc) if type(exc).__name__ == "ActivationError" else "",
                        flush=True,
                    )
                else:
                    observed = managed_shared_status(identity)
                    print(
                        "SHARED_RESTART_REFUSAL",
                        {
                            "registration": native["core_registration"],
                            "pid_present": pid is not None,
                            "listener": pid is not None
                            and runtime._core_listener_owned_by(pid, ports[0]),
                            "anonymous_401": runtime._anonymous_core_401(ports[0]),
                            "receipt": pid is not None
                            and effective_revision(primary.parent, pid) is not None,
                            "configured_matches": (
                                observed["configured_revision"] == captured.revision
                            ),
                            "configuration_state": observed["configuration_state"],
                        },
                        flush=True,
                    )
                raise
            assert result["configuration_state"] == "applied"
            second_pids = tuple(
                darwin_service._launchd_job_pid(i.macos_label("core")) for i in identities
            )
            assert all(pid is not None for pid in second_pids)
            second_births = tuple(process_birth(pid) for pid in second_pids)
            assert (second_pids[0], second_births[0]) != (first_pids[0], first_births[0])
            assert (second_pids[1], second_births[1]) == (first_pids[1], first_births[1])
            assert (roots[1] / "activation.json").read_bytes() == before_peer
            assert bindings == tuple(
                (root / "shared-bridge-binding.json").read_bytes() for root in roots
            )
            verify()
            print("MANAGED_SHARED_CORE_ONLY_PEER_AND_OWNER_UNCHANGED=PASS", flush=True)

            # Exercise the actual installed worker against the complete owner
            # inventory. Preparation has no lifecycle/publication authority.
            request = {
                "generation": secrets.token_hex(16),
                "owner_request": render_request_from_config(*load_native_config(owner_toml)),
                "core_requests": {
                    identity.instance_id: render_request_from_config(
                        *load_native_config(root / "serverfs.toml")
                    )
                    for identity, root in zip(identities, roots, strict=True)
                },
            }

            def prepare(payload, expected):
                result = subprocess.run(
                    [
                        str(source / "agent_bridge/.venv/bin/python"),
                        "-B",
                        "-m",
                        "serverfs_agent_bridge.macos_managed_shared_update",
                        str(owner_root),
                        owner_id,
                        "prepare",
                    ],
                    input=json.dumps(payload),
                    capture_output=True,
                    text=True,
                    timeout=60,
                    check=False,
                )
                assert result.returncode == expected, "Shared worker preparation differs"
                return json.loads(result.stdout) if expected == 0 else None

            receipt = prepare(request, 0)
            assert receipt["previous_generation"] == generation
            assert receipt["generation"] == request["generation"]
            assert receipt["cores"] == sorted(i.instance_id for i in identities)
            assert prepare(request, 0) == receipt
            prepare(
                {
                    **request,
                    "core_requests": {
                        identities[0].instance_id: request["core_requests"][
                            identities[0].instance_id
                        ]
                    },
                },
                2,
            )
            verify()
            print("MANAGED_SHARED_OWNER_WORKER_PREFLIGHT=PASS", flush=True)

            def owner_report(operation):
                result = subprocess.run(
                    [
                        str(python),
                        "-B",
                        "-m",
                        "serverfs_mcp.cli",
                        "owner",
                        operation,
                        "--bridge-id",
                        owner_id,
                        "--json",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=120,
                    check=False,
                )
                assert result.returncode == 0, "Shared owner observation refused"
                report = json.loads(result.stdout)
                assert report["operation"] == operation
                assert report["target_kind"] == "bridge"
                assert all(c["state"] == "ready" for c in report["components"])
                assert not report["owner_restarted"]
                assert bool(report["affected_components"]) == (operation == "validate")
                return report

            assert owner_report("status")["configuration_state"] == "applied"
            attachment_path = owner_root / "attachments.json"
            attachment = json.loads(attachment_path.read_text())
            for entry in attachment["attachments"]:
                if entry["core_id"] == identities[0].instance_id:
                    entry["methods"] = ["bridge.ping", "task.get"]
            attachment_path.write_text(json.dumps(attachment), encoding="utf-8")
            for operation in ("status", "validate"):
                report = owner_report(operation)
                assert report["configuration_state"] == "pending"
                assert report["configured_revision"] is None
                assert report["effective_revision"] == read_record(state).revision
            verify()
            assert (
                tuple(darwin_service._launchd_job_pid(i.macos_label("core")) for i in identities)
                == second_pids
            )
            print("MANAGED_SHARED_OWNER_READ_ONLY_CLI_PENDING=PASS", flush=True)
            if crash_after is None:
                import fcntl

                from serverfs_mcp.lease_identity import alias_lease_id, lock_artifact_name

                lease = owner_root / "locks" / lock_artifact_name(alias_lease_id(aliases[0]))
                protected = {
                    p: p.read_bytes()
                    for p in (
                        *owner_files,
                        owner_root / "owner-scope.json",
                        *(root / "activation.json" for root in roots),
                        *(root / "shared-bridge-binding.json" for root in roots),
                    )
                }
                fd = os.open(lease, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    assert owner_report("status")["configuration_state"] == "pending"
                    for operation in ("validate", "restart"):
                        refused = subprocess.run(
                            [
                                str(python),
                                "-B",
                                "-m",
                                "serverfs_mcp.cli",
                                "owner",
                                operation,
                                "--bridge-id",
                                owner_id,
                                "--json",
                            ],
                            capture_output=True,
                            text=True,
                            timeout=120,
                            check=False,
                        )
                        assert refused.returncode != 0
                        assert json.loads(refused.stdout)["outcome"] == "refused"
                    assert all(p.read_bytes() == raw for p, raw in protected.items())
                    verify()
                    assert (
                        tuple(
                            darwin_service._launchd_job_pid(i.macos_label("core"))
                            for i in identities
                        )
                        == second_pids
                    )
                    assert tuple(process_birth(pid) for pid in second_pids) == second_births
                finally:
                    os.close(fd)
                print("MANAGED_SHARED_OWNER_HELD_LEASE_STATUS_AND_REFUSAL=PASS", flush=True)
            if crash_after is None:
                argv = [
                    str(python),
                    "-B",
                    "-m",
                    "serverfs_mcp.cli",
                    "owner",
                    "restart",
                    "--bridge-id",
                    owner_id,
                ]
            else:
                # Kill only the fresh coordinator process after an actual
                # fsynced journal publication; leave native services running.
                boundary = state if crash_after in {"owner", "committed"} else roots[-1]
                code = """
import contextlib, os, re, signal, sys
from pathlib import Path
from serverfs_mcp import managed_activation as activation
from serverfs_mcp.cli import main
target, owner, boundary = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
assert re.fullmatch(r'shsm-o-[a-f0-9]{10}', owner)
assert target.is_relative_to(Path.home() / 'Library/Application Support/ServerFS/instances')
assert any(re.fullmatch(r'shsm-[abo]-[a-f0-9]{10}', p) for p in target.parts)
original = activation.hold_activation
@contextlib.contextmanager
def wrapped(directory, *args, **kwargs):
    with original(directory, *args, **kwargs) as write:
        def publish(record):
            write(record)
            if directory == target and record.phase == 'applied':
                print('MACOS_NATIVE_JOURNAL_CRASH_BOUNDARY', flush=True)
                os.kill(os.getpid(), signal.SIGKILL)
        yield publish
if boundary == 'committed':
    original_commit = activation.write_shared_commit
    def commit(directory, record):
        original_commit(directory, record)
        if directory == target and record.phase == 'committed':
            print('MACOS_NATIVE_JOURNAL_CRASH_BOUNDARY', flush=True)
            os.kill(os.getpid(), signal.SIGKILL)
    activation.write_shared_commit = commit
else:
    activation.hold_activation = wrapped
raise SystemExit(main(['owner', 'restart', '--bridge-id', owner]))
"""
                argv = [str(python), "-B", "-c", code, str(boundary), owner_id, crash_after]
            result = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                timeout=180,
                check=False,
                close_fds=True,
            )
            if crash_after is None:
                assert result.returncode == 0, "formal Shared owner restart refused"
                report = json.loads(result.stdout)
                assert report["configuration_state"] == "applied"
                assert report["owner_restarted"] and report["cores"] == sorted(
                    i.instance_id for i in identities
                )
            else:
                assert result.returncode == -signal.SIGKILL, "native crash boundary not reached"
                assert "MACOS_NATIVE_JOURNAL_CRASH_BOUNDARY" in result.stdout
            new_bindings = tuple(
                json.loads((root / "shared-bridge-binding.json").read_bytes()) for root in roots
            )
            for identity, root, port, old, new in zip(
                identities, roots, ports, bindings, new_bindings, strict=True
            ):
                prior = json.loads(old)
                assert prior["generation"] != new["generation"]
                assert {k: v for k, v in prior.items() if k != "generation"} == {
                    k: v for k, v in new.items() if k != "generation"
                }
                # Update cleanup proof only after the exact permitted binding change.
                proofs[identity.instance_id] = _pin_test_candidate(
                    identity, root / "serverfs.toml", port, python
                )
            assert new_bindings[0]["generation"] == new_bindings[1]["generation"]
            third_pids = tuple(
                darwin_service._launchd_job_pid(i.macos_label("core")) for i in identities
            )
            assert all(pid is not None for pid in third_pids)
            third_births = tuple(process_birth(pid) for pid in third_pids)
            assert all(
                old != new
                for old, new in zip(
                    zip(second_pids, second_births, strict=True),
                    zip(third_pids, third_births, strict=True),
                    strict=True,
                )
            )
            new_owner = darwin_service._launchd_job_pid(owner_label)
            assert new_owner is not None and (new_owner, process_birth(new_owner)) != (
                owner_pid,
                owner_birth,
            )
            assert (owner_root / "owner-installation.json").read_bytes() == owner_files[
                owner_root / "owner-installation.json"
            ]
            if crash_after is not None:
                marker = read_shared_commit(state)
                committed = crash_after == "committed"
                assert marker.phase == ("committed" if committed else "pending")
                assert marker.core_ids == tuple(sorted(i.instance_id for i in identities))
                assert all(read_record(root).phase == "applied" for root in roots)
                assert read_record(state).phase == (
                    "authorized" if crash_after == "last-core" else "applied"
                )
                _, probe = read_shared_probe_token(state)
                frozen = {
                    path: path.read_bytes()
                    for path in (
                        state / "activation.json",
                        state / "shared-commit.json",
                        *(root / "activation.json" for root in roots),
                    )
                }
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                for port, token, old_client, new, alias, root in zip(
                    ports, tokens, clients, new_bindings, aliases, roots, strict=True
                ):
                    if committed:
                        work, _ = load_native_config(root / "serverfs.toml")
                        assert verify_owned_core(port, token, work)
                        assert NativeOperator(new["core_id"]).status()["configuration_state"] == (
                            "applied"
                        )
                    denied_headers = [{"X-ServerFS-Managed-Probe": probe}]
                    if not committed:
                        denied_headers.append({})
                    for extra_headers in denied_headers:
                        req = urllib.request.Request(
                            f"http://127.0.0.1:{port}/mcp",
                            data=json.dumps(
                                {
                                    "jsonrpc": "2.0",
                                    "id": 1,
                                    "method": "tools/call",
                                    "params": {"name": "list_workdirs", "arguments": {}},
                                }
                            ).encode(),
                            headers={
                                "Authorization": "Bearer " + token,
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
                    client = CoreBridgeClientV2(
                        socket,
                        bridge_id=owner_id,
                        core_id=new["core_id"],
                        key_id=new["key_id"],
                        secret=bytes.fromhex(new["secret_hex"]),
                        workdir_alias=alias,
                        policy_revision=new["workdirs"][0]["policy_revision"],
                        managed_generation=new["generation"],
                        timeout_seconds=4,
                    )
                    with pytest.raises(CoreBridgeClientV2Error):
                        asyncio.run(old_client.call("bridge.ping", {}))
                    if committed:
                        assert asyncio.run(client.call("bridge.ping", {})) == {"status": "ok"}
                    else:
                        with pytest.raises(CoreBridgeClientV2Error):
                            asyncio.run(client.call("bridge.ping", {}))
                    with pytest.raises(CoreBridgeClientV2Error):
                        asyncio.run(client.call("bridge.ping", {"managed_probe_token": probe}))
                observed = prepare(
                    {**request, "generation": secrets.token_hex(16)},
                    0 if committed else 2,
                )
                if committed:
                    assert observed["previous_generation"] == new_bindings[0]["generation"]
                assert all(path.read_bytes() == raw for path, raw in frozen.items())
                assert _protected_launchd_snapshot(labels) == baseline
                if committed:
                    print("MACOS_NATIVE_HARD_CRASH_COMMITTED_ADMITTED=PASS", flush=True)
                else:
                    print(f"MACOS_NATIVE_HARD_CRASH_{crash_after.upper()}_FENCED=PASS", flush=True)
                accepted = True
            else:
                for identity, port, token, root, client in zip(
                    identities, ports, tokens, roots, clients, strict=True
                ):
                    work, _ = load_native_config(root / "serverfs.toml")
                    assert verify_owned_core(port, token, work)
                    assert NativeOperator(identity.instance_id).status()["configuration_state"] == (
                        "applied"
                    )
                    with pytest.raises(CoreBridgeClientV2Error):
                        asyncio.run(client.call("bridge.ping", {}))
                assert _protected_launchd_snapshot(labels) == baseline
                assert owner_report("status")["configuration_state"] == "applied"
                print("MANAGED_SHARED_OWNER_READ_ONLY_CLI_APPLIED=PASS", flush=True)
                print("MANAGED_SHARED_OWNER_FORMAL_RESTART_AND_ISOLATION=PASS", flush=True)
                accepted = True
    finally:
        for identity, root in reversed(tuple(zip(identities, roots, strict=True))):
            try:
                if not root.parent.exists():
                    assert identity.instance_id not in attempted
                    assert darwin_service._launchd_job_pid(identity.macos_label("core")) is None
                    continue
                proof = proofs[identity.instance_id]
                status = _registration_state(identity)
                if status == "registered":
                    stop_shared_core(identity)
                assert status != "unknown" and _nothing_registered(identity)
                _drop_only_test_owner(identity, root.parent, proof)
            except Exception as exc:
                errors.append(f"{identity.instance_id}: {type(exc).__name__}")
        if owner_created:
            try:
                if owner_attempted:
                    assert owner_manifest is not None
                    assert (owner_service_home / "services.json").read_bytes() == owner_manifest
                    status = _manager(owner_identity, "status", "agent-bridge")
                    if status in {"enabled", "requires-approval"}:
                        _manager(owner_identity, "unregister", "agent-bridge")
                    assert _manager(owner_identity, "status", "agent-bridge") in {
                        "not-registered",
                        "not-found",
                    }
                    _wait_component_stopped(owner_identity, "bridge", timeout=20)
                assert not darwin_service._launchd_job_present(owner_label)
                assert not resources.socket_path.exists() and not resources.socket_path.is_symlink()
                if resources.socket_path.parent.exists():
                    resources.socket_path.parent.rmdir()
                shutil.rmtree(owner_service_home.parent)
                assert not owner_service_home.parent.exists()
            except Exception as exc:
                errors.append(f"Shared owner cleanup: {type(exc).__name__}")
        if _protected_launchd_snapshot(labels) != baseline:
            errors.append("protected launchd baseline changed")
        if not errors and all(not root.parent.exists() for root in roots):
            shutil.rmtree(scratch)
        if errors or _active_shsm_labels() or _shsm_residuals():
            pytest.fail("isolated cleanup unverified; preserve state: " + "; ".join(errors))
    assert accepted
    print("MANAGED_SHARED_FIXTURE_CLEANUP_AND_PRODUCTION_UNCHANGED=PASS", flush=True)
