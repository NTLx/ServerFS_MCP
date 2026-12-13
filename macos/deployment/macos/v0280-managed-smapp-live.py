"""Create-only live managed Core SMAppService fixture; no production mutation.

Requires an explicit --execute. Never bypass Login Items approval. Preserve
fixture state if exact unregister, process exit or ownership cannot be verified.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from serverfs_mcp import darwin_instance_runtime as runtime
from serverfs_mcp import darwin_managed_readiness as readiness
from serverfs_mcp import darwin_service
from serverfs_mcp.darwin_instances import APP_NAME, instance_service_home
from serverfs_mcp.darwin_managed_lifecycle import stop_managed_core
from serverfs_mcp.instance_identity import InstanceIdentity
from serverfs_mcp.managed_policy_input import _directory

_PROTECTED = (
    "com.ntlx.serverfs.tunnel",
    "com.ntlx.serverfs.bridge",
    "com.ntlx.serverfs.cloudflare",
    "com.ntlx.serverfs.http-origin",
)


def peers(exclude):
    result = subprocess.run(
        ["launchctl", "list"],
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    )
    labels = {
        line.split()[-1]
        for line in result.stdout.splitlines()
        if line.split() and line.split()[-1].startswith("com.ntlx.serverfs.")
    }
    return {
        label: darwin_service._launchd_job_pid(label)
        for label in sorted(labels.union(_PROTECTED) - {exclude})
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--execute", action="store_true", required=True)
    parser.add_argument("--migrate", action="store_true")
    parser.add_argument("--connectors", action="store_true")
    args = parser.parse_args()
    target = "b15b-" + secrets.token_hex(8)
    identity = InstanceIdentity(instance_id=target)
    label = identity.macos_label("core")
    root = instance_service_home(identity)
    assert not root.parent.exists() and not root.parent.is_symlink()
    assert not darwin_service._launchd_job_present(label)
    baseline = peers(label)
    temporary = Path(tempfile.mkdtemp(prefix="serverfs-b15b-macos-")).resolve()
    os.chmod(temporary, 0o700)
    staged = False
    installed = None
    port = None
    try:
        data = temporary / "data"
        data.mkdir(mode=0o700)
        (data / "hello.txt").write_text("fixture")
        operator_dir = temporary / "operator"
        operator_dir.mkdir(mode=0o700)
        source_policy = operator_dir / "serverfs.toml"
        policy = source_policy

        def configure(ro, description):
            policy.write_text(
                f"[[workdirs]]\nalias = 'fixture'\npath = '{data}'\n"
                f"read_only = {str(ro).lower()}\ndescription = '{description}'\n",
                encoding="utf-8",
            )
            policy.chmod(0o600)

        configure(False, "initial")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        token = secrets.token_hex(32)
        env = operator_dir / "core.env"
        env.write_text(
            f"SERVERFS_HTTP_API_KEY={token}\n"
            f"SERVERFS_HTTP_ALLOWED_HOSTS=fixture.invalid,127.0.0.1:{port}\n",
            encoding="utf-8",
        )
        env.chmod(0o600)
        build = temporary / "build"
        result = subprocess.run(
            [
                "bash",
                str(Path(__file__).resolve().parents[2] / "native/macos/service_manager/build.sh"),
                str(build),
            ],
            capture_output=True,
            text=True,
            timeout=180,
        )
        if result.returncode:
            print("ISOLATED_SIGNED_APP_BUILD=FAILED", file=sys.stderr, flush=True)
            raise SystemExit(4)
        print("ISOLATED_SIGNED_APP_BUILD=PASS", flush=True)
        result = subprocess.run(
            [
                sys.executable,
                "-B",
                "-m",
                "serverfs_mcp.darwin_instance_cli",
                "--instance",
                target,
                "stage",
                "--config",
                str(source_policy),
                "--env-file",
                str(env),
                "--http-port",
                str(port),
                "--hostname",
                "fixture.invalid",
                "--template-app",
                str(build / APP_NAME),
                *([] if args.migrate else ["--managed-policy"]),
            ],
            capture_output=True,
            text=True,
            timeout=180,
        )
        if result.returncode != 0:
            raise RuntimeError("public file-only staging CLI refused")
        print("PUBLIC_MACOS_STAGE_CLI=PASS", flush=True)
        staged = True
        _, installed = runtime._load_owned(identity)
        assert set(installed["services"]) == {"http-origin"}

        def stage_fixture_connectors():
            nonlocal installed
            ingress = temporary / "ingress"
            ingress.mkdir(mode=0o700)
            dummy = ingress / "fixture-connector"
            dummy.write_text("#!/bin/sh\nexec /bin/sleep 600\n")
            dummy.chmod(0o700)
            token_file = ingress / "cloudflare.token"
            control = ingress / "control.key"
            bearer = ingress / "bearer.key"
            for path, value in (
                (token_file, secrets.token_hex(32)),
                (control, secrets.token_hex(32)),
                (bearer, f"Bearer {token}"),
            ):
                path.write_text(value)
                path.chmod(0o600)
            runtime.stage_cloudflare_connector(identity, dummy, token_file)
            _, installed = runtime._load_owned(identity)
            runtime.stage_openai_http_connector(
                identity,
                dummy,
                "tunnel_" + secrets.token_hex(16),
                control,
                bearer,
            )
            _, installed = runtime._load_owned(identity)
            return ingress, (token_file, control, bearer)

        if args.connectors and args.migrate:
            ingress, (token_file, control, bearer) = stage_fixture_connectors()
            original_connector_inputs = tuple(
                path.read_bytes() for path in (token_file, control, bearer)
            )
            original_connector_specs = {
                key: spec.copy()
                for key, spec in installed["services"].items()
                if key != "http-origin"
            }
        if args.migrate:
            from serverfs_mcp.managed_http_probe import verify_file_core

            legacy_manifest = (root / "services.json").read_bytes()
            auth_before = (root / "http-origin-environment.json").read_bytes()
            manager_path = runtime._manager_path(identity)
            manager_bytes = manager_path.read_bytes()
            assert runtime.start_component(identity, "core")["registration"] == "enabled"
            assert verify_file_core(port, token, (("fixture", "read-write"),))
            if args.connectors:
                for component in ("cloudflare", "openai"):
                    runtime.start_component(identity, component)
            denied = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-m",
                    "serverfs_mcp.cli",
                    "migrate-v0270",
                    "--instance",
                    target,
                ],
                capture_output=True,
                timeout=60,
            )
            assert denied.returncode != 0
            assert (root / "services.json").read_bytes() == legacy_manifest
            assert not (root / "services.v0270.json").exists()
            if args.connectors:
                for component in ("cloudflare", "openai"):
                    runtime.stop_component(identity, component)
            runtime.stop_component(identity, "core")
            # Model interruption immediately after durable backup publication.
            # Both signed registration preflight and raw launcher must refuse.
            runtime._new_private_file(root / "services.v0270.json", legacy_manifest)
            launcher = manager_path.parent.parent / "Resources/serverfs-service-launcher"
            for argv in (
                [str(manager_path), "register", "http-origin"],
                [str(launcher), target, "http-origin"],
            ):
                refused = subprocess.run(argv, capture_output=True, timeout=15)
                assert refused.returncode != 0
            assert runtime._manager(identity, "status", "http-origin") in {
                "not-registered",
                "not-found",
            }
            assert not runtime._anonymous_core_401(port)
            assert (root / "services.json").read_bytes() == legacy_manifest
            print("REAL_SMAPP_INTERRUPTED_MIGRATION_LEGACY_START_REFUSED=PASS", flush=True)
            from serverfs_mcp.managed_activation import ActivationRecord, hold_activation
            from serverfs_mcp.managed_policy_input import capture_candidate, file_core_revision

            runtime._new_private_file(root / "serverfs.toml", source_policy.read_bytes())
            revision = file_core_revision(
                capture_candidate(
                    root,
                    protected_directories=(
                        *runtime._managed_protected(root, identity.instance_id),
                        source_policy.parent,
                    ),
                )
            )
            with hold_activation(root) as write:
                write(ActivationRecord("blocked", "0" * 64, "1" * 32))
            unexpected_gate = (root / "activation.json").read_bytes()
            refused = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-m",
                    "serverfs_mcp.cli",
                    "migrate-v0270",
                    "--instance",
                    target,
                ],
                capture_output=True,
                timeout=60,
            )
            assert refused.returncode != 0
            assert (root / "services.json").read_bytes() == legacy_manifest
            assert (root / "activation.json").read_bytes() == unexpected_gate
            with hold_activation(root) as write:
                write(ActivationRecord("blocked", revision, "2" * 32))
            expected_gate = (root / "activation.json").read_bytes()
            result = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-m",
                    "serverfs_mcp.cli",
                    "migrate-v0270",
                    "--instance",
                    target,
                ],
                capture_output=True,
                timeout=60,
            )
            _, installed = runtime._load_owned(identity)
            assert result.returncode == 0, "offline file-only migration refused"
            assert json.loads(result.stdout)["migrated"] is True
            assert (root / "services.v0270.json").read_bytes() == legacy_manifest
            assert (root / "http-origin-environment.json").read_bytes() == auth_before
            assert (root / "serverfs.toml").read_bytes() == source_policy.read_bytes()
            assert (root / "activation.json").read_bytes() == expected_gate
            if args.connectors:
                for key, spec in original_connector_specs.items():
                    assert installed["services"][key] == {**spec, "working_directory": str(root)}
                assert (
                    tuple(path.read_bytes() for path in (token_file, control, bearer))
                    == original_connector_inputs
                )
                print("REAL_SMAPP_MIGRATION_CONNECTOR_IDENTITIES_PRESERVED=PASS", flush=True)
            print("REAL_SMAPP_MIGRATION_RETRY_PRESERVES_GATE=PASS", flush=True)
            assert runtime._manager_path(identity) == manager_path
            assert manager_path.read_bytes() == manager_bytes
            print("REAL_SMAPP_LEGACY_FILE_ONLY_MIGRATION=PASS", flush=True)
        policy = root / "serverfs.toml"
        assert runtime._manager(identity, "status", "http-origin") in {
            "not-registered",
            "not-found",
        }
        assert peers(label) == baseline
        print("REAL_SMAPP_STAGED_NOT_REGISTERED=PASS", flush=True)

        def operator(verb, expected=0):
            # Instrument real callbacks in the child, without replacing their
            # outcomes. Print only fixed stage names and exception classes.
            diagnostic = """
