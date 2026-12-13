"""Real, create-only named managed Core Scheduler acceptance.
Requires SERVERFS_V0280_NATIVE_WHEEL and SERVERFS_V0280_NATIVE_SHA256
from a preceding offline locked-source build of the 0.28.0 native wheel.
Only the randomly named fixture task, private installation and test data may
be changed. Preserve evidence if verified cleanup is impossible.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import secrets
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
NATIVE: Path
SHA256: str


def stage_dummy_connectors(core, command, run, pins, profiles, scheduler):
    """Install only disposable local WindowsApplication providers."""
    from serverfs_mcp.windows_private_artifacts import protect_new_file
    from serverfs_mcp.windows_v25 import storage

    target = core.instance_id
    assert target.startswith("b15b-")
    scripts = REPO / "deployment/windows"

    token = next(
        line.split("=", 1)[1]
        for line in Path(core.settings["auth_file"]).read_text().splitlines()
        if line.startswith("SERVERFS_HTTP_API_KEY=")
    )
    for component, binary_name, credentials in (
        ("cloudflare", "cloudflared.exe", {"token_file": "cloudflare.token"}),
        (
            "openai",
            "tunnel-client.exe",
            {
                "control_plane_key_file": "control.key",
                "core_auth_header_file": "bearer.key",
            },
        ),
    ):
        command(
            str(scripts / "install-v25-runtime.py"),
            "--instance",
            target,
            "--component",
            component,
            *pins,
        )
        folder = storage.home(component, target)
        binary = folder / binary_name
        source = (
            "using System; using System.Diagnostics; using System.IO;"
            "using System.Threading; public class Fixture { public static void Main() {"
            "File.WriteAllText(Path.Combine(AppDomain.CurrentDomain.BaseDirectory,"
            '"child.pid"), Process.GetCurrentProcess().Id.ToString());'
            "Thread.Sleep(600000); } }"
        )
        script = (
            "$ErrorActionPreference='Stop';"
            "Add-Type -TypeDefinition '"
            + source.replace("'", "''")
            + "' -OutputAssembly '"
            + str(binary).replace("'", "''")
            + "' -OutputType WindowsApplication"
        )
        run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script])
        protect_new_file(binary, core.sid)
        options = {"port": core.settings["port"], "hostname": "fixture.invalid"}
        for field, name in credentials.items():
            path = folder / name
            path.write_text(
                f"Bearer {token}" if field == "core_auth_header_file" else secrets.token_hex(32),
                encoding="utf-8",
            )
            protect_new_file(path, core.sid)
            options[field] = str(path)
        options.update(
            {"cloudflared": str(binary)}
            if component == "cloudflare"
            else {"tunnel_client": str(binary), "tunnel_id": "tunnel_" + secrets.token_hex(16)}
        )
        args = [
            part
            for k, value in options.items()
            for part in ("--" + k.replace("_", "-"), str(value))
        ]
        command(
            "-m",
            "serverfs_mcp.windows_v25.cli",
            component,
            "--instance",
            target,
            "configure",
            *args,
        )
        profile = storage.load(component, target)
        profiles.append(profile)
        scheduler.install(profile)


def exercise_file_only_helper(temp, out, wheel, uv, run, target, baseline, saved):
    """Exercise the real create-only installer and managed file-only helper."""
    from serverfs_mcp.windows_cloudflare_security import _no_reparse_components
    from serverfs_mcp.windows_v25 import readiness, storage
    from serverfs_mcp.windows_v25.tasks import Scheduler

    scheduler = Scheduler()
    base = storage.root(target)
    assert target.startswith("b15b-") and not base.exists()
    native = out / NATIVE.name
    shutil.copyfile(NATIVE, native)
    controller = temp / "controller"
    run([uv, "venv", "--offline", "--python", "3.12.10", str(controller)])
    ctl = controller / "Scripts/python.exe"
    requirements = temp / "requirements.txt"
    run(
        [
            uv,
            "export",
            "--frozen",
            "--offline",
            "--no-dev",
            "--no-emit-project",
            "--no-hashes",
            "--format",
            "requirements-txt",
            "--output-file",
            str(requirements),
        ]
    )
    run(
        [
            uv,
            "pip",
            "install",
            "--offline",
            "--python",
            str(ctl),
            "--no-deps",
            "--only-binary",
            ":all:",
            "-r",
            str(requirements),
            str(wheel),
            str(native),
        ]
    )
    run([uv, "pip", "check", "--python", str(ctl)])

    def command(*args):
        return run([str(ctl), "-I", "-B", *args], timeout=300)

    def lifecycle(verb):
        return command("-m", "serverfs_mcp.windows_v25.cli", "core", "--instance", target, verb)

    def operator(verb):
        return json.loads(
            command("-m", "serverfs_mcp.instance_operator", verb, "--instance", target, "--json")
        )

    root = temp / "data"
    root.mkdir()
    source = temp / "file-only.toml"

    def policy(read_only):
        return (
            f"[[workdirs]]\nalias = 'docs'\npath = '{root.as_posix()}'\n"
            f"read_only = {str(read_only).lower()}\n"
        )

    source.write_text(policy(True), encoding="utf-8")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    manifest = None
    scripts = REPO / "deployment/windows"
    try:
        command(
            str(scripts / "install-v25-runtime.py"),
            "--instance",
            target,
            "--component",
            "core",
            "--wheel-dir",
            str(out),
            "--core-sha256",
            hashlib.sha256(wheel.read_bytes()).hexdigest(),
            "--native-sha256",
            SHA256,
        )
        result = json.loads(
            command(
                str(scripts / "configure-v25-private.py"),
                "--core",
                target,
                str(port),
                "fixture.invalid",
                str(source),
                "--managed-file-only",
            )
        )
        manifest = storage.load("core", target)
        assert result["policy_mode"] == manifest.settings["policy_mode"] == "managed-file-only"
        assert result["bridge_mode"] == "disabled" and result["registered"] is False
        assert "generation" not in result and not (base / "services/bridge").exists()
        assert not scheduler.status(manifest)["registered"] and baseline() == saved
        lifecycle("install")
        lifecycle("start")
        initial = readiness._current_identity(manifest)
        registration = scheduler._task_xml(manifest, missing_ok=False)
        assert initial and registration
        installed_policy = Path(manifest.settings["config"])
        auth = Path(manifest.settings["auth_file"])
        auth_bytes = auth.read_bytes()
        token = next(
            line.split("=", 1)[1]
            for line in auth_bytes.decode().splitlines()
            if line.startswith("SERVERFS_HTTP_API_KEY=")
        )

        async def probe(name, writable):
            import httpx2
            from mcp import Client
            from mcp.client.streamable_http import streamable_http_client

            async with httpx2.AsyncClient(
                headers={"Authorization": f"Bearer {token}"}, timeout=12, trust_env=False
            ) as http:
                transport = streamable_http_client(
                    f"http://127.0.0.1:{port}/mcp", http_client=http, terminate_on_close=False
                )
                async with Client(transport, mode="2026-07-28", raise_exceptions=True) as client:
                    result = await client.call_tool(
                        "create_text_file",
                        {
                            "workdir": "docs",
                            "path": name,
                            "content": "fixture",
                        },
                    )
                    assert bool(result.is_error) != writable
                    assert (root / name).is_file() == writable

        assert operator("status")["configuration_state"] == "applied"
        asyncio.run(probe("denied.txt", False))
        print("FRESH_MANAGED_HELPER_READ_ONLY=PASS", flush=True)
        installed_policy.write_text(policy(False), encoding="utf-8")
        assert operator("restart")["configuration_state"] == "applied"
        asyncio.run(probe("allowed.txt", True))
        assert readiness._current_identity(manifest) != initial
        assert scheduler._task_xml(manifest, missing_ok=False) == registration
        installed_policy.write_text(policy(True), encoding="utf-8")
        assert operator("restart")["configuration_state"] == "applied"
        asyncio.run(probe("denied-again.txt", False))
        assert storage.load("core", target) == manifest and auth.read_bytes() == auth_bytes
        assert scheduler._task_xml(manifest, missing_ok=False) == registration
        assert baseline() == saved
        print("FRESH_MANAGED_HELPER_RESTART_AND_REVOCATION=PASS", flush=True)
    finally:
        # If initial staging did not complete, retain partial state for diagnosis.
        if manifest is not None:
            assert storage.load("core", target) == manifest
            if scheduler.status(manifest)["registered"]:
                scheduler.stop(manifest)
                scheduler.uninstall(manifest)
            assert not scheduler.status(manifest)["registered"]
            assert readiness._current_identity(manifest) is None
            assert baseline() == saved
            _no_reparse_components(base)
            shutil.rmtree(base)
            assert not base.exists()
            print("FRESH_MANAGED_HELPER_CLEANUP_AND_PEERS_UNCHANGED=PASS", flush=True)
    print("REAL_WINDOWS_FRESH_MANAGED_FILE_ONLY_ACCEPTANCE=PASS", flush=True)


def exercise_owned(
    temp,
    out,
    wheel,
    uv,
    run,
    target,
    baseline,
    saved,
    *,
    migrate=False,
    combined=False,
    with_connectors=False,
):
    """Use the product installers and the actual Scheduler, not test doubles."""
    from serverfs_mcp.windows_cloudflare_security import _no_reparse_components
    from serverfs_mcp.windows_v25 import readiness, storage
    from serverfs_mcp.windows_v25.bridge_peer_job import require_job_absent
    from serverfs_mcp.windows_v25.bridge_resources import WindowsBridgeResources
    from serverfs_mcp.windows_v25.tasks import Scheduler

    scheduler = Scheduler()
    base = storage.root(target)
    assert not base.exists()
    native = out / NATIVE.name
    shutil.copyfile(NATIVE, native)
    run([uv, "build", "--wheel", "--offline", "--out-dir", str(out), str(REPO / "agent_bridge")])
    (bridge_wheel,) = out.glob("serverfs_agent_bridge-*-py3-none-win_amd64.whl")
    with zipfile.ZipFile(bridge_wheel) as archive:
        name = "serverfs_agent_bridge/windows_managed_attachment.py"
        assert archive.read(name) == (REPO / "agent_bridge/src" / name).read_bytes()

    controller = temp / "controller"
    run([uv, "venv", "--offline", "--python", "3.12.10", str(controller)])
    ctl = controller / "Scripts/python.exe"
    requirements = temp / "requirements.txt"
    run(
        [
            uv,
            "export",
            "--frozen",
            "--offline",
            "--no-dev",
            "--no-emit-project",
            "--no-hashes",
            "--format",
            "requirements-txt",
            "--output-file",
            str(requirements),
        ]
    )
    run(
        [
            uv,
            "pip",
            "install",
            "--offline",
            "--python",
            str(ctl),
            "--no-deps",
            "--only-binary",
            ":all:",
            "-r",
            str(requirements),
            str(wheel),
            str(native),
        ]
    )
    run([uv, "pip", "check", "--python", str(ctl)])

    def command(*args, timeout=300):
        return run([str(ctl), "-I", "-B", *args], timeout=timeout)

    pins = [
        "--wheel-dir",
        str(out),
        "--core-sha256",
        hashlib.sha256(wheel.read_bytes()).hexdigest(),
        "--native-sha256",
        SHA256,
    ]
    scripts = REPO / "deployment/windows"
    source = temp / "owned.toml"
    roots = [temp / "repo-a", temp / "repo-b", temp / "repo-c"]
    git = shutil.which("git")
    assert git
    for root in roots:
        root.mkdir()
        if not migrate:
            run([git, "init", "--quiet", str(root)])
            run(
                [
                    git,
                    "-C",
                    str(root),
                    "-c",
                    "user.name=Fixture",
                    "-c",
                    "user.email=fixture@invalid",
                    "-c",
                    "commit.gpgsign=false",
                    "-c",
                    "core.hooksPath=NUL",
                    "commit",
                    "--quiet",
                    "--allow-empty",
                    "-m",
                    "fixture",
                ]
            )
        (root / "hello.txt").write_text("fixture", encoding="utf-8")

    def policy(revoked=False, metadata=False, added=False):
        aliases = ("alpha", "beta", "gamma") if added else ("alpha", "beta")
        return "".join(
            f"[[workdirs]]\nalias = '{alias}'\npath = '{root.as_posix()}'\n"
            f"read_only = {str(migrate or (revoked and alias == 'alpha')).lower()}\n"
            f"repo_ops_enabled = {str(not (revoked and alias == 'alpha')).lower()}\n"
            f"description = '{'updated' if metadata else 'initial'}'\n"
            for alias, root in zip(aliases, roots[: len(aliases)], strict=True)
        )

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    source.write_text(policy(), encoding="utf-8")
    manifests = []
    connectors = []
    assert not combined or migrate
    try:
        for component in ("core", "bridge"):
            extra = (
                ["--bridge-sha256", hashlib.sha256(bridge_wheel.read_bytes()).hexdigest()]
                if component == "bridge"
                else []
            )
            command(
                str(scripts / "install-v25-runtime.py"),
                "--instance",
                target,
                "--component",
                component,
                *pins,
                *extra,
            )
        print("OWNED_PRODUCT_INSTALL=PASS", flush=True)
        command(
            str(scripts / "configure-v25-private.py"),
            "--core",
            target,
            str(port),
            "fixture.invalid",
            str(source),
            "--bridge-id",
            target,
            *([] if migrate else ["--managed-owned"]),
        )
        for component in ("core", "bridge"):
            manifest = storage.load(component, target)
            manifests.append(manifest)
            command(
                "-m", "serverfs_mcp.windows_v25.cli", component, "--instance", target, "install"
            )
        core, bridge = manifests
        assert baseline() == saved
        if with_connectors:
            stage_dummy_connectors(core, command, run, pins, connectors, scheduler)
        if combined:
            stage_dummy_connectors(core, command, run, pins, connectors, scheduler)
            print("LEGACY_OWNED_DUAL_CONNECTOR_REGISTERED_DISABLED=PASS", flush=True)
        if migrate:
            exercise_legacy_owned_switch(
                temp,
                wheel,
                bridge_wheel,
                uv,
                run,
                command,
                manifests,
                baseline,
                saved,
                connectors=tuple(connectors),
            )
            return
        command("-m", "serverfs_mcp.windows_v25.cli", "bridge", "--instance", target, "start")
        command("-m", "serverfs_mcp.windows_v25.cli", "core", "--instance", target, "start")
        installed_policy = Path(core.settings["config"])
        token = next(
            line.split("=", 1)[1]
            for line in Path(core.settings["auth_file"]).read_text().splitlines()
            if line.startswith("SERVERFS_HTTP_API_KEY=")
        )
        binding_path = installed_policy.parent / "bridge-binding.json"
        binding = json.loads(binding_path.read_bytes())
        owner_installation = storage.home("bridge", target) / "owner-installation.json"
        installed = owner_installation.read_bytes()
        connector_baseline = None

        def connector_snapshot():
            from serverfs_mcp.windows_process import process_identity

            snapshot = {}
            for m in connectors:
                keys = (
                    ("cloudflared", "token_file")
                    if m.component == "cloudflare"
                    else ("tunnel_client", "control_plane_key_file", "core_auth_header_file")
                )
                paths = tuple(Path(m.settings[key]) for key in keys)
                binary_key = "cloudflared" if m.component == "cloudflare" else "tunnel_client"
                child_pid = int((Path(m.settings[binary_key]).parent / "child.pid").read_text())
                child_identity = process_identity(child_pid)
                assert child_identity is not None
                snapshot[m.component] = (
                    storage.load(m.component, target),
                    (storage.home(m.component, target) / "service.json").read_bytes(),
                    scheduler._task_xml(m),
                    tuple(hashlib.sha256(path.read_bytes()).digest() for path in paths),
                    readiness._current_identity(m),
                    child_identity,
                )
            return snapshot

        def assert_connectors_preserved():
            nonlocal connector_baseline
            if connector_baseline is None:
                return
            from serverfs_mcp.windows_process import process_identity

            observed = connector_snapshot()
            for m in connectors:
                previous = connector_baseline[m.component]
                current = observed[m.component]
                assert previous[:4] == current[:4]
                assert previous[4] is not None and current[4] is not None
                assert previous[4] != current[4]
                assert previous[5] is not None and current[5] is not None
                assert previous[5] != current[5]
                assert process_identity(previous[5].pid) != previous[5]
                status = scheduler.status(m)
                assert status.get("enabled") is True
                assert status.get("running") is True
                assert status.get("readiness") == "owner_alive"
            connector_baseline = observed

        if with_connectors:
            for m in connectors:
                scheduler.start(m)
                status = scheduler.status(m)
                assert status.get("enabled") is True
                assert status.get("running") is True
                assert status.get("readiness") == "owner_alive"
            connector_baseline = connector_snapshot()
            assert all(
                row[4] is not None and row[5] is not None for row in connector_baseline.values()
            )
            print("OWNED_DUAL_CONNECTORS_ACTIVE=PASS", flush=True)

        async def probe(revoked=False, added=False):
            import httpx2
            from mcp import Client
            from mcp.client.streamable_http import streamable_http_client

            async with httpx2.AsyncClient(
                headers={"Authorization": f"Bearer {token}"}, timeout=12, trust_env=False
            ) as http:
                transport = streamable_http_client(
                    f"http://127.0.0.1:{port}/mcp", http_client=http, terminate_on_close=False
                )
                async with Client(transport, mode="2026-07-28", raise_exceptions=True) as client:
                    for alias in ("alpha", "beta", "gamma") if added else ("alpha", "beta"):
                        result = await client.call_tool(
                            "inspect_repo",
                            {
                                "workdir": alias,
                                "view": "status",
                            },
                        )
                        assert bool(result.is_error) == (revoked and alias == "alpha")
                    filename = (
                        "denied.txt" if revoked else "restored.txt" if added else "created.txt"
                    )
                    result = await client.call_tool(
                        "create_text_file",
                        {
                            "workdir": "alpha",
                            "path": filename,
                            "content": "fixture",
                        },
                    )
                    assert bool(result.is_error) == revoked
                    assert (roots[0] / filename).exists() != revoked
                    if added:
                        result = await client.call_tool(
                            "create_text_file",
                            {
                                "workdir": "gamma",
                                "path": "added.txt",
                                "content": "fixture",
                            },
                        )
                        assert not result.is_error and (roots[2] / "added.txt").is_file()

        def operator(verb):
            result = subprocess.run(
                [
                    str(ctl),
                    "-I",
                    "-B",
                    "-m",
                    "serverfs_mcp.instance_operator",
                    verb,
                    "--instance",
                    target,
                    "--json",
                ],
                capture_output=True,
                text=True,
                timeout=180,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            observed = json.loads(result.stdout)
            if result.returncode:
                for line in result.stderr.splitlines():
                    if line.startswith(
                        (
                            "SERVERFS_ACTIVATION_EXCEPTION ",
                            "SERVERFS_CONNECTOR_CHANGED ",
                        )
                    ):
                        print(line, flush=True)
                print(
                    "OWNED_OPERATOR_REFUSED",
                    verb,
                    result.returncode,
                    observed.get("reason_code"),
                    observed.get("configuration_state"),
                    flush=True,
                )
                # Diagnose only this disposable owner's read-only preflight.
                # Emit exception types and source line numbers, never private values.
                import traceback

                from serverfs_mcp.agent_lifecycle import render_request_from_config
                from serverfs_mcp.windows_v25.runtime import (
                    _managed_core_candidate,
                    capture_managed_owned_update,
                )

                def report(exc):
                    print(
                        "OWNED_PREFLIGHT_ERROR",
                        type(exc).__name__,
                        [
                            (Path(f.filename).name, f.name, f.lineno)
                            for f in traceback.extract_tb(exc.__traceback__)
                        ],
                        flush=True,
                    )

                try:
                    candidate = _managed_core_candidate(core, owned_binding=True)
                    capture_managed_owned_update(core)
                except Exception as exc:
                    report(exc)
                    try:
                        request = render_request_from_config(candidate.workdirs, candidate.settings)
                        worker = base / "envs/agent-bridge/Scripts/python.exe"
                        diagnostic = """
