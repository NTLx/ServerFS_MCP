"""Opt-in native v0.27.0 file-only migration using a verified published wheel.

Run from macos/ with the existing offline uv cache. Random disposable native
Core/Connector jobs only; no provider network calls or production service changes.
"""

import argparse
import hashlib
import json
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

from serverfs_mcp import darwin_instance_runtime as runtime
from serverfs_mcp import darwin_service
from serverfs_mcp.darwin_instances import APP_NAME, instance_service_home
from serverfs_mcp.instance_identity import InstanceIdentity
from serverfs_mcp.managed_http_probe import verify_file_core

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--execute", action="store_true", required=True)
parser.add_argument("--released-wheel", type=Path, required=True)
parser.add_argument("--connectors", action="store_true")
args = parser.parse_args()
OLD = args.released_wheel.resolve(strict=True)
OLD_SHA = "e4d6f60f41affb1100fab0eeb6269992e4e96502968d4f334c0d5fe345f23515"
assert OLD.name == "serverfs_mcp-0.27.0-py3-none-macosx_27_0_arm64.whl"
assert hashlib.sha256(OLD.read_bytes()).hexdigest() == OLD_SHA
checkout = Path(__file__).resolve().parents[2]
UV = shutil.which("uv")
if UV is None:
    for candidate in (
        checkout / ".venv/bin/uv",
        Path.home() / ".local/bin/uv",
        Path("/opt/homebrew/bin/uv"),
    ):
        if candidate.is_file():
            UV = str(candidate)
            break
assert UV is not None, "offline uv executable required"
assert sys.platform == "darwin" and Path.cwd().resolve() == checkout
connectors = args.connectors
identity = InstanceIdentity("v28r-" + secrets.token_hex(8))
label = identity.macos_label("core")
connector_components = ("cloudflare", "openai") if connectors else ()
connector_labels = tuple(identity.macos_label(c) for c in connector_components)
fixture_labels = {label, *connector_labels}
root = instance_service_home(identity)
assert not root.parent.exists() and not root.parent.is_symlink()
assert not any(darwin_service._launchd_job_present(job_label) for job_label in fixture_labels)


def peers():
    output = subprocess.check_output(["launchctl", "list"], text=True, timeout=15)
    return {
        row.split()[-1]: darwin_service._launchd_job_pid(row.split()[-1])
        for row in output.splitlines()
        if row.split()
        and row.split()[-1].startswith("com.ntlx.serverfs.")
        and row.split()[-1] not in fixture_labels
    }


def run(*argv, timeout=120):
    command = (UV, *argv[1:]) if argv and argv[0] == "uv" else argv
    return subprocess.run([str(x) for x in command], check=True, timeout=timeout)


def install(wheel, site):
    with zipfile.ZipFile(wheel) as archive:
        names = [n for n in archive.namelist() if not n.endswith("/")]
        roots = {n.split("/")[0] for n in names}
        metadata = roots - {"serverfs_mcp"}
        assert len(metadata) == 1 and "serverfs_mcp" in roots
        assert all(n.startswith("serverfs_mcp-") and n.endswith(".dist-info") for n in metadata)
        assert all(".." not in Path(n).parts and not Path(n).is_absolute() for n in names)
        # The site-packages directory is in this fixture-only venv.
        assert site.is_relative_to(tmp) and site.is_dir() and not site.is_symlink()
        for dest in (site / "serverfs_mcp", *site.glob("serverfs_mcp-*.dist-info")):
            if dest.exists():
                assert dest.is_dir() and not dest.is_symlink()
                shutil.rmtree(dest)
        archive.extractall(site)
        assert all((site / n).read_bytes() == archive.read(n) for n in names)
        assert {
            str(p.relative_to(site))
            for name in roots
            for p in (site / name).rglob("*")
            if p.is_file()
        } == set(names)