import functools, socket, sys
from serverfs_mcp import darwin_instance_runtime as rt
from serverfs_mcp import darwin_managed_lifecycle as lc
from serverfs_mcp import darwin_service as ds
from serverfs_mcp.instance_operator import main

def trace(module, name):
    original = getattr(module, name)
    @functools.wraps(original)
    def wrapped(*args, **kw):
        try:
            value = original(*args, **kw)
        except Exception as exc:
            print("NATIVE_STAGE_FAILED", name, type(exc).__name__, file=sys.stderr)
            if name == "_assert_available_port":
                port = args[2]
                for reuse in (False, True):
                    try:
                        with socket.socket() as probe:
                            if reuse:
                                probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                            probe.bind(("127.0.0.1", port))
                    except OSError as err:
                        print("PORT_BIND_PROBE", reuse, err.errno, file=sys.stderr)
                    else:
                        print("PORT_BIND_PROBE", reuse, "available", file=sys.stderr)
            raise
        if name == "_manager":
            print("NATIVE_MANAGER", args[1], value, file=sys.stderr)
        else:
            print("NATIVE_STAGE_OK", name, file=sys.stderr)
        return value
    setattr(module, name, wrapped)

for module, names in (
    (rt, ("_manager", "_assert_available_port", "_wait_component_ready",
          "_managed_file_candidate", "_core_details")),
    (ds, ("_wait_process_exit", "_launchd_job_present")),
    (lc, ("_stop_verified", "verify_file_core")),
):
    for name in names:
        trace(module, name)