import json, sys, traceback
from pathlib import Path
from serverfs_agent_bridge.windows_managed_attachment import prepare_installed_owner_update
try:
    prepare_installed_owner_update(Path(sys.argv[1]), sys.argv[2], json.load(sys.stdin))
except Exception as exc:
    print(type(exc).__name__, [(Path(f.filename).name, f.name, f.lineno)
                              for f in traceback.extract_tb(exc.__traceback__)])
    raise SystemExit(1)
print("WORKER_PREFLIGHT=PASS")
"""
                        check = subprocess.run(
                            [
                                str(worker),
                                "-I",
                                "-B",
                                "-c",
                                diagnostic,
                                str(storage.home("bridge", target)),
                                target,
                            ],
                            input=json.dumps(request),
                            capture_output=True,
                            text=True,
                            timeout=60,
                            check=False,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                        )
                        print(
                            "OWNED_WORKER_DIAGNOSTIC",
                            check.returncode,
                            check.stdout.strip(),
                            flush=True,
                        )
                    except Exception as diagnostic_error:
                        report(diagnostic_error)
                raise SystemExit(result.returncode)
            return observed

        asyncio.run(probe())
        first = readiness._current_identity(core), readiness._current_identity(bridge)
        assert all(first)
        print("OWNED_INITIAL_SIGNED_REPO=PASS", flush=True)
        installed_policy.write_text(policy(metadata=True), encoding="utf-8")
        assert operator("restart")["configuration_state"] == "applied"
        assert_connectors_preserved()
        second = readiness._current_identity(core), readiness._current_identity(bridge)
        assert second[0] != first[0] and second[1] == first[1]
        print("OWNED_CORE_ONLY_RESTART=PASS", flush=True)
        installed_policy.write_text(policy(revoked=True, metadata=True), encoding="utf-8")
        assert operator("validate")["configuration_state"] == "pending"
        assert operator("restart")["configuration_state"] == "applied"
        assert_connectors_preserved()
        third = readiness._current_identity(core), readiness._current_identity(bridge)
        assert all(third) and third[0] != second[0] and third[1] != second[1]
        asyncio.run(probe(revoked=True))
        new_binding = json.loads(binding_path.read_bytes())
        assert new_binding["generation"] != binding["generation"]
        assert new_binding["key_id"] == binding["key_id"]
        assert new_binding["secret_hex"] == binding["secret_hex"]
        assert owner_installation.read_bytes() == installed
        print("OWNED_JOINT_RESTART_REVOKES_REPO_AND_WRITE=PASS", flush=True)
        installed_policy.write_text(policy(metadata=True, added=True), encoding="utf-8")
        assert operator("validate")["configuration_state"] == "pending"
        assert operator("restart")["configuration_state"] == "applied"
        assert_connectors_preserved()
        asyncio.run(probe(added=True))
        restored = json.loads(binding_path.read_bytes())
        assert restored["generation"] != new_binding["generation"]
        assert restored["key_id"] == binding["key_id"]
        assert restored["secret_hex"] == binding["secret_hex"]
        assert {row["alias"] for row in restored["workdirs"]} == {"alpha", "beta", "gamma"}
        assert owner_installation.read_bytes() == installed
        print("OWNED_JOINT_RESTART_ADDS_AND_RESTORES_WRITERS=PASS", flush=True)
        if with_connectors:
            # Each of the three restarts above already advanced and verified
            # the Connector owner and provider process identities.
            print("OWNED_DUAL_CONNECTORS_PRESERVED_ACROSS_RESTARTS=PASS", flush=True)
    finally:
        for manifest in (*reversed(connectors), *manifests):
            if scheduler.status(manifest)["registered"]:
                installed_manifest = storage.load(manifest.component, target)
                if migrate and manifest.component == "core" and installed_manifest != manifest:
                    # A failed publication may already have selected the exact
                    # managed manifest. Its native task identity must be unchanged.
                    assert installed_manifest.to_dict() == {
                        **manifest.to_dict(),
                        "settings": {**manifest.settings, "policy_mode": "managed-owned"},
                    }
                    manifest = installed_manifest
                assert installed_manifest == manifest
                scheduler.stop(manifest)
                if manifest.component == "bridge":
                    require_job_absent(WindowsBridgeResources(manifest.sid, target).job_name)
                scheduler.uninstall(manifest)
            assert not scheduler.status(manifest)["registered"]
            assert readiness._current_identity(manifest) is None
        assert baseline() == saved
        if base.exists():
            _no_reparse_components(base)
            shutil.rmtree(base)
        print("OWNED_FIXTURE_CLEANUP_AND_PEERS_UNCHANGED=PASS", flush=True)
    print("REAL_WINDOWS_MANAGED_OWNED_ACCEPTANCE=PASS", flush=True)


def exercise_legacy_owned_switch(
    temp, wheel, bridge_wheel, uv, run, command, manifests, baseline, saved, *, connectors=()
):
    """Real disabled Scheduler registrations, stopped Job, pinned runtime switch.

    Use frozen v0.27.0 source (not a published Windows wheel) in the fixture's
    separate native runtimes, then restore the exact candidate wheels in-place.
    No provider execution or Git commit. The product coordinator and activation
    entry points run without mocked Scheduler, filesystem or Job APIs.
    """
    from serverfs_mcp.managed_activation import read_record
    from serverfs_mcp.managed_http_probe import verify_owned_core
    from serverfs_mcp.native_config import load_native_config
    from serverfs_mcp.windows_cloudflare_security import _no_reparse_components
    from serverfs_mcp.windows_private_artifacts import protect_new_file
    from serverfs_mcp.windows_v25 import readiness, storage
    from serverfs_mcp.windows_v25.bridge_peer_job import require_job_absent
    from serverfs_mcp.windows_v25.bridge_resources import WindowsBridgeResources
    from serverfs_mcp.windows_v25.tasks import Scheduler

    core, bridge = manifests
    target, sid = core.instance_id, core.sid
    assert target == bridge.instance_id and target.startswith("b15b-")
    scheduler = Scheduler()
    base = storage.root(target)
    bridge_home = storage.home("bridge", target)
    core_home = storage.home("core", target)
    job = WindowsBridgeResources(sid, target).job_name
    require_job_absent(job)
    assert all(scheduler.status(m)["enabled"] is False for m in manifests)
    task_xml = {m.component: scheduler._task_xml(m) for m in manifests}
    old_binding = json.loads((core_home / "bridge-binding.json").read_bytes())
    old_policy = (core_home / "serverfs.toml").read_bytes()
    auth_path = Path(core.settings["auth_file"])
    old_auth = auth_path.read_bytes()
    from serverfs_mcp.windows_process import process_identity

    def connector_snapshot():
        result = {}
        for m in connectors:
            names = (
                ("cloudflared", "token_file")
                if m.component == "cloudflare"
                else ("tunnel_client", "control_plane_key_file", "core_auth_header_file")
            )
            result[m.component] = (
                storage.load(m.component, target),
                (storage.home(m.component, target) / "service.json").read_bytes(),
                scheduler._task_xml(m),
                tuple(hashlib.sha256(Path(m.settings[k]).read_bytes()).digest() for k in names),
                readiness._current_identity(m),
            )
        return result

    old_connectors = connector_snapshot()
    assert all(not scheduler.status(m)["enabled"] for m in connectors)
    assert all(row[-1] is None for row in old_connectors.values())

    def child_identity(m, prior=None):
        marker = storage.home(m.component, target) / "child.pid"
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if marker.is_file():
                child = process_identity(int(marker.read_text()))
                if child is not None and child != prior:
                    return child
            time.sleep(0.2)
        raise AssertionError("fixture Connector child not ready")

    # The separate controller already has the candidate Core dependency
    # closure. Stage the exact candidate Bridge migration code, not its SDKs.
    controller = temp / "controller"
    staged = controller / "migration-bridge"
    staged.mkdir()
    with zipfile.ZipFile(bridge_wheel) as archive:
        names = [n for n in archive.namelist() if not n.endswith("/")]
        assert all(not Path(n).is_absolute() and ".." not in Path(n).parts for n in names)
        archive.extractall(staged)
        assert all((staged / n).read_bytes() == archive.read(n) for n in names)
    capture = """