baseline = peers()
tmp = Path(tempfile.mkdtemp(prefix="v028-release-macos-")).resolve()
tmp.chmod(0o700)
safe_cleanup = False
try:
    run("uv", "build", "--offline", "--wheel", "--out-dir", tmp / "candidate")
    candidates = list((tmp / "candidate").glob("serverfs_mcp-*.whl"))
    assert len(candidates) == 1
    candidate = candidates[0]
    assert hashlib.sha256(candidate.read_bytes()).hexdigest() != OLD_SHA
    print("DEVELOPMENT_WHEEL_BUILT", hashlib.sha256(candidate.read_bytes()).hexdigest(), flush=True)
    run("uv", "venv", "--offline", "--python", sys.executable, tmp / "venv")
    python = tmp / "venv/bin/python"
    site = Path(
        subprocess.check_output(
            [
                str(python),
                "-I",
                "-B",
                "-c",
                "import sysconfig; print(sysconfig.get_path('purelib'))",
            ],
            text=True,
        ).strip()
    )
    assert site.is_relative_to(tmp)
    requirements = tmp / "locked-requirements.txt"
    lock = (checkout / "uv.lock").read_bytes()
    run(
        "uv",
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
    )
    assert (checkout / "uv.lock").read_bytes() == lock
    run(
        "uv",
        "pip",
        "install",
        "--offline",
        "--no-deps",
        "--link-mode",
        "copy",
        "--python",
        python,
        "-r",
        requirements,
    )
    install(OLD, site)
    run("uv", "pip", "check", "--python", python)

    def check_import():
        run(
            python,
            "-I",
            "-B",
            "-c",
            "import serverfs_mcp, sys; from pathlib import Path; "
            "assert Path(serverfs_mcp.__file__).is_relative_to(Path(sys.argv[1])); "
            "import mcp, starlette, uvicorn",
            site,
        )

    check_import()
    print("RELEASED_CORE_PACKAGE_BYTES_VERIFIED", flush=True)
    build_script = site / "serverfs_mcp/_darwin_service_manager/build.sh"
    run("bash", build_script, tmp / "old-build", timeout=180)
    initial_template = tmp / "old-build" / APP_NAME
    data, operator = tmp / "data", tmp / "operator"
    data.mkdir(mode=0o700)
    operator.mkdir(mode=0o700)
    (data / "hello.txt").write_text("fixture")
    config = operator / "serverfs.toml"
    config.write_text(f"[[workdirs]]\nalias = 'fixture'\npath = '{data}'\nread_only = false\n")
    config.chmod(0o600)
    token = secrets.token_hex(32)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    env = operator / "core.env"
    env.write_text(
        f"SERVERFS_HTTP_API_KEY={token}\n"
        f"SERVERFS_HTTP_ALLOWED_HOSTS=fixture.invalid,127.0.0.1:{port}\n"
    )
    env.chmod(0o600)
    run(
        python,
        "-I",
        "-B",
        "-c",
        "import sys; from pathlib import Path; "
        "from serverfs_mcp import darwin_instance_runtime as r; "
        "from serverfs_mcp.instance_identity import InstanceIdentity; "
        "i=InstanceIdentity(sys.argv[1]); "
        "r.stage_file_only_instance(i, Path(sys.argv[2]), Path(sys.argv[3]), int(sys.argv[4]), "
        "'fixture.invalid', Path(sys.argv[5]))",
        identity.instance_id,
        config,
        env,
        port,
        initial_template,
    )
    if connectors:
        ingress = tmp / "ingress"
        ingress.mkdir(mode=0o700)
        dummy = ingress / "fixture-connector"
        dummy.write_text("#!/bin/sh\nexec /bin/sleep 600\n")
        dummy.chmod(0o700)
        inputs = tuple(ingress / name for name in ("cloudflare.token", "control.key", "bearer.key"))
        for path, value in zip(
            inputs, (secrets.token_hex(32), secrets.token_hex(32), "Bearer " + token), strict=True
        ):
            path.write_text(value)
            path.chmod(0o600)
        original_inputs = tuple(p.read_bytes() for p in inputs)
        run(
            python,
            "-I",
            "-B",
            "-c",
            "import sys; from pathlib import Path; "
            "from serverfs_mcp import darwin_instance_runtime as r; "
            "from serverfs_mcp.instance_identity import InstanceIdentity; "
            "i=InstanceIdentity(sys.argv[1]); "
            "r.stage_cloudflare_connector(i, Path(sys.argv[2]), Path(sys.argv[3])); "
            "r.stage_openai_http_connector(i, Path(sys.argv[2]), sys.argv[4], "
            "Path(sys.argv[5]), Path(sys.argv[6]))",
            identity.instance_id,
            dummy,
            inputs[0],
            "tunnel_" + secrets.token_hex(16),
            inputs[1],
            inputs[2],
        )

    def service(action, component):
        assert action in ("start", "stop") and component in ("core", "cloudflare", "openai")
        run(
            python,
            "-I",
            "-B",
            "-c",
            "import sys; from serverfs_mcp import darwin_instance_runtime as r; "
            "from serverfs_mcp.instance_identity import InstanceIdentity; "
            "assert sys.argv[2] in ('start','stop'); "
            "getattr(r, sys.argv[2]+'_component')(InstanceIdentity(sys.argv[1]),sys.argv[3])",
            identity.instance_id,
            action,
            component,
        )

    service("start", "core")
    assert verify_file_core(port, token, (("fixture", "read-write"),))

    if connectors:
        for component in connector_components:
            service("start", component)
        assert all(darwin_service._launchd_job_pid(job_label) for job_label in connector_labels)
        for component in connector_components:
            service("stop", component)
        assert not any(darwin_service._launchd_job_present(job) for job in connector_labels)
        print("PUBLISHED_V0270_NATIVE_CONNECTOR_START_STOP_PASS", flush=True)
    assert peers() == baseline
    print("RELEASED_V027_NATIVE_CORE_READY", flush=True)
    old_manifest = (root / "services.json").read_bytes()
    old_auth = (root / "http-origin-environment.json").read_bytes()
    original_app = root / APP_NAME
    original_app_bytes = {
        str(path.relative_to(original_app)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in original_app.rglob("*")
        if path.is_file()
    }
    assert json.loads(old_manifest)["services"]["http-origin"]["executable"] == str(python)
    run(
        python,
        "-I",
        "-B",
        "-c",
        "import sys; from serverfs_mcp import darwin_instance_runtime as r; "
        "from serverfs_mcp.instance_identity import InstanceIdentity; "
        "r.stop_component(InstanceIdentity(sys.argv[1]), 'core')",
        identity.instance_id,
    )
    assert not darwin_service._launchd_job_present(label)
    install(candidate, site)
    run("uv", "pip", "check", "--python", python)
    check_import()
    app = root / APP_NAME
    signature_before = {
        str(path.relative_to(app)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in app.rglob("*")
        if path.is_file()
    }
    assert (root / "services.json").read_bytes() == old_manifest
    assert (root / "http-origin-environment.json").read_bytes() == old_auth
    assert signature_before == original_app_bytes
    if connectors:
        assert runtime._manager(identity, "status", "http-origin") in {
            "not-registered",
            "not-found",
        }
        assert runtime._manager(identity, "register", "cloudflare") == "enabled"
        active_pid = darwin_service._launchd_job_pid(connector_labels[0])
        assert active_pid
        refused = subprocess.run(
            [
                str(python),
                "-I",
                "-B",
                "-m",
                "serverfs_mcp.cli",
                "migrate-v0270",
                "--instance",
                identity.instance_id,
            ],
            capture_output=True,
            timeout=60,
            check=False,
        )
        assert refused.returncode != 0
        assert darwin_service._launchd_job_pid(connector_labels[0]) == active_pid
        assert (root / "services.json").read_bytes() == old_manifest
        assert (root / "http-origin-environment.json").read_bytes() == old_auth
        assert not (root / "services.v0270.json").exists()
        service("stop", "cloudflare")
        assert not darwin_service._launchd_job_present(connector_labels[0])
        print("PUBLISHED_V0270_ACTIVE_CONNECTOR_MIGRATION_REFUSED=PASS", flush=True)
    # Simulate interruption after durable backup, before manifest selection.
    backup = root / "services.v0270.json"
    runtime._new_private_file(backup, old_manifest)
    launcher = app / "Contents/Resources/serverfs-service-launcher"
    result = subprocess.run(
        [str(launcher), identity.instance_id, "http-origin"],
        capture_output=True,
        timeout=15,
        check=False,
    )
    assert result.returncode != 0
    with socket.socket() as sock:
        sock.settimeout(1)
        assert sock.connect_ex(("127.0.0.1", port)) != 0
    assert not darwin_service._launchd_job_present(label)
    assert (root / "services.json").read_bytes() == old_manifest
    print("RELEASED_APP_LEGACY_RAW_START_FENCED=PASS", flush=True)
    run(
        python,
        "-I",
        "-B",
        "-m",
        "serverfs_mcp.cli",
        "migrate-v0270",
        "--instance",
        identity.instance_id,
    )
    assert (root / "services.v0270.json").read_bytes() == old_manifest
    assert (root / "http-origin-environment.json").read_bytes() == old_auth
    assert (root / "serverfs.toml").read_bytes() == config.read_bytes()
    if connectors:
        previous_services = json.loads(old_manifest)["services"]
        current_services = json.loads((root / "services.json").read_bytes())["services"]
        assert (
            set(previous_services)
            == set(current_services)
            == {"http-origin", "cloudflare", "tunnel"}
        )
        for key in ("cloudflare", "tunnel"):
            assert current_services[key] == {
                **previous_services[key],
                "working_directory": str(root),
            }
        assert tuple(p.read_bytes() for p in inputs) == original_inputs
        print("PUBLISHED_V0270_CONNECTOR_SPECS_CREDENTIALS_RETAINED=PASS", flush=True)
    launcher = app / "Contents/Resources/serverfs-service-launcher"
    run(launcher, "--validate-only", identity.instance_id, "http-origin")
    print("NEW_SIGNED_LAUNCHER_MANIFEST_VALID=PASS", flush=True)

    def restart():
        result = subprocess.run(
            [
                str(python),
                "-I",
                "-B",
                "-m",
                "serverfs_mcp.instance_operator",
                "restart",
                "--instance",
                identity.instance_id,
                "--json",
            ],
            text=True,
            capture_output=True,
            timeout=120,
            check=False,
        )
        status = json.loads(result.stdout)
        if result.returncode:
            print(
                "FIXTURE_RESTART_REFUSED", result.returncode, status.get("reason_code"), flush=True
            )
            result.check_returncode()
        assert status["configuration_state"] == "applied"
        assert status["effective_revision"] == status["configured_revision"]
        return status["effective_revision"]

    first = restart()
    assert verify_file_core(port, token, (("fixture", "read-write"),))
    if connectors:
        for component in connector_components:
            service("start", component)
        connector_pids = tuple(darwin_service._launchd_job_pid(job) for job in connector_labels)
        assert all(connector_pids)
    policy = root / "serverfs.toml"
    policy.write_text(policy.read_text().replace("read_only = false", "read_only = true"))
    assert restart() != first
    assert verify_file_core(port, token, (("fixture", "read-only"),))
    if connectors:
        observed_pids = tuple(darwin_service._launchd_job_pid(job) for job in connector_labels)
        assert observed_pids == connector_pids
        assert tuple(p.read_bytes() for p in inputs) == original_inputs
        assert json.loads((root / "services.json").read_bytes())["services"] == current_services
        print("PUBLISHED_V0270_MIGRATED_CONNECTORS_UNCHANGED_ON_RESTART=PASS", flush=True)
    assert peers() == baseline
    assert signature_before == {
        str(path.relative_to(app)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in app.rglob("*")
        if path.is_file()
    }
    print("PUBLISHED_V0270_APP_AND_WHEEL_MIGRATION_PASS", flush=True)
finally:
    if root.exists():
        assert root == instance_service_home(identity) and not root.is_symlink()
        for component, connector_label in zip(connector_components, connector_labels, strict=True):
            if darwin_service._launchd_job_present(connector_label):
                runtime.stop_component(identity, component)
            assert not darwin_service._launchd_job_present(connector_label)
        if darwin_service._launchd_job_present(label):
            runtime.stop_component(identity, "core")
        assert not darwin_service._launchd_job_present(label)
        assert runtime._manager(identity, "status", "http-origin") in {
            "not-registered",
            "not-found",
        }
        assert peers() == baseline
        shutil.rmtree(root.parent)
    safe_cleanup = (
        not root.parent.exists()
        and not any(darwin_service._launchd_job_present(job_label) for job_label in fixture_labels)
        and peers() == baseline
    )
    if safe_cleanup:
        shutil.rmtree(tmp)
        print("RELEASED_WHEEL_NATIVE_FIXTURE_CLEANUP_PASS", flush=True)
    else:
        raise RuntimeError("fixture cleanup not verified; retained private fixture")
