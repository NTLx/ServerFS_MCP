"""Opt-in same-instance v0.29.0 -> v0.30.0 native managed Core acceptance.

Only a random, previously absent File-only Core, private fixture venv and
signed App are created. No production upgrade, provider or Connector calls.
The original SMAppService App must remain byte-identical across the switch.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import platform
import secrets
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path

from serverfs_mcp import SERVER_VERSION, darwin_service
from serverfs_mcp import darwin_instance_runtime as runtime
from serverfs_mcp import darwin_managed_readiness as readiness
from serverfs_mcp.darwin_instances import APP_NAME, instance_service_home
from serverfs_mcp.darwin_managed_lifecycle import stop_managed_core
from serverfs_mcp.instance_identity import InstanceIdentity
from serverfs_mcp.managed_activation import read_record
from serverfs_mcp.managed_policy_input import _directory

BASELINE = "02009d7e4d3bde2be387c2774d323dee3df1e929"
OLD_SHA = "e11f7a05c92e4e4d7ba4bb60ed27f9f1a08f108b3fb24bc2ab0a5260eb7f9880"
ROOT = Path(__file__).resolve().parents[2]
REPO = ROOT.parent


def run(*argv, cwd=ROOT, timeout=180):
    result = subprocess.run(
        [str(item) for item in argv],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
    )
    if result.returncode != 0:
        raise RuntimeError(f"fixture operation failed: {Path(argv[0]).name}")
    return result.stdout.strip()


def peers(exclude):
    labels = {
        row.split()[-1]
        for row in run("launchctl", "list").splitlines()
        if row.split() and row.split()[-1].startswith("com.ntlx.serverfs.")
    }
    return {label: darwin_service._launchd_job_pid(label) for label in sorted(labels - {exclude})}


def app_identity(app):
    run("codesign", "--verify", "--deep", "--strict", app)
    return {
        str(path.relative_to(app)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in app.rglob("*")
        if path.is_file()
    }


def install(uv, python, source, wheel, version, temporary):
    requirements = temporary / f"requirements-{version}.txt"
    run(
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
        requirements,
        cwd=source,
    )
    run(
        uv,
        "pip",
        "sync",
        "--offline",
        "--link-mode",
        "copy",
        "--python",
        python,
        requirements,
    )
    run(
        uv,
        "pip",
        "install",
        "--offline",
        "--no-deps",
        "--reinstall",
        "--link-mode",
        "copy",
        "--python",
        python,
        wheel,
    )
    run(uv, "pip", "check", "--python", python)
    site = Path(
        run(
            python,
            "-I",
            "-B",
            "-c",
            "import importlib.metadata as m,sysconfig; "
            "import serverfs_mcp; from pathlib import Path; import sys; "
            "assert m.version('serverfs-mcp') == sys.argv[1]; "
            "site=Path(sysconfig.get_path('purelib')); "
            "assert Path(serverfs_mcp.__file__).is_relative_to(site); print(site)",
            version,
        )
    )
    assert site.is_relative_to(temporary) and site.is_dir()
    with zipfile.ZipFile(wheel) as archive:
        files = {
            n for n in archive.namelist() if n.startswith("serverfs_mcp/") and not n.endswith("/")
        }
        assert files
        installed = {
            str(path.relative_to(site))
            for path in (site / "serverfs_mcp").rglob("*")
            if path.is_file() and "__pycache__" not in path.parts
        }
        assert installed == files
        assert all((site / name).read_bytes() == archive.read(name) for name in files)
    return site


async def probe(port, token, *, candidate):
    import httpx2
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client

    async with httpx2.AsyncClient(
        headers={"Authorization": f"Bearer {token}"}, timeout=8, trust_env=False
    ) as http:
        transport = streamable_http_client(
            f"http://127.0.0.1:{port}/mcp", http_client=http, terminate_on_close=False
        )
        async with Client(transport, mode="2026-07-28", raise_exceptions=True) as client:
            result = await client.call_tool(
                "read_text_file", {"workdir": "fixture", "path": "marker.txt"}
            )
            assert not result.is_error and "managed-upgrade-marker" in str(result.content)
            denied = await client.call_tool(
                "create_text_file",
                {"workdir": "fixture", "path": "denied.txt", "content": "denied"},
            )
            assert denied.is_error
            listed = await client.list_tools()
            names = {tool.name for tool in listed.tools}
            assert len(names) == (12 if candidate else 11)
            assert ("preview_edit_text_file" in names) == candidate
            assert "read_image" not in names
            resource = await client.read_resource("serverfs://capabilities")
            document = json.loads(resource.contents[0].text)
            assert document["server"]["version"] == ("0.30.0" if candidate else "0.29.0")
            assert document["workdirs"][0]["access"] == "read-only"
            if candidate:
                preview = await client.call_tool(
                    "preview_edit_text_file",
                    {
                        "workdir": "fixture",
                        "path": "marker.txt",
                        "expected_revision": "stale",
                        "edits": [{"old_text": "marker", "new_text": "changed"}],
                    },
                )
                assert preview.is_error and "WORKDIR_READ_ONLY" in str(preview.content)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true", required=True)
    parser.add_argument("--released-wheel", type=Path, required=True)
    parser.add_argument("--candidate-sha", required=True)
    args = parser.parse_args()
    assert sys.platform == "darwin" and platform.machine() == "arm64" and os.getuid() != 0
    assert SERVER_VERSION == "0.30.0"
    assert run("git", "rev-parse", "HEAD", cwd=REPO) == args.candidate_sha
    assert not run("git", "status", "--porcelain", "--untracked-files=no", cwd=REPO)
    old = args.released_wheel.resolve(strict=True)
    assert old.name == "serverfs_mcp-0.29.0-py3-none-macosx_27_0_arm64.whl"
    assert hashlib.sha256(old.read_bytes()).hexdigest() == OLD_SHA
    uv = shutil.which("uv")
    assert uv
    identity = InstanceIdentity("v30upgrade-" + secrets.token_hex(8))
    label = identity.macos_label("core")
    root = instance_service_home(identity)
    assert not root.parent.exists() and not root.parent.is_symlink()
    assert not darwin_service._launchd_job_present(label)
    baseline_peers = peers(label)
    temporary = Path(tempfile.mkdtemp(prefix="serverfs-v030-managed-upgrade-")).resolve()
    temporary.chmod(0o700)
    staged = passed = False
    manifest = None
    try:
        sources = {}
        for name, sha in (("baseline", BASELINE), ("candidate", args.candidate_sha)):
            source = temporary / name
            source.mkdir()
            archive = temporary / f"{name}.tar"
            run("git", "archive", "--output", archive, sha + ":macos", cwd=REPO)
            with tarfile.open(archive) as bundle:
                assert all(m.isfile() or m.isdir() for m in bundle.getmembers())
                bundle.extractall(source, filter="data")
            sources[name] = source
        output = temporary / "candidate-wheels"
        run(uv, "build", "--offline", "--wheel", "--out-dir", output, cwd=sources["candidate"])
        wheels = list(output.glob("serverfs_mcp-0.30.0-*.whl"))
        assert len(wheels) == 1
        candidate = wheels[0]
        print("CANDIDATE_WHEEL_SHA256=" + hashlib.sha256(candidate.read_bytes()).hexdigest())
        venv = temporary / "venv"
        run(uv, "venv", "--offline", "--python", sys.executable, venv)
        python = venv / "bin/python"
        site = install(uv, python, sources["baseline"], old, "0.29.0", temporary)
        build = temporary / "signed-app"
        run("bash", site / "serverfs_mcp/_darwin_service_manager/build.sh", build)
        data = temporary / "data"
        data.mkdir(mode=0o700)
        marker = data / "marker.txt"
        marker.write_text("managed-upgrade-marker")
        private = temporary / "private"
        private.mkdir(mode=0o700)
        config = private / "serverfs.toml"
        config.write_text(f"[[workdirs]]\nalias='fixture'\npath='{data}'\nread_only=true\n")
        config.chmod(0o600)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        token = secrets.token_hex(32)
        auth = private / "core.env"
        auth.write_text(
            f"SERVERFS_HTTP_API_KEY={token}\n"
            f"SERVERFS_HTTP_ALLOWED_HOSTS=fixture.invalid,127.0.0.1:{port}\n"
        )
        auth.chmod(0o600)

        def native(*arguments):
            run(
                python,
                "-I",
                "-B",
                "-m",
                "serverfs_mcp.darwin_instance_cli",
                "--instance",
                identity.instance_id,
                *arguments,
            )

        native(
            "stage",
            "--managed-policy",
            "--config",
            config,
            "--env-file",
            auth,
            "--http-port",
            port,
            "--hostname",
            "fixture.invalid",
            "--template-app",
            build / APP_NAME,
        )
        staged = True
        _, manifest = runtime._load_owned(identity)
        assert manifest["core"]["policy_mode"] == "managed-file-only"
        assert set(manifest["services"]) == {"http-origin"}
        assert manifest["services"]["http-origin"]["executable"] == str(python)
        protected = tuple(
            root / n for n in ("services.json", "http-origin-environment.json", "serverfs.toml")
        )
        before = tuple(p.read_bytes() for p in protected)
        signature = app_identity(root / APP_NAME)
        revision = None
        generations = set()
        for index, wheel in enumerate((old, candidate, candidate)):
            assert peers(label) == baseline_peers
            assert not darwin_service._launchd_job_present(label)
            if index == 1:
                assert runtime._manager(identity, "status", "http-origin") in {
                    "not-registered",
                    "not-found",
                }
                install(uv, python, sources["candidate"], wheel, "0.30.0", temporary)
                assert tuple(p.read_bytes() for p in protected) == before
                assert app_identity(root / APP_NAME) == signature
            native("start", "--component", "core")
            status = runtime.instance_status(identity)
            assert status["configuration_state"] == "applied"
            pid = darwin_service._launchd_job_pid(label)
            assert pid is not None
            birth = readiness.process_birth(pid)
            assert birth is not None
            generation = (pid, birth)
            assert generation not in generations
            generations.add(generation)
            gate = read_record(root)
            assert gate.phase == "applied" and status["effective_revision"] == gate.revision
            if revision is None:
                revision = gate.revision
            assert gate.revision == revision
            asyncio.run(probe(port, token, candidate=index > 0))
            assert marker.read_text() == "managed-upgrade-marker"
            assert not (data / "denied.txt").exists()
            native("stop", "--component", "core")
            assert not darwin_service._launchd_job_present(label)
            assert tuple(p.read_bytes() for p in protected) == before
            assert app_identity(root / APP_NAME) == signature
            assert read_record(root).revision == revision
            assert peers(label) == baseline_peers
        assert len(generations) == 3
        passed = True
    finally:
        if staged:
            assert runtime._load_owned(identity)[1] == manifest
            stop_managed_core(identity, home=None)
            assert not darwin_service._launchd_job_present(label)
            assert runtime._manager(identity, "status", "http-origin") in {
                "not-registered",
                "not-found",
            }
            assert peers(label) == baseline_peers
            if passed:
                with _directory(root):
                    assert {item.name for item in root.parent.iterdir()} == {"service-manager"}
                    assert not any(p.is_symlink() for p in root.rglob("*"))
                    shutil.rmtree(root)
                    root.parent.rmdir()
        if passed:
            assert not root.parent.exists()
            shutil.rmtree(temporary)
        else:
            print("MACOS_MANAGED_UPGRADE_FIXTURE_RETAINED", file=sys.stderr)
    print("SAME_INSTANCE_MANAGED_MACOS_FILE_ONLY_FORWARD_UPGRADE=PASS", flush=True)


if __name__ == "__main__":
    main()