import json, runpy, sys
from dataclasses import asdict
from pathlib import Path
from serverfs_mcp.agent_lifecycle import render_request_from_config
from serverfs_mcp.native_config import load_native_config
from serverfs_mcp.windows_v25 import storage
from serverfs_mcp.windows_v25.migration import require_migration_worker
require_migration_worker()
from serverfs_agent_bridge.config import BridgeConfig
from serverfs_agent_bridge.managed_shared_reconciliation import capture_shared_scope
target, configure = sys.argv[1:]
core = storage.load("core", target)
workdirs, settings = load_native_config(Path(core.settings["config"]))
request = render_request_from_config(workdirs, settings)
aliases, methods = runpy.run_path(configure)["core_scope"](request, request)
config = BridgeConfig.load(storage.home("bridge", target) / "bridge.json")
scope = capture_shared_scope(tuple(config.policies._by_alias.values()))
assert set(aliases) == {row.alias for row in scope}
assert {w.alias: w.root for w in workdirs} == {
    p.alias: p.host_path for p in config.policies._by_alias.values()
}
print(json.dumps({"scope": [asdict(row) for row in scope], "methods": methods}))
"""
    authority = command(
        "-c", capture, target, str(REPO / "deployment/windows/configure-v25-private.py")
    )
    assert json.loads(authority)["scope"]
    # Snapshot original native registration and policy before any old runtime
    # starts. The independent historic scope is retained by the fixture caller.
    archive_path = temp / "legacy.zip"
    run(
        [
            "git",
            "-C",
            str(REPO.parent),
            "archive",
            "--format=zip",
            "--output",
            str(archive_path),
            "666cc04e015ae2cca908cfbf1a6008fbda046d17",
            "windows/src/serverfs_mcp",
            "windows/agent_bridge/src/serverfs_agent_bridge",
        ]
    )
    extracted = temp / "legacy-source"
    with zipfile.ZipFile(archive_path) as archive:
        names = archive.namelist()
        assert all(not Path(n).is_absolute() and ".." not in Path(n).parts for n in names)
        archive.extractall(extracted)
    roles = (
        ("core", "serverfs_mcp", extracted / "windows/src/serverfs_mcp", wheel),
        ("bridge", "serverfs_mcp", extracted / "windows/src/serverfs_mcp", wheel),
        (
            "agent-bridge",
            "serverfs_agent_bridge",
            extracted / "windows/agent_bridge/src/serverfs_agent_bridge",
            bridge_wheel,
        ),
        *(
            (m.component, "serverfs_mcp", extracted / "windows/src/serverfs_mcp", wheel)
            for m in connectors
        ),
    )

    def protect(package):
        for item in (package, *sorted(package.rglob("*"), key=lambda p: len(p.parts))):
            _no_reparse_components(item)
            protect_new_file(item, sid)
            storage.check_private(item, directory=item.is_dir(), sid=sid)

    def package_bytes(package):
        return {
            p.relative_to(package).as_posix(): p.read_bytes()
            for p in package.rglob("*")
            if p.is_file() and p.suffix != ".pyc"
        }

    for role, name, source, _ in roles:
        package = base / "envs" / role / "Lib/site-packages" / name
        assert package.is_dir() and not package.is_symlink()
        _no_reparse_components(package)
        shutil.rmtree(package)
        shutil.copytree(source, package)
        protect(package)
        assert package_bytes(package) == package_bytes(source)
    print("FROZEN_V0270_RUNTIME_SOURCE_BYTES=PASS", flush=True)
    command("-m", "serverfs_mcp.windows_v25.cli", "bridge", "--instance", target, "start")
    command("-m", "serverfs_mcp.windows_v25.cli", "core", "--instance", target, "start")
    old_identities = tuple(readiness._current_identity(m) for m in manifests)
    assert all(old_identities)
    workdirs, _ = load_native_config(Path(core.settings["config"]))
    token = next(
        line.split("=", 1)[1]
        for line in old_auth.decode().splitlines()
        if line.startswith("SERVERFS_HTTP_API_KEY=")
    )
    assert verify_owned_core(core.settings["port"], token, workdirs)
    for m in connectors:
        scheduler.start(m)
        child = child_identity(m)
        supervisor = readiness._current_identity(m)
        assert supervisor is not None
        scheduler.stop(m)
        assert process_identity(child.pid) != child
        assert process_identity(supervisor.pid) != supervisor
    assert connector_snapshot() == old_connectors
    if connectors:
        print("LEGACY_OWNED_DUAL_CONNECTOR_OLD_STOPPED=PASS", flush=True)
    scheduler.stop(core)
    assert readiness._current_identity(core) is None
    assert scheduler._task_xml(core) == task_xml["core"]
    print("LEGACY_NATIVE_CORE_STOPPED_OWNER_LIVE=PASS", flush=True)
    migrate = """
import json, secrets, sys
from serverfs_mcp.windows_v25 import storage
from serverfs_mcp.windows_v25.migration import (
    coordinate_legacy_bridge_publication, require_migration_worker,
)
from serverfs_mcp.windows_v25.tasks import Scheduler
require_migration_worker()
from serverfs_agent_bridge.managed_reconciliation import ScopeEntry
target = sys.argv[1]
authority = json.loads(sys.argv[2])
result = coordinate_legacy_bridge_publication(
    storage.load("bridge", target), mode="owned", scheduler=Scheduler(),
    methods_by_core={target: frozenset(authority["methods"])},
    verified_old_scope=tuple(ScopeEntry(**row) for row in authority["scope"]),
    generation=secrets.token_hex(16), publish_selectors=True,
)
assert result["phase"] == "blocked"
print(json.dumps(result))
"""
    result = json.loads(command("-c", migrate, target, authority.decode()))
    generation = result["generation"]
    retired = {"runtime.list", "repo.action", "repo.commit", "repo.push"}
    assert set(result["retired_methods"]) == retired
    old_grants = json.loads(
        (bridge_home / "legacy-v027-migration/backup/bridge/state/core-grants.json").read_bytes()
    )
    grants = json.loads((bridge_home / "state/core-grants.json").read_bytes())
    ceiling = json.loads((bridge_home / "owner-installation.json").read_bytes())
    ledger = json.loads((bridge_home / "owner-scope.json").read_bytes())
    assert len(old_grants["grants"]) == len(grants["grants"]) == 1
    assert set(old_grants["grants"][0]["methods"]) == retired | {"bridge.ping", "repo.inspect"}
    assert (
        set(grants["grants"][0]["methods"])
        == set(ceiling["methods"])
        == (set(ledger["prepared_methods"]))
        == {"bridge.ping", "repo.inspect"}
    )
    print("LEGACY_OWNED_SURPLUS_AUTHORITY_RETIRED=PASS", flush=True)
    selected = storage.load("core", target)
    assert selected.task_argv() == core.task_argv() and selected.pythonw == core.pythonw
    manifests[0] = selected
    core = selected
    require_job_absent(job)
    assert all(readiness._current_identity(m) is None for m in manifests)
    assert all(scheduler._task_xml(m) == task_xml[m.component] for m in manifests)
    core_gate = read_record(core_home, sid=sid)
    assert core_gate.phase == "blocked" and core_gate.transaction == generation
    assert read_record(bridge_home / "state", sid=sid).phase == "blocked"
    assert (core_home / "serverfs.toml").read_bytes() == old_policy
    assert auth_path.read_bytes() == old_auth
    assert connector_snapshot() == old_connectors
    print("LEGACY_NATIVE_SCHEDULER_MIGRATION_BLOCKED=PASS", flush=True)
    for role, name, _, artifact in roles:
        env = base / "envs" / role
        package = env / "Lib/site-packages" / name
        _no_reparse_components(package)
        shutil.rmtree(package)
        python = env / "Scripts/python.exe"
        run(
            [
                uv,
                "pip",
                "install",
                "--offline",
                "--no-deps",
                "--reinstall",
                "--link-mode",
                "copy",
                "--python",
                str(python),
                str(artifact),
            ]
        )
        protect(package)
        with zipfile.ZipFile(artifact) as archive:
            expected = {
                n.removeprefix(name + "/"): archive.read(n)
                for n in archive.namelist()
                if n.startswith(name + "/") and not n.endswith("/")
            }
        assert expected and package_bytes(package) == expected
        run([uv, "pip", "check", "--python", str(python)])
    assert connector_snapshot() == old_connectors
    print("LEGACY_PINNED_WINDOWS_RUNTIMES_REPLACED=PASS", flush=True)
    command("-m", "serverfs_mcp.windows_v25.cli", "bridge", "--instance", target, "start")
    command("-m", "serverfs_mcp.windows_v25.cli", "core", "--instance", target, "start")
    new_identities = tuple(readiness._current_identity(m) for m in manifests)
    assert all(new_identities) and all(
        a != b for a, b in zip(old_identities, new_identities, strict=True)
    )
    owner_gate = read_record(bridge_home / "state", sid=sid)
    assert owner_gate.phase == "applied" and owner_gate.transaction == generation
    applied_core = read_record(core_home, sid=sid)
    assert applied_core.phase == "applied" and applied_core.revision == core_gate.revision
    binding = json.loads((core_home / "bridge-binding.json").read_bytes())
    assert binding == {**old_binding, "schema_version": 2, "generation": generation}
    assert verify_owned_core(core.settings["port"], token, workdirs)
    assert baseline() == saved
    print("LEGACY_MIGRATED_NATIVE_WINDOWS_PAIR_APPLIED=PASS", flush=True)
    assert connector_snapshot() == old_connectors
    if connectors:
        for m in connectors:
            scheduler.start(m)
        children = {m.component: child_identity(m) for m in connectors}
        active = connector_snapshot()
        assert all(row[-1] is not None for row in active.values())
        policy_path = core_home / "serverfs.toml"
        owner_installation = (bridge_home / "owner-installation.json").read_bytes()

        def restart_and_check(*, coordinated):
            nonlocal active, children
            before = tuple(readiness._current_identity(m) for m in manifests)
            report = json.loads(
                command(
                    "-m",
                    "serverfs_mcp.instance_operator",
                    "restart",
                    "--instance",
                    target,
                    "--json",
                )
            )
            assert report["configuration_state"] == "applied"
            after = tuple(readiness._current_identity(m) for m in manifests)
            assert all(after) and after[0] != before[0]
            assert (after[1] != before[1]) == coordinated
            current = connector_snapshot()
            for m in connectors:
                key = m.component
                assert current[key][:-1] == active[key][:-1]
                assert current[key][-1] is not None and current[key][-1] != active[key][-1]
                assert process_identity(children[key].pid) != children[key]
                children[key] = child_identity(m, children[key])
                assert scheduler.status(m)["enabled"] and scheduler.status(m)["running"]
            active = current
            assert (bridge_home / "owner-installation.json").read_bytes() == owner_installation
            assert auth_path.read_bytes() == old_auth
            assert verify_owned_core(
                core.settings["port"], token, load_native_config(policy_path)[0]
            )
            assert baseline() == saved

        policy_path.write_bytes(policy_path.read_bytes() + b"\n# migrated Core-only edit\n")
        restart_and_check(coordinated=False)
        assert read_record(bridge_home / "state", sid=sid) == owner_gate
        assert json.loads((core_home / "bridge-binding.json").read_bytes()) == binding
        print("LEGACY_OWNED_DUAL_CONNECTOR_CORE_ONLY_RESTART=PASS", flush=True)
        raw = policy_path.read_bytes()
        assert raw.count(b"repo_ops_enabled = true") == 2
        policy_path.write_bytes(
            raw.replace(b"repo_ops_enabled = true", b"repo_ops_enabled = false", 1)
        )
        restart_and_check(coordinated=True)
        new_binding = json.loads((core_home / "bridge-binding.json").read_bytes())
        assert new_binding["generation"] != binding["generation"]
        assert new_binding["key_id"] == binding["key_id"]
        assert new_binding["secret_hex"] == binding["secret_hex"]
        print("LEGACY_OWNED_DUAL_CONNECTOR_PAIR_RESTART=PASS", flush=True)


def exercise_legacy_shared_switch(
    temp,
    wheel,
    bridge_wheel,
    uv,
    run,
    command,
    manifests,
    owner_policy,
    baseline,
    saved,
    *,
    connectors=(),
):
    """Two compatible old Shared grants, actual Scheduler and initial admission."""
    from serverfs_mcp.managed_activation import read_record
    from serverfs_mcp.managed_http_probe import verify_owned_core
    from serverfs_mcp.native_config import load_native_config
    from serverfs_mcp.windows_cloudflare_security import _no_reparse_components
    from serverfs_mcp.windows_private_artifacts import protect_new_file
    from serverfs_mcp.windows_v25 import readiness, storage
    from serverfs_mcp.windows_v25.bridge_peer_job import require_job_absent
    from serverfs_mcp.windows_v25.bridge_resources import WindowsBridgeResources
    from serverfs_mcp.windows_v25.tasks import Scheduler

    core_a, core_b, bridge = manifests
    cores = (core_a, core_b)
    owner, sid = bridge.instance_id, bridge.sid
    assert core_a.instance_id.startswith("b15b-")
    assert core_b.instance_id == "p-" + core_a.instance_id
    assert owner == "o-" + core_a.instance_id
    scheduler = Scheduler()
    home = storage.home("bridge", owner)
    job = WindowsBridgeResources(sid, owner).job_name
    require_job_absent(job)
    assert all(not scheduler.status(m)["enabled"] for m in manifests)
    xml = {m.task_name(): scheduler._task_xml(m) for m in manifests}

    def connector_snapshot():
        result = {}
        for m in connectors:
            folder = storage.home(m.component, m.instance_id)
            names = (
                ("cloudflared", "token_file")
                if m.component == "cloudflare"
                else ("tunnel_client", "control_plane_key_file", "core_auth_header_file")
            )
            result[m.component] = (
                storage.load(m.component, m.instance_id),
                (folder / "service.json").read_bytes(),
                scheduler._task_xml(m),
                tuple(hashlib.sha256(Path(m.settings[k]).read_bytes()).digest() for k in names),
                readiness._current_identity(m),
            )
        return result

    old_connector_snapshot = connector_snapshot()
    assert all(not scheduler.status(m)["enabled"] for m in connectors)
    assert all(row[-1] is None for row in old_connector_snapshot.values())
    snapshots = {}
    for core in cores:
        root = storage.home("core", core.instance_id)
        snapshots[core.instance_id] = {
            name: (root / name).read_bytes()
            for name in ("serverfs.toml", "http.env", "bridge-binding.json")
        }

    # Independent authority from the original administrator input, retained
    # before old processes start; never infer method ceilings from grants.
    staged = temp / "controller/migration-bridge"
    staged.mkdir()
    with zipfile.ZipFile(bridge_wheel) as archive:
        names = [n for n in archive.namelist() if not n.endswith("/")]
        assert names and len(names) == len(set(names))
        assert all(not Path(n).is_absolute() and ".." not in Path(n).parts for n in names)
        archive.extractall(staged)
        assert all((staged / n).read_bytes() == archive.read(n) for n in names)
    capture = """