raise SystemExit(main())
"""
            result = subprocess.run(
                [sys.executable, "-B", "-c", diagnostic, verb, "--instance", target, "--json"],
                capture_output=True,
                text=True,
                timeout=120,
            )
            doc = json.loads(result.stdout)
            if result.returncode != expected:
                for line in result.stderr.splitlines():
                    if line.startswith(("NATIVE_STAGE_", "NATIVE_MANAGER ", "PORT_BIND_PROBE ")):
                        print(line, flush=True)
                print(
                    "OPERATOR_REFUSED",
                    verb,
                    result.returncode,
                    doc.get("reason_code"),
                    doc.get("configuration_state"),
                    flush=True,
                )
                try:
                    print(
                        "REGISTRATION_STATE",
                        runtime._manager(identity, "status", "http-origin"),
                        flush=True,
                    )
                except Exception:
                    print("REGISTRATION_STATE_UNVERIFIED", flush=True)
                raise RuntimeError("unexpected managed operator result")
            return doc

        async def exercise(ro, desc, create=False):
            import httpx2
            from mcp import Client
            from mcp.client.streamable_http import streamable_http_client

            async with httpx2.AsyncClient(
                headers={"Authorization": f"Bearer {token}"},
                timeout=8,
                trust_env=False,
            ) as http:
                transport = streamable_http_client(
                    f"http://127.0.0.1:{port}/mcp",
                    http_client=http,
                    terminate_on_close=False,
                )
                async with Client(transport, mode="2026-07-28", raise_exceptions=True) as client:
                    result = await client.call_tool("list_workdirs", {})
                    assert not result.is_error
                    rows = result.structured_content["workdirs"]
                    assert len(rows) == 1 and rows[0]["description"] == desc
                    assert rows[0]["access"] == ("read-only" if ro else "read-write")
                    result = await client.call_tool(
                        "read_text_file", {"workdir": "fixture", "path": "hello.txt"}
                    )
                    assert not result.is_error
                    if create or ro:
                        name = "denied.txt" if ro else "created.txt"
                        result = await client.call_tool(
                            "create_text_file",
                            {"workdir": "fixture", "path": name, "content": "fixture"},
                        )
                        assert bool(result.is_error) == ro
                        assert (data / name).exists() != ro

        def restart():
            result = operator("restart")
            assert result["configuration_state"] == "applied"
            rev = result["effective_revision"]
            assert rev and rev == result["configured_revision"]
            pid = darwin_service._launchd_job_pid(label)
            birth = readiness.process_birth(pid)
            assert pid and birth and runtime._core_listener_owned_by(pid, port)
            assert readiness.effective_revision(root, pid) == rev
            return (pid, birth), rev

        first, rev1 = restart()
        asyncio.run(exercise(False, "initial", create=True))
        print("REAL_SMAPP_INITIAL_RW=PASS", flush=True)
        configure(False, "metadata")
        pending = operator("status")
        assert pending["configuration_state"] == "pending" and pending["effective_revision"] == rev1
        second, rev2 = restart()
        assert second != first and rev2 != rev1
        asyncio.run(exercise(False, "metadata"))
        print("REAL_SMAPP_METADATA_RESTART=PASS", flush=True)
        policy.write_text("invalid TOML", encoding="utf-8")
        refused = operator("restart", 2)
        assert refused["configuration_state"] == "invalid" and refused["effective_revision"] == rev2
        assert darwin_service._launchd_job_pid(label) == second[0]
        assert readiness.process_birth(second[0]) == second[1]
        asyncio.run(exercise(False, "metadata"))
        print("REAL_SMAPP_INVALID_PRECHECK_PRESERVES_CORE=PASS", flush=True)
        configure(True, "revoked")
        third, rev3 = restart()
        assert third != second and rev3 != rev2
        asyncio.run(exercise(True, "revoked"))
        assert (data / "created.txt").read_text() == "fixture"
        print("REAL_SMAPP_RO_REVOKES_WRITE=PASS", flush=True)
        stop_managed_core(identity, home=None)
        child_code = (
            "import os,sys; from pathlib import Path; "
            "from serverfs_mcp.managed_activation import ActivationRecord,hold_activation\n"
            "with hold_activation(Path(sys.argv[1])) as write:\n"
            "    write(ActivationRecord('blocked',sys.argv[2],'e'*32))\n"
            "    write(ActivationRecord('authorized',sys.argv[2],'e'*32))\n"
            "    os._exit(17)\n"
        )
        child = subprocess.run(
            [sys.executable, "-B", "-c", child_code, str(root), rev3],
            capture_output=True,
            timeout=15,
        )
        assert child.returncode == 17
        interrupted = operator("status")
        assert interrupted["configuration_state"] == "failed"
        assert interrupted["effective_revision"] is None
        log = root / "logs/core.stderr.log"
        previous = log.read_bytes() if log.exists() else b""
        assert runtime._manager(identity, "register", "http-origin") == "enabled"
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            current = log.read_bytes() if log.exists() else b""
            assert current.startswith(previous)
            if b"interrupted activation is not authorized" in current[len(previous) :]:
                break
            time.sleep(0.2)
        else:
            raise AssertionError("native launch did not prove interrupted authorization refusal")
        assert not runtime._anonymous_core_401(port)
        stop_managed_core(identity, home=None)
        assert not darwin_service._launchd_job_present(label)
        print("REAL_SMAPP_CRASHED_MANAGER_RAW_START_REFUSED=PASS", flush=True)
        fourth, rev4 = restart()
        assert fourth != third and rev4 == rev3
        asyncio.run(exercise(True, "revoked"))
        print("REAL_SMAPP_EXPLICIT_RECOVERY=PASS", flush=True)
        # Exercise repeat starts without changing policy or App identity.
        for _ in range(3):
            last = fourth
            fourth, same = restart()
            assert fourth != last and same == rev3
            asyncio.run(exercise(True, "revoked"))
        print("REAL_SMAPP_THREE_CONSECUTIVE_RESTARTS=PASS", flush=True)
        if args.connectors:
            if not args.migrate:
                stop_managed_core(identity, home=None)
                ingress, (token_file, control, bearer) = stage_fixture_connectors()
            before, _ = restart()
            for component in ("cloudflare", "openai"):
                runtime.start_component(identity, component)
            connector_labels = tuple(identity.macos_label(c) for c in ("cloudflare", "openai"))
            connector_pids = tuple(
                darwin_service._launchd_job_pid(connector_label)
                for connector_label in connector_labels
            )
            assert all(connector_pids)
            auth_before = tuple(path.read_bytes() for path in (token_file, control, bearer))
            configure(False, "with connectors")
            after, _ = restart()
            assert before != after
            assert (
                tuple(
                    darwin_service._launchd_job_pid(connector_label)
                    for connector_label in connector_labels
                )
                == connector_pids
            )
            asyncio.run(exercise(False, "with connectors"))
            good = policy.read_bytes()
            policy.write_bytes(good.replace(str(data).encode(), str(ingress).encode()))
            operator("restart", 3)
            assert darwin_service._launchd_job_pid(label) == after[0]
            assert readiness.process_birth(after[0]) == after[1]
            assert (
                tuple(
                    darwin_service._launchd_job_pid(connector_label)
                    for connector_label in connector_labels
                )
                == connector_pids
            )
            policy.write_bytes(good)
            assert tuple(path.read_bytes() for path in (token_file, control, bearer)) == auth_before
            assert runtime._load_owned(identity)[1] == installed
            print("REAL_SMAPP_CONNECTORS_UNCHANGED_AND_PRIVATE_INPUT_REFUSED=PASS", flush=True)
    finally:
        if staged:
            assert runtime._load_owned(identity)[1] == installed
            for key, component in (("cloudflare", "cloudflare"), ("tunnel", "openai")):
                if key in installed["services"]:
                    if runtime._manager(identity, "status", key) not in {
                        "not-registered",
                        "not-found",
                    }:
                        runtime.stop_component(identity, component)
                    assert not darwin_service._launchd_job_present(identity.macos_label(component))
            stop_managed_core(identity, home=None)
            assert runtime._manager(identity, "status", "http-origin") in {
                "not-registered",
                "not-found",
            }
            assert not darwin_service._launchd_job_present(label)
            try:
                connection = socket.create_connection(("127.0.0.1", port), timeout=1)
            except ConnectionRefusedError:
                pass
            else:
                connection.close()
                raise RuntimeError("fixture listener remains active")
            # The product unstage intentionally preserves managed TOML. This
            # test alone owns every file within its unique newly created root.
            with _directory(root):
                assert {item.name for item in root.parent.iterdir()} == {"service-manager"}
                assert not any(item.is_symlink() for item in root.rglob("*"))
                assert runtime._load_owned(identity)[1] == installed
                shutil.rmtree(root)
                root.parent.rmdir()
        assert not root.parent.exists()
        assert peers(label) == baseline
        shutil.rmtree(temporary)
        print("REAL_SMAPP_FIXTURE_CLEANUP_AND_PEERS_UNCHANGED=PASS", flush=True)
    print("REAL_MACOS_MANAGED_SMAPP_ACCEPTANCE=PASS", flush=True)


if __name__ == "__main__":
    main()