import json, runpy, sys
from dataclasses import asdict
from pathlib import Path
from serverfs_mcp.agent_lifecycle import render_request_from_config
from serverfs_mcp.native_config import load_native_config
from serverfs_mcp.windows_v25 import storage
from serverfs_mcp.windows_v25.migration import require_migration_worker
require_migration_worker()
from serverfs_agent_bridge.config import BridgeConfig
from serverfs_agent_bridge.managed_shared_reconciliation import capture_shared_scope
owner, policy, configure, *ids = sys.argv[1:]
request = render_request_from_config(*load_native_config(Path(policy)))
scope_for = runpy.run_path(configure)["core_scope"]
methods = {}
aliases = set()
for core_id in ids:
    core = storage.load("core", core_id)
    selected, ceiling = scope_for(
        render_request_from_config(*load_native_config(Path(core.settings["config"]))), request
    )
    assert not aliases.intersection(selected)
    aliases.update(selected)
    methods[core_id] = ceiling
config = BridgeConfig.load(storage.home("bridge", owner) / "bridge.json")
scope = capture_shared_scope(tuple(config.policies._by_alias.values()))
assert aliases == {row.alias for row in scope}
assert {w["alias"]: Path(w["host_path"]) for w in request["workdirs"]} == {
    p.alias: p.host_path for p in config.policies._by_alias.values()
}
print(json.dumps({"scope": [asdict(row) for row in scope], "methods": methods}))
"""
    authority = command(
        "-c",
        capture,
        owner,
        str(owner_policy),
        str(REPO / "deployment/windows/configure-v25-private.py"),
        *(core.instance_id for core in cores),
    )
    old_grants = (home / "state/core-grants.json").read_bytes()
    assert {g["core_id"]: sorted(g["methods"]) for g in json.loads(old_grants)["grants"]} == (
        json.loads(authority)["methods"]
    )

    archive_path = temp / "legacy-shared.zip"
    run(
        [
            "git",
            "-C",
            str(REPO.parent),
            "archive",
            "--format=zip",
            "--output",
            str(archive_path),
            "666cc04e015ae2cca908cfbf1a6008fbda046d17",
            "windows/src/serverfs_mcp",
            "windows/agent_bridge/src/serverfs_agent_bridge",
        ]
    )
    extracted = temp / "legacy-shared-source"
    with zipfile.ZipFile(archive_path) as archive:
        names = archive.namelist()
        assert all(not Path(n).is_absolute() and ".." not in Path(n).parts for n in names)
        archive.extractall(extracted)
    runtimes = [
        (
            storage.root(m.instance_id) / "envs" / m.component,
            "serverfs_mcp",
            extracted / "windows/src/serverfs_mcp",
            wheel,
        )
        for m in (*manifests, *connectors)
    ]
    runtimes.append(
        (
            storage.root(owner) / "envs/agent-bridge",
            "serverfs_agent_bridge",
            extracted / "windows/agent_bridge/src/serverfs_agent_bridge",
            bridge_wheel,
        )
    )

    def protect(package):
        for item in (package, *sorted(package.rglob("*"), key=lambda p: len(p.parts))):
            _no_reparse_components(item)
            protect_new_file(item, sid)
            storage.check_private(item, directory=item.is_dir(), sid=sid)

    def package_bytes(package):
        return {
            p.relative_to(package).as_posix(): p.read_bytes()
            for p in package.rglob("*")
            if p.is_file() and p.suffix != ".pyc"
        }

    for env, name, source, _ in runtimes:
        package = env / "Lib/site-packages" / name
        assert package.is_dir() and not package.is_symlink()
        _no_reparse_components(package)
        shutil.rmtree(package)
        shutil.copytree(source, package)
        protect(package)
        assert package_bytes(package) == package_bytes(source)
    print("LEGACY_SHARED_FROZEN_RUNTIME_SOURCE_BYTES=PASS", flush=True)
    for m in (bridge, *cores):
        command(
            "-m", "serverfs_mcp.windows_v25.cli", m.component, "--instance", m.instance_id, "start"
        )
    old_identities = tuple(readiness._current_identity(m) for m in manifests)
    assert all(old_identities)

    def probe(core):
        old = snapshots[core.instance_id]
        token = next(
            line.split("=", 1)[1]
            for line in old["http.env"].decode().splitlines()
            if line.startswith("SERVERFS_HTTP_API_KEY=")
        )
        workdirs, _ = load_native_config(Path(core.settings["config"]))
        assert verify_owned_core(core.settings["port"], token, workdirs)

    for core in cores:
        probe(core)
        scheduler.stop(core)
        assert readiness._current_identity(core) is None
    assert connector_snapshot() == old_connector_snapshot
    print("LEGACY_SHARED_TWO_CORES_STOPPED_OWNER_LIVE=PASS", flush=True)
    migrate = """
import faulthandler, json, secrets, sys
from pathlib import Path
# A successful native coordinator previously needed ~190s. Emit one
# diagnostic only near the unchanged hard timeout; never exit on a dump.
faulthandler.dump_traceback_later(240, repeat=False, exit=False)
from serverfs_mcp.windows_v25 import storage
from serverfs_mcp.windows_v25.migration import (
    coordinate_legacy_bridge_publication, require_migration_worker,
)
from serverfs_mcp.windows_v25.tasks import Scheduler
require_migration_worker()
from serverfs_agent_bridge.managed_reconciliation import ScopeEntry
owner, authority, policy = sys.argv[1:]
authority = json.loads(authority)
result = coordinate_legacy_bridge_publication(
    storage.load("bridge", owner), mode="shared", scheduler=Scheduler(),
    methods_by_core={k: frozenset(v) for k, v in authority["methods"].items()},
    verified_old_scope=tuple(ScopeEntry(**row) for row in authority["scope"]),
    generation=secrets.token_hex(16), publish_selectors=True, owner_policy=Path(policy),
)
assert result["phase"] == "blocked" and "retired_methods" not in result
print(json.dumps(result))
"""
    started = time.monotonic()
    result = json.loads(command("-c", migrate, owner, authority.decode(), str(owner_policy)))
    print(f"LEGACY_SHARED_COORDINATOR_SECONDS={time.monotonic() - started:.2f}", flush=True)
    generation = result["generation"]
    selected = tuple(storage.load("core", c.instance_id) for c in cores)
    for old, new in zip(cores, selected, strict=True):
        assert new.task_argv() == old.task_argv() and new.pythonw == old.pythonw
    manifests[:2] = selected
    require_job_absent(job)
    assert all(readiness._current_identity(m) is None for m in manifests)
    assert all(scheduler._task_xml(m) == xml[m.task_name()] for m in manifests)
    owner_gate = read_record(home / "state", sid=sid)
    assert owner_gate.phase == "blocked" and owner_gate.transaction == generation
    legacy_backup = home / "legacy-v027-migration/backup/bridge/state/core-grants.json"
    assert legacy_backup.read_bytes() == old_grants
    assert (home / "serverfs.toml").read_bytes() == owner_policy.read_bytes()
    assert (home / "legacy-v027-migration/prepared/bridge/serverfs.toml").read_bytes() == (
        owner_policy.read_bytes()
    )
    new_grants = json.loads((home / "state/core-grants.json").read_bytes())["grants"]
    replaced_methods = {g["core_id"]: sorted(g["methods"]) for g in new_grants}
    assert replaced_methods == json.loads(authority)["methods"]
    gates = []
    for core in selected:
        root = storage.home("core", core.instance_id)
        gate = read_record(root, sid=sid)
        assert gate.phase == "blocked" and gate.transaction == generation
        gates.append(gate)
        old = snapshots[core.instance_id]
        for name in ("serverfs.toml", "http.env"):
            assert (root / name).read_bytes() == old[name]
        assert json.loads((root / "bridge-binding.json").read_bytes()) == {
            **json.loads(old["bridge-binding.json"]),
            "schema_version": 2,
            "generation": generation,
        }
    assert connector_snapshot() == old_connector_snapshot
    print("LEGACY_SHARED_EXACT_AUTHORITY_BLOCKED=PASS", flush=True)
    for env, name, _, artifact in runtimes:
        package = env / "Lib/site-packages" / name
        _no_reparse_components(package)
        shutil.rmtree(package)
        python = env / "Scripts/python.exe"
        run(
            [
                uv,
                "pip",
                "install",
                "--offline",
                "--no-deps",
                "--reinstall",
                "--link-mode",
                "copy",
                "--python",
                str(python),
                str(artifact),
            ]
        )
        protect(package)
        with zipfile.ZipFile(artifact) as archive:
            expected = {
                n.removeprefix(name + "/"): archive.read(n)
                for n in archive.namelist()
                if n.startswith(name + "/") and not n.endswith("/")
            }
        assert expected and package_bytes(package) == expected
        run([uv, "pip", "check", "--python", str(python)])
    assert connector_snapshot() == old_connector_snapshot
    print("LEGACY_SHARED_PINNED_RUNTIMES_REPLACED=PASS", flush=True)
    for m in (bridge, *selected):
        command(
            "-m", "serverfs_mcp.windows_v25.cli", m.component, "--instance", m.instance_id, "start"
        )
    new_identities = tuple(readiness._current_identity(m) for m in manifests)
    assert all(new_identities) and all(
        a != b for a, b in zip(old_identities, new_identities, strict=True)
    )
    for core, gate in zip(selected, gates, strict=True):
        applied = read_record(storage.home("core", core.instance_id), sid=sid)
        assert applied.phase == "applied" and applied.revision == gate.revision
        probe(core)
    assert read_record(home / "state", sid=sid).phase == "applied"
    assert baseline() == saved
    # The original XML was captured while the tasks were disabled. After
    # successful start, compare every XML field except Settings/Enabled,
    # and separately require all three tasks to be enabled and running.
    from xml.etree import ElementTree

    from serverfs_mcp.windows_v25.tasks import _enabled

    def registration_definition(raw, enabled):
        # Use the same validated XSD semantics as Scheduler.status:
        # Enabled may be omitted when true (the schema default).
        assert _enabled(raw) is enabled
        tree = ElementTree.fromstring(raw)
        settings = tree.find("{*}Settings")
        assert settings is not None
        flag = settings.find("{*}Enabled")
        if flag is not None:
            settings.remove(flag)
        return ElementTree.canonicalize(
            ElementTree.tostring(tree, encoding="unicode"), strip_text=True
        )

    active_xml = {m.task_name(): scheduler._task_xml(m) for m in manifests}
    for m in manifests:
        status = scheduler.status(m)
        assert status["enabled"] is True and status["running"] is True
        assert registration_definition(active_xml[m.task_name()], True) == (
            registration_definition(xml[m.task_name()], False)
        )
    print("LEGACY_SHARED_NATIVE_TWO_CORES_APPLIED=PASS", flush=True)
    assert connector_snapshot() == old_connector_snapshot
    active_connectors = {}
    children = {}
    if connectors:
        from serverfs_mcp.windows_process import process_identity

        # First Core/Owner admission must not implicitly start an external
        # route. Start each isolated provider only by its native command.
        for m in connectors:
            scheduler.start(m)
            marker = storage.home(m.component, m.instance_id) / "child.pid"
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                if marker.is_file():
                    identity = process_identity(int(marker.read_text()))
                    if identity is not None:
                        children[m.component] = identity
                        break
                time.sleep(0.2)
            else:
                raise AssertionError("isolated Connector child not ready")
        active_connectors = connector_snapshot()
        assert all(row[-1] is not None for row in active_connectors.values())
        for m in connectors:
            a, b = old_connector_snapshot[m.component], active_connectors[m.component]
            assert a[:2] == b[:2] and a[3] == b[3]
            assert registration_definition(a[2], False) == registration_definition(b[2], True)
        print("LEGACY_SHARED_DUAL_CONNECTOR_INDEPENDENT_ADMISSION=PASS", flush=True)

    def check_connectors(phase, *, restarted=False):
        if not connectors:
            return
        current = connector_snapshot()
        fields = ("manifest", "manifest_bytes", "task_xml", "credential_hashes", "identity")
        for m in connectors:
            name = m.component
            differences = [
                field
                for field, a, b in zip(fields, active_connectors[name], current[name], strict=True)
                if a != b
            ]
            child = children[name]
            child_same = process_identity(child.pid) == child
            if restarted:
                assert differences == ["identity"] and not child_same, (
                    f"Connector restoration {phase}: {name}, changed={differences}, "
                    f"child_same={child_same}"
                )
                assert current[name][-1] is not None
                assert scheduler.status(m)["running"] and scheduler.status(m)["enabled"]
                marker = storage.home(m.component, m.instance_id) / "child.pid"
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline:
                    new_child = process_identity(int(marker.read_text()))
                    if new_child is not None and new_child != child:
                        break
                    time.sleep(0.2)
                else:
                    raise AssertionError("restored Connector child not ready")
            else:
                assert not differences and child_same, (
                    f"Connector isolation {phase}: {name}, changed={differences}, "
                    f"child_same={child_same}"
                )

    # A migrated installation must support the ordinary independent Owner
    # lifecycle without re-provisioning, not merely its first admission.
    bindings = {
        c.instance_id: storage.home("core", c.instance_id) / "bridge-binding.json" for c in selected
    }
    retained = {
        p: p.read_bytes()
        for p in (
            home / "owner-installation.json",
            home / "attachments.json",
            home / "serverfs.toml",
            legacy_backup,
        )
    }
    previous = {i: json.loads(p.read_bytes()) for i, p in bindings.items()}
    assert retained[home / "serverfs.toml"] == owner_policy.read_bytes()
    before_owner = json.loads((home / "state/core-grants.json").read_bytes())

    def owner_report(operation):
        report = json.loads(
            command(
                "-m",
                "serverfs_mcp.cli",
                "owner",
                operation,
                "--bridge-id",
                owner,
                "--json",
            )
        )
        assert report["operation"] == operation and report["target_kind"] == "bridge"
        return report

    for operation in ("status", "validate"):
        report = owner_report(operation)
        assert report["configuration_state"] == "applied" and not report["owner_restarted"]
    assert tuple(readiness._current_identity(m) for m in manifests) == new_identities
    check_connectors("applied-observation")

    # The first Core requests a file-only metadata change; the independent
    # Owner policy, attachment list and exact grant scope stay unchanged.
    policy = Path(selected[0].settings["config"])
    original = policy.read_bytes()
    policy.write_bytes(original + b"\ndescription = 'migrated peer metadata'\n")
    for operation in ("status", "validate"):
        report = owner_report(operation)
        assert report["configuration_state"] == "pending" and not report["owner_restarted"]
    assert tuple(readiness._current_identity(m) for m in manifests) == new_identities
    assert all(p.read_bytes() == raw for p, raw in retained.items())
    assert json.loads((home / "state/core-grants.json").read_bytes()) == before_owner
    assert {i: json.loads(p.read_bytes()) for i, p in bindings.items()} == previous

    check_connectors("before-owner-restart")
    report = owner_report("restart")
    assert report["configuration_state"] == "applied" and report["owner_restarted"]
    check_connectors("immediately-after-owner-restart", restarted=True)
    assert report["cores"] == sorted(bindings)
    current = tuple(readiness._current_identity(m) for m in manifests)
    assert all(current) and all(a != b for a, b in zip(new_identities, current, strict=True))
    after_owner = json.loads((home / "state/core-grants.json").read_bytes())
    assert after_owner["generation"] != before_owner["generation"]
    assert {k: v for k, v in after_owner.items() if k != "generation"} == {
        k: v for k, v in before_owner.items() if k != "generation"
    }
    for i, p in bindings.items():
        new = json.loads(p.read_bytes())
        assert new == {**previous[i], "generation": after_owner["generation"]}
    assert all(p.read_bytes() == raw for p, raw in retained.items())
    assert all(scheduler._task_xml(m) == active_xml[m.task_name()] for m in manifests)
    assert all(scheduler.status(m)["enabled"] and scheduler.status(m)["running"] for m in manifests)
    for core in selected:
        probe(core)
    assert owner_report("status")["configuration_state"] == "applied"
    assert baseline() == saved
    if connectors:
        check_connectors("after-owner-restart", restarted=True)
        print("LEGACY_SHARED_DUAL_CONNECTOR_RESTART_ISOLATION=PASS", flush=True)
    print("LEGACY_SHARED_FORMAL_RESTART_RETAINED_AUTHORITY=PASS", flush=True)

    if connectors:
        # Exercise the Core-only path with one active and one intentionally
        # disabled ingress. Other Core, Owner and their grants must not change.
        active = next(m for m in connectors if m.component == "cloudflare")
        inactive = next(m for m in connectors if m.component == "openai")
        scheduler.stop(inactive)
        assert not scheduler.status(inactive)["enabled"]
        assert readiness._current_identity(inactive) is None
        target_core = next(m for m in selected if m.instance_id == active.instance_id)
        target_policy = Path(target_core.settings["config"])
        active_marker = storage.home(active.component, active.instance_id) / "child.pid"
        old_child = process_identity(int(active_marker.read_text()))
        assert old_child is not None
        before_ingress = connector_snapshot()
        before_services = {m.task_name(): readiness._current_identity(m) for m in manifests}
        fixed = {
            p: p.read_bytes()
            for p in (
                *retained,
                *bindings.values(),
                home / "state/core-grants.json",
                home / "state/activation.json",
            )
        }
        target_policy.write_bytes(target_policy.read_bytes() + b"\n# core-only fixture edit\n")
        report = json.loads(
            command(
                "-m",
                "serverfs_mcp.instance_operator",
                "restart",
                "--instance",
                target_core.instance_id,
                "--json",
            )
        )
        assert report["configuration_state"] == "applied"
        after_ingress = connector_snapshot()
        assert after_ingress["openai"] == before_ingress["openai"]
        assert after_ingress["cloudflare"][:-1] == before_ingress["cloudflare"][:-1]
        assert after_ingress["cloudflare"][-1] is not None
        assert after_ingress["cloudflare"][-1] != before_ingress["cloudflare"][-1]
        assert process_identity(old_child.pid) != old_child
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            new_child = process_identity(int(active_marker.read_text()))
            if new_child is not None and new_child != old_child:
                break
            time.sleep(0.2)
        else:
            raise AssertionError("Core-only restored Connector child not ready")
        for m in manifests:
            observed = readiness._current_identity(m)
            assert observed is not None
            assert (observed != before_services[m.task_name()]) == (m == target_core)
        assert all(p.read_bytes() == raw for p, raw in fixed.items())
        assert baseline() == saved
        for m in selected:
            probe(m)
        print("LEGACY_SHARED_CORE_ONLY_MIXED_CONNECTOR_RESTART=PASS", flush=True)


def exercise_shared(
    temp,
    out,
    wheel,
    uv,
    run,
    target,
    baseline,
    saved,
    *,
    migrate=False,
    activation_only=False,
    combined=False,
):
    """Two independent installed HTTP Cores, one fresh managed Shared owner."""
    from serverfs_mcp.managed_http_probe import verify_owned_core
    from serverfs_mcp.native_config import load_native_config
    from serverfs_mcp.windows_cloudflare_security import _no_reparse_components
    from serverfs_mcp.windows_v25 import readiness, storage
    from serverfs_mcp.windows_v25.bridge_peer_job import require_job_absent
    from serverfs_mcp.windows_v25.bridge_resources import WindowsBridgeResources
    from serverfs_mcp.windows_v25.tasks import Scheduler

    assert not (migrate and activation_only)
    assert not combined or migrate
    agent_enabled = migrate or activation_only
    scheduler = Scheduler()
    peer_id, owner_id = "p-" + target, "o-" + target
    ids = (target, peer_id, owner_id)
    assert all(not storage.root(i).exists() and not storage.root(i).is_symlink() for i in ids)
    native = out / NATIVE.name
    shutil.copyfile(NATIVE, native)
    run([uv, "build", "--wheel", "--offline", "--out-dir", str(out), str(REPO / "agent_bridge")])
    (bridge_wheel,) = out.glob("serverfs_agent_bridge-*-py3-none-win_amd64.whl")
    with zipfile.ZipFile(bridge_wheel) as archive:
        for filename in (
            "managed_shared_owner_state.py",
            "core_grants_private.py",
            "windows_managed_shared_update.py",
        ):
            name = "serverfs_agent_bridge/" + filename
            assert archive.read(name) == (REPO / "agent_bridge/src" / name).read_bytes()
    controller = temp / "controller"
    run([uv, "venv", "--offline", "--python", "3.12.10", str(controller)])
    ctl = controller / "Scripts/python.exe"
    requirements = temp / "requirements.txt"
    run(
        [
            uv,
            "export",
            "--frozen",
            "--offline",
            "--no-dev",
            "--no-emit-project",
            "--no-hashes",
            "--format",
            "requirements-txt",
            "--output-file",
            str(requirements),
        ]
    )
    run(
        [
            uv,
            "pip",
            "install",
            "--offline",
            "--python",
            str(ctl),
            "--no-deps",
            "--only-binary",
            ":all:",
            "-r",
            str(requirements),
            str(wheel),
            str(native),
        ]
    )
    run([uv, "pip", "check", "--python", str(ctl)])

    def command(*args, timeout=300):
        return run([str(ctl), "-I", "-B", *args], timeout=timeout)

    pins = [
        "--wheel-dir",
        str(out),
        "--core-sha256",
        hashlib.sha256(wheel.read_bytes()).hexdigest(),
        "--native-sha256",
        SHA256,
    ]
    scripts = REPO / "deployment/windows"
    policies = []
    sources = []
    ports = []
    for alias in ("alpha", "beta"):
        root = temp / alias
        root.mkdir()
        (root / "hello.txt").write_text("fixture", encoding="utf-8")
        policy = f"[[workdirs]]\nalias = '{alias}'\npath = '{root.as_posix()}'\n" + (
            "read_only = false\nagent_mode = 'workspace-write'\nagent_runtimes = ['claude']\n"
            if agent_enabled
            else "read_only = true\nrepo_ops_enabled = true\n"
        )
        source = temp / (alias + ".toml")
        agent = "[agent]\nenabled = true\n[agent.claude]\nenabled = true\n" if agent_enabled else ""
        source.write_text(agent + policy, encoding="utf-8")
        policies.append(policy)
        sources.append(source)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            ports.append(sock.getsockname()[1])
    assert len(set(ports)) == 2
    owner_policy = temp / "owner.toml"
    owner_policy.write_text(agent + "".join(policies), encoding="utf-8")
    if agent_enabled:
        # Validate the exact isolated input before any native installation.
        command(
            "-c",
            """
import sys
from pathlib import Path
from serverfs_mcp.native_config import load_native_config
from serverfs_mcp.agent_lifecycle import render_request_from_config
for path in sys.argv[1:]:
    request = render_request_from_config(*load_native_config(Path(path)))
    assert request["workdirs"] and all(
        w["agent_mode"] == "workspace-write" and not w["read_only"]
        and w["agent_runtimes"] == ["claude"] for w in request["workdirs"]
    )
""",
            *(str(path) for path in (*sources, owner_policy)),
        )
        print("LEGACY_SHARED_NATIVE_POLICY_PREFLIGHT=PASS", flush=True)
    installed = []
    created = []
    connector_profiles = []
    try:
        for component, identifier in (("core", target), ("core", peer_id), ("bridge", owner_id)):
            assert not storage.root(identifier).exists()
            created.append(identifier)
            extra = (
                ["--bridge-sha256", hashlib.sha256(bridge_wheel.read_bytes()).hexdigest()]
                if component == "bridge"
                else []
            )
            command(
                str(scripts / "install-v25-runtime.py"),
                "--instance",
                identifier,
                "--component",
                component,
                *pins,
                *extra,
            )
        args = []
        for identifier, port, source in zip(ids[:2], ports, sources, strict=True):
            args.extend(["--core", identifier, str(port), "fixture.invalid", str(source)])
        args.extend(["--bridge-id", owner_id, "--bridge-policy", str(owner_policy)])
        if migrate:
            command(str(scripts / "configure-v25-private.py"), *args)
        else:
            result = json.loads(
                command(
                    str(scripts / "configure-v25-private.py"),
                    *args,
                    "--managed-shared",
                )
            )
            assert result["bridge_mode"] == "shared" and result["activation"] == "blocked"
            assert result["policy_mode"] == "managed-shared" and result["registered"] is False
            assert result["cores"] == list(ids[:2]) and result["bridge_id"] == owner_id
            print("SHARED_PUBLIC_PROVISION=PASS", flush=True)
        core_a, core_b, bridge = (
            storage.load("core", target),
            storage.load("core", peer_id),
            storage.load("bridge", owner_id),
        )
        for manifest in (core_a, core_b, bridge):
            installed.append(manifest)
            command(
                "-m",
                "serverfs_mcp.windows_v25.cli",
                manifest.component,
                "--instance",
                manifest.instance_id,
                "install",
            )
        assert baseline() == saved
        if combined:
            stage_dummy_connectors(core_a, command, run, pins, connector_profiles, scheduler)
            print("LEGACY_SHARED_DUAL_CONNECTOR_REGISTERED_DISABLED=PASS", flush=True)
        if migrate:
            exercise_legacy_shared_switch(
                temp,
                wheel,
                bridge_wheel,
                uv,
                run,
                command,
                installed,
                owner_policy,
                baseline,
                saved,
                connectors=tuple(connector_profiles),
            )
            return
        result = json.loads(
            command(
                "-m",
                "serverfs_mcp.windows_v25.cli",
                "bridge",
                "--instance",
                owner_id,
                "start",
            )
        )
        assert result["activation_phase"] == "applied" and result["core_started"] is False
        assert all(not scheduler.status(core)["running"] for core in (core_a, core_b))
        print("SHARED_NATIVE_OWNER_ADMITTED=PASS", flush=True)
        for core in (core_a, core_b):
            command(
                "-m",
                "serverfs_mcp.windows_v25.cli",
                "core",
                "--instance",
                core.instance_id,
                "start",
            )
            if activation_only:
                from serverfs_mcp.managed_activation import read_record

                gate = read_record(storage.home("core", core.instance_id), sid=core.sid)
                assert gate.phase == "applied"
                assert readiness.effective_policy_revision(core) == gate.revision
                print("SHARED_AGENT_CORE_INITIAL_ADMISSION=PASS", flush=True)
        if activation_only:
            assert readiness._current_identity(bridge) is not None
            assert baseline() == saved
            print("SHARED_AGENT_TWO_CORES_INITIAL_ADMISSION=PASS", flush=True)
            return

        core_policies = [Path(c.settings["config"]) for c in (core_a, core_b)]
        tokens = [
            next(
                line.split("=", 1)[1]
                for line in Path(c.settings["auth_file"]).read_text().splitlines()
                if line.startswith("SERVERFS_HTTP_API_KEY=")
            )
            for c in (core_a, core_b)
        ]
        bindings = [p.parent / "bridge-binding.json" for p in core_policies]
        binding_bytes = [p.read_bytes() for p in bindings]
        a, b = map(json.loads, binding_bytes)
        assert a["bridge_id"] == b["bridge_id"] == owner_id
        assert a["instance_id"] != b["instance_id"] and a["key_id"] != b["key_id"]
        assert a["secret_hex"] != b["secret_hex"] and tokens[0] != tokens[1]
        assert a["generation"] == b["generation"]
        assert {row["alias"] for row in a["workdirs"]} == {"alpha"}
        assert {row["alias"] for row in b["workdirs"]} == {"beta"}
        owner_home = storage.home("bridge", owner_id)
        records = [
            owner_home / name
            for name in (
                "owner-installation.json",
                "owner-scope.json",
                "bridge.json",
                "state/core-grants.json",
                "state/activation.json",
            )
        ]
        snapshot = [p.read_bytes() for p in records]

        def probe():
            for core, policy, token in zip((core_a, core_b), core_policies, tokens, strict=True):
                workdirs, _ = load_native_config(policy)
                assert verify_owned_core(core.settings["port"], token, workdirs)

        def identities():
            result = tuple(readiness._current_identity(m) for m in (core_a, core_b, bridge))
            assert all(result)
            return result

        def operator(verb, expected=0):
            result = subprocess.run(
                [
                    str(ctl),
                    "-I",
                    "-B",
                    "-m",
                    "serverfs_mcp.instance_operator",
                    verb,
                    "--instance",
                    target,
                    "--json",
                ],
                capture_output=True,
                text=True,
                timeout=180,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            assert result.returncode == expected, (
                f"operator {verb} returned {result.returncode}; expected {expected}"
            )
            return json.loads(result.stdout)

        probe()
        first = identities()
        print("SHARED_TWO_HTTP_CORES=PASS", flush=True)
        core_policies[0].write_text(policies[0] + "description = 'updated'\n", encoding="utf-8")
        assert operator("restart")["configuration_state"] == "applied"
        second = identities()
        assert second[0] != first[0] and second[1:] == first[1:]
        assert [p.read_bytes() for p in bindings] == binding_bytes
        assert [p.read_bytes() for p in records] == snapshot
        probe()
        assert baseline() == saved
        print("SHARED_CORE_ONLY_PEER_AND_OWNER_UNCHANGED=PASS", flush=True)

        # Exercise the actual installed owner worker. Its preflight must
        # independently verify the complete attachment set and cannot publish.
        from serverfs_mcp.agent_lifecycle import render_request_from_config

        assert (owner_home / "serverfs.toml").read_bytes() == owner_policy.read_bytes()
        request = {
            "generation": secrets.token_hex(16),
            "owner_request": render_request_from_config(
                *load_native_config(owner_home / "serverfs.toml")
            ),
            "core_requests": {
                core.instance_id: render_request_from_config(*load_native_config(policy))
                for core, policy in zip((core_a, core_b), core_policies, strict=True)
            },
        }
        worker = storage.root(owner_id) / "envs/agent-bridge/Scripts/python.exe"

        def prepare(payload, expected):
            result = subprocess.run(
                [
                    str(worker),
                    "-I",
                    "-B",
                    "-m",
                    "serverfs_agent_bridge.windows_managed_shared_update",
                    str(owner_home),
                    owner_id,
                    "prepare",
                ],
                input=json.dumps(payload),
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            assert result.returncode == expected, (
                f"Shared worker prepare returned {result.returncode}: {result.stderr}"
            )
            return json.loads(result.stdout) if expected == 0 else None

        # Fresh managed grants must already match the read-only policy.
        prepare(request, 0)
        attachment_path = owner_home / "attachments.json"
        attachment_document = json.loads(attachment_path.read_text())
        for entry in attachment_document["attachments"]:
            assert set(entry["methods"]) == {"bridge.ping", "repo.inspect"}
            entry["methods"].append("repo.commit")
        attachment_path.write_text(json.dumps(attachment_document), encoding="utf-8")
        prepare(request, 2)
        for entry in attachment_document["attachments"]:
            entry["methods"].remove("repo.commit")
        attachment_path.write_text(json.dumps(attachment_document), encoding="utf-8")
        receipt = prepare(request, 0)
        assert receipt["previous_generation"] == a["generation"]
        assert receipt["generation"] == request["generation"]
        assert receipt["cores"] == {target: ["alpha"], peer_id: ["beta"]}
        assert set(receipt["binding_revisions"]) == {target, peer_id}
        assert prepare(request, 0) == receipt
        prepare({**request, "core_requests": {target: request["core_requests"][target]}}, 2)
        assert [p.read_bytes() for p in bindings] == binding_bytes
        assert [p.read_bytes() for p in records] == snapshot
        assert identities() == second and baseline() == saved
        print("SHARED_OWNER_WORKER_PREFLIGHT_AND_TOPOLOGY_REFUSAL=PASS", flush=True)

        def owner_report(operation):
            result = command(
                "-m", "serverfs_mcp.cli", "owner", operation, "--bridge-id", owner_id, "--json"
            )
            report = json.loads(result)
            assert report["operation"] == operation and report["target_kind"] == "bridge"
            assert all(c["state"] == "ready" for c in report["components"])
            assert bool(report["affected_components"]) == (operation != "status")
            return report

        for operation in ("status", "validate"):
            report = owner_report(operation)
            assert report["configuration_state"] == "applied"
            assert not report["owner_restarted"]
        assert identities() == second and baseline() == saved
        assert [p.read_bytes() for p in records] == snapshot
        assert [p.read_bytes() for p in bindings] == binding_bytes
        print("SHARED_OWNER_READ_ONLY_CLI_APPLIED=PASS", flush=True)

        # A metadata-only edit on the peer creates a real pending candidate
        # without changing Bridge grants or the currently running Core.
        core_policies[1].write_text(
            policies[1] + "description = 'pending owner restart'\n", encoding="utf-8"
        )
        for operation in ("status", "validate"):
            report = owner_report(operation)
            assert report["configuration_state"] == "pending"
            assert report["configured_revision"] is None
            assert report["effective_revision"] is not None
            assert not report["owner_restarted"]
        assert identities() == second and baseline() == saved
        assert [p.read_bytes() for p in records] == snapshot
        assert [p.read_bytes() for p in bindings] == binding_bytes
        print("SHARED_OWNER_READ_ONLY_CLI_PENDING=PASS", flush=True)

        # Native LockFileEx on an existing disposable owner's lease, using
        # the same Core-side reader as ordinary mutation admission.
        held_lease_check = """
import contextlib, io, json, sys
from pathlib import Path
from serverfs_mcp.cli import main
from serverfs_mcp.lease_identity import alias_lease_id
from serverfs_mcp.windows_lease import hold
owner, locks = sys.argv[1:]
with hold(Path(locks), alias_lease_id("alpha")):
    for operation in ("status", "validate", "restart"):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(["owner", operation, "--bridge-id", owner, "--json"])
        report = json.loads(out.getvalue())
        if operation == "status":
            assert code == 0 and report["configuration_state"] == "pending"
            assert all(c["state"] == "ready" for c in report["components"])
        else:
            assert code != 0 and report["outcome"] == "refused"
"""
        command("-c", held_lease_check, owner_id, str(owner_home / "locks"))
        assert identities() == second and baseline() == saved
        assert [p.read_bytes() for p in records] == snapshot
        assert [p.read_bytes() for p in bindings] == binding_bytes
        probe()
        print("SHARED_OWNER_HELD_LEASE_STATUS_AND_REFUSAL=PASS", flush=True)

        # Exercise the formal native lifecycle entry, not a fixture callback.
        result = command(
            "-m", "serverfs_mcp.cli", "owner", "restart", "--bridge-id", owner_id, "--json"
        )
        updated = json.loads(result)
        assert updated["configuration_state"] == "applied"
        assert updated["owner_restarted"] and updated["cores"] == sorted(ids[:2])
        third = identities()
        assert all(old != new for old, new in zip(second, third, strict=True))
        fresh = [json.loads(p.read_bytes()) for p in bindings]
        for old, new in zip((a, b), fresh, strict=True):
            assert old["generation"] != new["generation"]
            assert {k: v for k, v in old.items() if k != "generation"} == {
                k: v for k, v in new.items() if k != "generation"
            }
        assert fresh[0]["generation"] == fresh[1]["generation"]
        assert records[0].read_bytes() == snapshot[0]
        probe()
        assert baseline() == saved
        assert owner_report("status")["configuration_state"] == "applied"
        print("SHARED_OWNER_FORMAL_RESTART_AND_ISOLATION=PASS", flush=True)
    finally:
        # Only remove registrations created under these three random IDs,
        # with exact manifest identity and native Job absence proof.
        for manifest in (*reversed(connector_profiles), *installed):
            assert storage.load(manifest.component, manifest.instance_id) == manifest
            if scheduler.status(manifest)["registered"]:
                scheduler.stop(manifest)
                if manifest.component == "bridge":
                    require_job_absent(
                        WindowsBridgeResources(manifest.sid, manifest.instance_id).job_name
                    )
                scheduler.uninstall(manifest)
            assert not scheduler.status(manifest)["registered"]
            assert readiness._current_identity(manifest) is None
        assert baseline() == saved
        for identifier in created:
            base = storage.root(identifier)
            if base.exists():
                _no_reparse_components(base)
                shutil.rmtree(base)
            assert not base.exists()
        print("SHARED_FIXTURE_CLEANUP_AND_PEERS_UNCHANGED=PASS", flush=True)
    print("REAL_WINDOWS_MANAGED_SHARED_CORE_ACCEPTANCE=PASS", flush=True)


def main():
    global NATIVE, SHA256
    assert sys.platform == "win32"
    NATIVE = Path(os.environ["SERVERFS_V0280_NATIVE_WHEEL"]).absolute()
    SHA256 = os.environ["SERVERFS_V0280_NATIVE_SHA256"]
    assert NATIVE.name == "serverfs_windows_native-0.28.0-cp312-abi3-win_amd64.whl"
    assert NATIVE.is_file() and not NATIVE.is_symlink()
    assert hashlib.sha256(NATIVE.read_bytes()).hexdigest() == SHA256
    uv = shutil.which("uv")
    assert uv
    from serverfs_mcp.native_endpoint import current_user_sid
    from serverfs_mcp.windows_cloudflare_security import _no_reparse_components
    from serverfs_mcp.windows_core_listener import _windows_ipv4_tcp_listeners
    from serverfs_mcp.windows_private_artifacts import protect_new_file
    from serverfs_mcp.windows_v25 import readiness, storage
    from serverfs_mcp.windows_v25.cli import _assert_instance_isolation, _preflight
    from serverfs_mcp.windows_v25.managed_lifecycle import stop_managed_core
    from serverfs_mcp.windows_v25.spec import COMPONENTS, Manifest
    from serverfs_mcp.windows_v25.tasks import Scheduler, TaskError

    target = "b15b-" + secrets.token_hex(8)
    print("ISOLATED_FIXTURE_ID=" + target, flush=True)
    sid = current_user_sid()
    scheduler = Scheduler()
    base = storage.root(target)
    assert not base.exists() and not base.is_symlink()
    before = tuple(
        peer for component in COMPONENTS for peer in storage.component_inventory(component)
    )

    def baseline():
        return {
            peer.task_name(): (
                scheduler._task_xml(peer, missing_ok=True),
                scheduler.status(peer)["enabled"],
                scheduler.status(peer)["running"],
            )
            for peer in before
        }

    saved = baseline()
    with tempfile.TemporaryDirectory(prefix="serverfs-managed-wheel-") as directory:
        temp = Path(directory)
        out = temp / "wheels"
        out.mkdir()
        env = dict(os.environ)
        env["UV_OFFLINE"] = "true"
        env["UV_LINK_MODE"] = "copy"

        def run(command, timeout=180):
            started = time.monotonic()
            try:
                result = subprocess.run(
                    command,
                    cwd=REPO,
                    env=env,
                    capture_output=True,
                    timeout=timeout,
                    check=False,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except subprocess.TimeoutExpired as exc:
                # Retain stack-only diagnostic output, not the child argv
                # (which may carry private migration authority).
                message = (exc.stderr or b"").decode("utf-8", errors="replace")
                for path in (str(REPO), str(temp), str(Path.home())):
                    message = message.replace(path, "<local>")
                print(message[-8000:], file=sys.stderr)
                print(f"ISOLATED_COMMAND_TIMEOUT={timeout}", file=sys.stderr)
                raise SystemExit(124) from None
            if result.returncode:
                message = result.stderr.decode("utf-8", errors="replace")
                for path in (str(REPO), str(temp), str(Path.home())):
                    message = message.replace(path, "<local>")
                print(message[-4000:], file=sys.stderr)
                print(
                    f"ISOLATED_COMMAND_EXIT={result.returncode} "
                    f"SECONDS={time.monotonic() - started:.2f}",
                    file=sys.stderr,
                    flush=True,
                )
                raise SystemExit(result.returncode)
            return result.stdout

        run([uv, "build", "--wheel", "--offline", "--out-dir", str(out)])
        wheels = list(out.glob("serverfs_mcp-*-py3-none-win_amd64.whl"))
        assert len(wheels) == 1
        wheel = wheels[0]
        paths = (
            "instance_operator.py",
            "managed_operator.py",
            "managed_activation.py",
            "managed_policy_input.py",
            "managed_http_probe.py",
            "windows_v25/managed_lifecycle.py",
            "windows_v25/managed_status.py",
            "windows_v25/runtime.py",
            "windows_v25/cli.py",
            "windows_v25/migration.py",
            "windows_v25/tasks.py",
            "windows_v25/legacy_bridge_inventory.py",
        )
        with zipfile.ZipFile(wheel) as archive:
            assert archive.testzip() is None
            for path in paths:
                name = "serverfs_mcp/" + path
                assert archive.read(name) == (REPO / "src" / name).read_bytes()
        print("PRODUCT_WHEEL_CURRENT_SOURCE=PASS", flush=True)
        if sys.argv[1:] == ["--fresh-file-only-helper"]:
            exercise_file_only_helper(temp, out, wheel, uv, run, target, baseline, saved)
            return
        if sys.argv[1:] in (
            ["--owned"],
            ["--owned-connectors"],
            ["--migrate-owned"],
            ["--migrate-owned-connectors"],
        ):
            exercise_owned(
                temp,
                out,
                wheel,
                uv,
                run,
                target,
                baseline,
                saved,
                migrate=sys.argv[1:] in (["--migrate-owned"], ["--migrate-owned-connectors"]),
                combined=sys.argv[1:] == ["--migrate-owned-connectors"],
                with_connectors=sys.argv[1:] == ["--owned-connectors"],
            )
            return
        if sys.argv[1:] in (
            ["--shared"],
            ["--migrate-shared"],
            ["--shared-agent-activation"],
            ["--migrate-shared-connectors"],
        ):
            exercise_shared(
                temp,
                out,
                wheel,
                uv,
                run,
                target,
                baseline,
                saved,
                migrate=sys.argv[1:] in (["--migrate-shared"], ["--migrate-shared-connectors"]),
                activation_only=sys.argv[1:] == ["--shared-agent-activation"],
                combined=sys.argv[1:] == ["--migrate-shared-connectors"],
            )
            return
        released_connectors = sys.argv[1:] == ["--released-migrate-connectors"]
        released = released_connectors or sys.argv[1:] == ["--released-migrate"]
        migration = released or sys.argv[1:] == ["--migrate"]
        connectors = released_connectors or sys.argv[1:] == ["--connectors"]
        assert migration or connectors or not sys.argv[1:]
        data = temp / "data"
        data.mkdir()
        (data / "hello.txt").write_text("fixture", encoding="utf-8")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        assert all(row.port != port for row in _windows_ipv4_tcp_listeners())
        token = secrets.token_hex(32)
        home = storage.home("core", target)
        venv = base / "envs/core"
        policy = home / "serverfs.toml"
        auth = home / "auth.env"
        manifest = Manifest.parse(
            {
                "schema": 2,
                "component": "core",
                "instance_id": target,
                "sid": sid,
                "pythonw": str(storage.pinned_pythonw("core", target)),
                "settings": {
                    "config": str(policy),
                    "auth_file": str(auth),
                    "port": port,
                    "hostname": "fixture.invalid",
                    **({} if migration else {"policy_mode": "managed-file-only"}),
                },
            }
        )
        assert scheduler.status(manifest)["registered"] is False
        assert not base.exists()
        storage.prepare("core", target)
        connector_profiles = []
        try:
            assert venv.is_dir() and not any(venv.iterdir())
            run([uv, "venv", "--offline", "--python", "3.12.10", str(venv)])
            python = venv / "Scripts/python.exe"
            assert python.is_file() and (venv / "Scripts/pythonw.exe").is_file()
            lock = (REPO / "uv.lock").read_bytes()
            requirements = temp / "locked-requirements.txt"
            run(
                [
                    uv,
                    "export",
                    "--locked",
                    "--offline",
                    "--no-dev",
                    "--no-emit-project",
                    "--no-hashes",
                    "--format",
                    "requirements-txt",
                    "--output-file",
                    str(requirements),
                ]
            )
            assert (REPO / "uv.lock").read_bytes() == lock
            initial_core, initial_native = wheel, NATIVE
            if released:
                # Public immutable release assets only; no production configuration.
                import urllib.request

                released_dir = temp / "released-v0270"
                released_dir.mkdir()
                core_hash = "3f122dd66d0b2a042ce0afd85caa6900db8c37cbbb6e6a85e5ee9b260224860b"
                native_hash = "6ac98b9ffd9c9a09a92cd15cedf959293ad025d28c74cca50d00b935000eaa71"
                pins = {
                    "serverfs_mcp-0.27.0-py3-none-win_amd64.whl": core_hash,
                    "serverfs_windows_native-0.27.0-cp312-abi3-win_amd64.whl": native_hash,
                }
                for name, digest in pins.items():
                    url = "https://github.com/NTLx/ServerFS_MCP/releases/download/v0.27.0/" + name
                    target_file = released_dir / name
                    with urllib.request.urlopen(url, timeout=60) as response:
                        raw = response.read(64 * 1024 * 1024 + 1)
                    assert len(raw) <= 64 * 1024 * 1024
                    assert hashlib.sha256(raw).hexdigest() == digest
                    target_file.write_bytes(raw)
                    with zipfile.ZipFile(target_file) as archive:
                        assert archive.testzip() is None
                initial_core, initial_native = [released_dir / name for name in pins]
                print("PUBLISHED_V0270_WHEEL_SHA256_AND_ZIP=PASS", flush=True)

            cmd = [
                uv,
                "pip",
                "install",
                "--offline",
                "--python",
                str(python),
                "-r",
                str(requirements),
                str(initial_core),
                str(initial_native),
            ]
            run([*cmd, "--dry-run"])
            print("FRESH_VENV_OFFLINE_RESOLUTION=PASS", flush=True)
            run(cmd)
            assert (REPO / "uv.lock").read_bytes() == lock
            run([uv, "pip", "check", "--python", str(python)])

            def verify_installed(core, native, installed_venv=venv):
                expected = native.name.split("-")[1]
                assert expected in ("0.27.0", "0.28.0")
                assert native.name == f"serverfs_windows_native-{expected}-cp312-abi3-win_amd64.whl"
                assert core.name == f"serverfs_mcp-{expected}-py3-none-win_amd64.whl"
                site = installed_venv / "Lib/site-packages"
                for artifact in (core, native):
                    checked = 0
                    with zipfile.ZipFile(artifact) as archive:
                        for name in archive.namelist():
                            if name.endswith("/") or ".dist-info/" in name:
                                continue
                            assert not Path(name).is_absolute() and ".." not in Path(name).parts
                            assert (site / name).read_bytes() == archive.read(name)
                            checked += 1
                    assert checked
                run(
                    [
                        str(installed_venv / "Scripts/python.exe"),
                        "-I",
                        "-B",
                        "-c",
                        "import serverfs_windows_native, serverfs_mcp.windows_v25.runtime, "
                        "mcp, httpx2; from importlib.metadata import version; import sys; "
                        "assert version('serverfs-windows-native') == sys.argv[1]; "
                        "assert version('serverfs-mcp') == sys.argv[1]; "
                        "assert version('python-multipart') == '0.0.32'",
                        expected,
                    ]
                )

            if released:
                verify_installed(initial_core, initial_native)
                print("PUBLISHED_V0270_INSTALLED_BYTES=PASS", flush=True)
            else:
                run(
                    [
                        str(python),
                        "-I",
                        "-B",
                        "-c",
                        "import serverfs_windows_native, serverfs_mcp.instance_operator, "
                        "serverfs_mcp.windows_v25.runtime, mcp, httpx2; "
                        "from importlib.metadata import version; "
                        "assert version('serverfs-windows-native') == '0.28.0'; "
                        "assert version('serverfs-mcp') == '0.28.0'; "
                        "assert version('python-multipart') == '0.0.32'",
                    ]
                )
                installed = venv / "Lib/site-packages/serverfs_mcp"
                for path in paths:
                    source = REPO / "src/serverfs_mcp" / path
                    assert (installed / path).read_bytes() == source.read_bytes()
                print("ISOLATED_RUNTIME_MODULE_AND_SOURCE_PROOF=PASS", flush=True)

            def protect_tree(path):
                for item in sorted(path.rglob("*"), key=lambda p: (len(p.parts), str(p))):
                    _no_reparse_components(item)
                    info = item.lstat()
                    directory = stat.S_ISDIR(info.st_mode)
                    assert not item.is_symlink()
                    assert directory or (stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
                    protect_new_file(item, sid)
                    storage.check_private(item, directory=directory, sid=sid)

            protect_tree(venv)

            def configure(ro, desc):
                new = not policy.exists()
                policy.write_text(
                    f"[[workdirs]]\nalias = 'fixture'\npath = '{data.as_posix()}'\n"
                    f"read_only = {str(ro).lower()}\ndescription = '{desc}'\n",
                    encoding="utf-8",
                )
                if new:
                    protect_new_file(policy, sid)
                storage.check_private(policy, directory=False, sid=sid)

            configure(False, "initial")
            auth.write_text(
                f"SERVERFS_HTTP_API_KEY={token}\n"
                f"SERVERFS_HTTP_ALLOWED_HOSTS=fixture.invalid,127.0.0.1:{port}\n",
                encoding="utf-8",
            )
            protect_new_file(auth, sid)
            if released:
                # Execute old product staging/install code in the verified old runtime.
                result = run(
                    [
                        str(python),
                        "-I",
                        "-B",
                        "-c",
                        "import json, sys; from serverfs_mcp.windows_v25.spec import Manifest; "
                        "from serverfs_mcp.windows_v25 import storage; "
                        "from serverfs_mcp.windows_v25.cli import _preflight, "
                        "_assert_instance_isolation; "
                        "from serverfs_mcp.windows_v25.tasks import Scheduler; "
                        "m=Manifest.parse(json.loads(sys.argv[1])); storage.stage(m); "
                        "_preflight(m); _assert_instance_isolation(m); "
                        "print(json.dumps(Scheduler().install(m)))",
                        json.dumps(manifest.to_dict()),
                    ]
                )
                installed = json.loads(result)
            else:
                storage.stage(manifest)
                _preflight(manifest)
                _assert_instance_isolation(manifest)
                installed = scheduler.install(manifest)
            assert baseline() == saved
            assert installed["registered"] and not installed["enabled"] and not installed["running"]
            print("REAL_SCHEDULER_INSTALL_DISABLED=PASS", flush=True)

            def provision_connectors(core_artifact, native_artifact):
                # A local WindowsApplication substitutes for each external
                # connector executable. Real installed wheel, Scheduler and
                # native Job containment remain in use; no tunnel/network.
                for component, binary_name, args in (
                    ("cloudflare", "cloudflared.exe", {"token_file": "cloudflare.token"}),
                    (
                        "openai",
                        "tunnel-client.exe",
                        {
                            "control_plane_key_file": "control.key",
                            "core_auth_header_file": "bearer.key",
                        },
                    ),
                ):
                    storage.prepare(component, target)
                    connector_home = storage.home(component, target)
                    connector_venv = base / "envs" / component
                    run([uv, "venv", "--offline", "--python", "3.12.10", str(connector_venv)])
                    run(
                        [
                            uv,
                            "pip",
                            "install",
                            "--offline",
                            "--python",
                            str(connector_venv / "Scripts/python.exe"),
                            "-r",
                            str(requirements),
                            str(core_artifact),
                            str(native_artifact),
                        ]
                    )
                    protect_tree(connector_venv)
                    verify_installed(core_artifact, native_artifact, connector_venv)
                    binary = connector_home / binary_name
                    source = (
                        "using System; using System.Diagnostics; "
                        "using System.IO; using System.Threading;"
                        "public class Fixture { public static void Main() {"
                        "File.WriteAllText(Path.Combine(AppDomain.CurrentDomain.BaseDirectory,"
                        '"child.pid"), Process.GetCurrentProcess().Id.ToString());'
                        "Thread.Sleep(600000); } }"
                    )
                    script = (
                        "$ErrorActionPreference='Stop';"
                        "Add-Type -TypeDefinition '"
                        + source.replace("'", "''")
                        + "' -OutputAssembly '"
                        + str(binary).replace("'", "''")
                        + "' -OutputType WindowsApplication"
                    )
                    run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script])
                    protect_new_file(binary, sid)
                    credentials = {}
                    for field, name in args.items():
                        path = connector_home / name
                        path.write_text(
                            f"Bearer {token}"
                            if field == "core_auth_header_file"
                            else secrets.token_hex(32),
                            encoding="utf-8",
                        )
                        protect_new_file(path, sid)
                        credentials[field] = str(path)
                    options = {
                        "port": port,
                        "hostname": "fixture.invalid",
                        **credentials,
                        **(
                            {"cloudflared": str(binary)}
                            if component == "cloudflare"
                            else {
                                "tunnel_client": str(binary),
                                "tunnel_id": "tunnel_" + secrets.token_hex(16),
                            }
                        ),
                    }
                    profile = Manifest.parse(
                        {
                            "schema": 2,
                            "instance_id": target,
                            "component": component,
                            "sid": sid,
                            "pythonw": str(storage.pinned_pythonw(component, target)),
                            "settings": options,
                        }
                    )
                    command = [
                        str(python),
                        "-I",
                        "-B",
                        "-m",
                        "serverfs_mcp.windows_v25.cli",
                        component,
                        "--instance",
                        target,
                        "configure",
                    ]
                    for key, value in options.items():
                        command.extend(["--" + key.replace("_", "-"), str(value)])
                    run(command)
                    connector_profiles.append(profile)
                    assert storage.load(component, target) == profile
                    scheduler.install(profile)

            def connector_snapshot():
                result = {}
                for profile in connector_profiles:
                    settings = profile.settings
                    keys = (
                        ("cloudflared", "token_file")
                        if profile.component == "cloudflare"
                        else ("tunnel_client", "control_plane_key_file", "core_auth_header_file")
                    )
                    folder = storage.home(profile.component, target)
                    result[profile.component] = (
                        storage.load(profile.component, target),
                        (folder / "service.json").read_bytes(),
                        scheduler._task_xml(profile),
                        tuple(
                            hashlib.sha256(Path(settings[k]).read_bytes()).digest() for k in keys
                        ),
                    )
                return result

            if released_connectors:
                provision_connectors(initial_core, initial_native)
                old_connector_snapshot = connector_snapshot()

            if migration:
                from serverfs_mcp.managed_http_probe import verify_file_core

                old_manifest = (home / "service.json").read_bytes()
                old_policy, old_auth = policy.read_bytes(), auth.read_bytes()
                old_task = scheduler._task_xml(manifest)
                if released:

                    def old_scheduler(action):
                        return run(
                            [
                                str(python),
                                "-I",
                                "-B",
                                "-c",
                                "import sys; from serverfs_mcp.windows_v25 import storage; "
                                "from serverfs_mcp.windows_v25.tasks import Scheduler; "
                                "m=storage.load('core',sys.argv[1]); "
                                "assert sys.argv[2] in ('start','stop'); "
                                "getattr(Scheduler(),sys.argv[2])(m)",
                                target,
                                action,
                            ]
                        )

                    old_scheduler("start")
                    assert verify_file_core(port, token, (("fixture", "read-write"),))
                    print("PUBLISHED_V0270_NATIVE_SCHEDULER_CORE_READY=PASS", flush=True)
                    if released_connectors:
                        active, inactive = connector_profiles
                        scheduler.start(active)
                        assert scheduler.status(active)["running"]
                        assert not scheduler.status(inactive)["enabled"]
                        scheduler.stop(active)
                        assert not scheduler.status(active)["running"]
                        assert connector_snapshot() == old_connector_snapshot
                        print("PUBLISHED_V0270_NATIVE_CONNECTOR_START_STOP=PASS", flush=True)
                    old_scheduler("stop")
                    assert not scheduler.status(manifest)["running"]
                    assert not any(row.port == port for row in _windows_ipv4_tcp_listeners())
                    run(
                        [
                            uv,
                            "pip",
                            "install",
                            "--offline",
                            "--reinstall",
                            "--no-deps",
                            "--python",
                            str(python),
                            str(wheel),
                            str(NATIVE),
                        ]
                    )
                    protect_tree(venv)
                    run([uv, "pip", "check", "--python", str(python)])
                    verify_installed(wheel, NATIVE)
                    if released_connectors:
                        for profile in connector_profiles:
                            connector_venv = base / "envs" / profile.component
                            connector_python = connector_venv / "Scripts/python.exe"
                            run(
                                [
                                    uv,
                                    "pip",
                                    "install",
                                    "--offline",
                                    "--reinstall",
                                    "--no-deps",
                                    "--python",
                                    str(connector_python),
                                    str(wheel),
                                    str(NATIVE),
                                ]
                            )
                            protect_tree(connector_venv)
                            run([uv, "pip", "check", "--python", str(connector_python)])
                            verify_installed(wheel, NATIVE, connector_venv)
                        assert connector_snapshot() == old_connector_snapshot
                    assert (home / "service.json").read_bytes() == old_manifest
                    assert policy.read_bytes() == old_policy and auth.read_bytes() == old_auth
                    assert scheduler._task_xml(manifest) == old_task
                    print(
                        "DEVELOPMENT_WHEEL_REPLACED_WITH_TASK_AND_AUTH_UNCHANGED=PASS",
                        flush=True,
                    )
                command = [
                    str(python),
                    "-I",
                    "-B",
                    "-m",
                    "serverfs_mcp.windows_v25.cli",
                    "core",
                    "--instance",
                    target,
                    "migrate-v0270",
                ]
                # Also exercise the current runtime's refusal to migrate a live legacy Core.
                scheduler.start(manifest)
                assert verify_file_core(port, token, (("fixture", "read-write"),))
                refused = subprocess.run(command, capture_output=True, timeout=60)
                assert refused.returncode != 0
                assert (home / "service.json").read_bytes() == old_manifest
                assert not (home / "service.v0270.json").exists()
                scheduler.stop(manifest)
                if released_connectors:
                    active = connector_profiles[0]
                    scheduler._record(active)
                    scheduler._change(active, "/ENABLE")
                    try:
                        assert scheduler.status(active)["enabled"]
                        refused = subprocess.run(command, capture_output=True, timeout=60)
                        assert refused.returncode != 0
                        assert (home / "service.json").read_bytes() == old_manifest
                        assert not (home / "service.v0270.json").exists()
                    finally:
                        scheduler.stop(active)
                    assert connector_snapshot() == old_connector_snapshot
                    print("MIGRATION_ENABLED_CONNECTOR_REFUSED_UNCHANGED=PASS", flush=True)
                # Model interruption immediately after the durable backup.
                # A raw native start must not reopen the legacy policy.
                backup = home / "service.v0270.json"
                backup.write_bytes(old_manifest)
                protect_new_file(backup, sid)
                log = home / "runtime.log"
                previous_log = log.read_bytes()
                try:
                    scheduler.start(manifest)
                except TaskError as exc:
                    assert str(exc) == (
                        "component start refused at ready; rollback=disabled-and-ended"
                    )
                else:
                    raise AssertionError("interrupted migration permitted legacy startup")
                current_log = log.read_bytes()
                assert current_log.startswith(previous_log)
                assert (
                    b"windows-v25: core failed (RuntimeErrorV25)"
                    in (current_log[len(previous_log) :])
                )
                state = scheduler.status(manifest)
                assert state["enabled"] is False and state["running"] is False
                assert readiness._current_identity(manifest) is None
                assert not any(row.port == port for row in _windows_ipv4_tcp_listeners())
                assert (home / "service.json").read_bytes() == old_manifest
                print("REAL_SCHEDULER_INTERRUPTED_MIGRATION_LEGACY_START_REFUSED=PASS", flush=True)
                result = run(command)
                manifest = storage.load("core", target)
                assert json.loads(result)["migrated"] is True
                assert (home / "service.v0270.json").read_bytes() == old_manifest
                assert policy.read_bytes() == old_policy and auth.read_bytes() == old_auth
                assert scheduler._task_xml(manifest) == old_task
                assert not scheduler.status(manifest)["enabled"]
                print("REAL_SCHEDULER_LEGACY_FILE_ONLY_MIGRATION=PASS", flush=True)
                if released_connectors:
                    assert connector_snapshot() == old_connector_snapshot
                    assert all(not scheduler.status(p)["enabled"] for p in connector_profiles)
                    print(
                        "PUBLISHED_V0270_CONNECTOR_TASKS_AND_CREDENTIALS_RETAINED=PASS",
                        flush=True,
                    )

            def operator(verb, expected_code=0):
                result = subprocess.run(
                    [
                        str(python),
                        "-I",
                        "-B",
                        "-m",
                        "serverfs_mcp.instance_operator",
                        verb,
                        "--instance",
                        target,
                        "--json",
                    ],
                    capture_output=True,
                    timeout=120,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                assert result.returncode == expected_code, (
                    f"operator {verb} exit={result.returncode}: "
                    + result.stdout.decode("utf-8", errors="replace")[-1500:]
                )
                return json.loads(result.stdout)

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
                    async with Client(
                        transport, mode="2026-07-28", raise_exceptions=True
                    ) as client:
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
                assert result["configured_revision"] == result["effective_revision"]
                identity = readiness._current_identity(manifest)
                assert identity is not None and readiness.core_ready(manifest)
                assert readiness.effective_policy_revision(manifest) == result["effective_revision"]
                return identity, result["effective_revision"]

            first, first_rev = restart()
            asyncio.run(exercise(False, "initial", create=True))
            print("REAL_SCHEDULER_INITIAL_RW=PASS", flush=True)
            configure(False, "metadata")
            pending = operator("status")
            assert pending["configuration_state"] == "pending"
            assert pending["effective_revision"] == first_rev
            second, second_rev = restart()
            assert second != first and second_rev != first_rev
            asyncio.run(exercise(False, "metadata"))
            print("REAL_SCHEDULER_METADATA_RESTART=PASS", flush=True)
            policy.write_text("invalid TOML", encoding="utf-8")
            refused = operator("restart", 2)
            assert refused["configuration_state"] == "invalid"
            assert refused["effective_revision"] == second_rev
            assert readiness._current_identity(manifest) == second
            asyncio.run(exercise(False, "metadata"))
            print("REAL_SCHEDULER_INVALID_PRECHECK_PRESERVES_CORE=PASS", flush=True)
            configure(True, "revoked")
            third, third_rev = restart()
            assert third != second and third_rev != second_rev
            asyncio.run(exercise(True, "revoked"))
            assert (data / "created.txt").read_text() == "fixture"
            print("REAL_SCHEDULER_RO_REVOKES_WRITE=PASS", flush=True)

            # Crash the isolated local manager after provisional authorization,
            # then use the existing Scheduler start path without the new manager.
            stop_managed_core(manifest, scheduler)
            child_code = (
                "import os,sys; from pathlib import Path; "
                "from serverfs_mcp.managed_activation import ActivationRecord,hold_activation\n"
                "with hold_activation(Path(sys.argv[1]),sid=sys.argv[2]) as write:\n"
                "    write(ActivationRecord('blocked',sys.argv[3],'e'*32))\n"
                "    write(ActivationRecord('authorized',sys.argv[3],'e'*32))\n"
                "    os._exit(17)\n"
            )
            child = subprocess.run(
                [str(python), "-I", "-B", "-c", child_code, str(home), sid, third_rev],
                capture_output=True,
                timeout=15,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            assert child.returncode == 17
            interrupted = operator("status")
            assert interrupted["configuration_state"] == "failed"
            assert interrupted["effective_revision"] is None
            log = home / "runtime.log"
            storage.check_private(log, directory=False, sid=sid)
            previous_log = log.read_bytes()
            try:
                scheduler.start(manifest)
            except TaskError as exc:
                assert str(exc) == "component start refused at ready; rollback=disabled-and-ended"
            else:
                raise AssertionError("abandoned startup authorization was accepted")
            storage.check_private(log, directory=False, sid=sid)
            current_log = log.read_bytes()
            assert current_log.startswith(previous_log)
            assert b"windows-v25: core failed (ActivationError)" in current_log[len(previous_log) :]
            state = scheduler.status(manifest)
            assert state["enabled"] is False and state["running"] is False
            assert readiness._current_identity(manifest) is None
            assert not any(row.port == port for row in _windows_ipv4_tcp_listeners())
            print("REAL_SCHEDULER_CRASHED_MANAGER_RAW_START_REFUSED=PASS", flush=True)
            fourth, fourth_rev = restart()
            assert fourth != third and fourth_rev == third_rev
            asyncio.run(exercise(True, "revoked"))
            print("REAL_SCHEDULER_EXPLICIT_RECOVERY=PASS", flush=True)
            if connectors:
                from serverfs_mcp.windows_process import process_identity

                stop_managed_core(manifest, scheduler)
                if not released_connectors:
                    provision_connectors(wheel, NATIVE)
                old_core, _ = restart()
                active, inactive = connector_profiles
                scheduler.start(active)
                marker = storage.home("cloudflare", target) / "child.pid"

                def wait_child(previous=None):
                    deadline = time.monotonic() + 15
                    while time.monotonic() < deadline:
                        if marker.is_file():
                            identity = process_identity(int(marker.read_text()))
                            if identity is not None and identity != previous:
                                return identity
                        time.sleep(0.2)
                    raise AssertionError("isolated Connector child not ready")

                old_child = wait_child()
                old_owner = readiness._current_identity(active)
                assert old_owner is not None
                old_xml = scheduler._task_xml(active)
                inactive_xml = scheduler._task_xml(inactive)
                inactive_state = scheduler.status(inactive)
                configure(False, "connector restart")
                after, _ = restart()
                new_child = wait_child(old_child)
                assert old_core != after
                assert readiness._current_identity(active) != old_owner
                assert process_identity(old_child.pid) != old_child
                assert process_identity(new_child.pid) == new_child
                assert scheduler._task_xml(active) == old_xml
                assert scheduler._task_xml(inactive) == inactive_xml
                assert scheduler.status(inactive) == inactive_state
                asyncio.run(exercise(False, "connector restart"))
                good = policy.read_bytes()
                private = storage.home("cloudflare", target)
                policy.write_bytes(
                    good.replace(data.as_posix().encode(), private.as_posix().encode())
                )
                refused = operator("restart", 3)
                assert refused["configuration_state"] == "invalid"
                assert readiness._current_identity(manifest) == after
                assert process_identity(new_child.pid) == new_child
                policy.write_bytes(good)
                if released_connectors:
                    current_snapshot = connector_snapshot()
                    # The active task is intentionally Enabled/Running here.
                    # Compare durable profile, private manifest and credential
                    # identities; task XML is checked separately against the
                    # post-start active and inactive-peer definitions above.
                    for component, original in old_connector_snapshot.items():
                        current = current_snapshot[component]
                        assert current[0] == original[0]
                        assert current[1] == original[1]
                        assert current[3] == original[3]
                print(
                    "REAL_SCHEDULER_CONNECTOR_RESTART_AND_INACTIVE_PEER_UNCHANGED=PASS",
                    flush=True,
                )
        finally:
            for profile in reversed(connector_profiles):
                assert storage.load(profile.component, target) == profile
                if scheduler.status(profile)["registered"]:
                    scheduler.stop(profile)
                    scheduler.uninstall(profile)
                assert not scheduler.status(profile)["registered"]
                assert readiness._current_identity(profile) is None
            # Never delete an installation whose exact Scheduler ownership
            # and offline state cannot be verified. Preserve evidence.
            state = scheduler.status(manifest)
            if state["registered"]:
                assert storage.load("core", target) == manifest
                stop_managed_core(manifest, scheduler)
                scheduler.uninstall(manifest)
            assert scheduler.status(manifest)["registered"] is False
            assert readiness._current_identity(manifest) is None
            assert not any(row.port == port for row in _windows_ipv4_tcp_listeners())
            assert baseline() == saved
            if base.exists():
                _no_reparse_components(base)
                for item in base.rglob("*"):
                    _no_reparse_components(item)
                shutil.rmtree(base)
            assert not base.exists()
            print("REAL_SCHEDULER_FIXTURE_CLEANUP_AND_PEERS_UNCHANGED=PASS", flush=True)
    print("REAL_WINDOWS_MANAGED_SCHEDULER_ACCEPTANCE=PASS", flush=True)


if __name__ == "__main__":
    main()
