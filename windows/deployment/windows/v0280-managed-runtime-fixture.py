"""Build and verify a private disposable Windows managed-Core environment.

Requires SERVERFS_V0280_NATIVE_WHEEL and SERVERFS_V0280_NATIVE_SHA256
from a preceding offline locked-source build of the 0.28.0 native wheel.
No Scheduler registration, existing runtime changes or network fallback.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
NATIVE: Path
SHA256: str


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
    with tempfile.TemporaryDirectory(prefix="serverfs-managed-wheel-") as directory:
        temp = Path(directory)
        out = temp / "wheels"
        out.mkdir()
        env = dict(os.environ)
        env["UV_OFFLINE"] = "true"
        env["UV_LINK_MODE"] = "copy"

        def run(command, timeout=180):
            result = subprocess.run(
                command,
                cwd=REPO,
                env=env,
                capture_output=True,
                timeout=timeout,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if result.returncode:
                message = result.stderr.decode("utf-8", errors="replace")
                for path in (str(REPO), str(temp), str(Path.home())):
                    message = message.replace(path, "<local>")
                print(message[-4000:], file=sys.stderr)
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
        )
        with zipfile.ZipFile(wheel) as archive:
            assert archive.testzip() is None
            for path in paths:
                name = "serverfs_mcp/" + path
                assert archive.read(name) == (REPO / "src" / name).read_bytes()
        print("PRODUCT_WHEEL_CURRENT_SOURCE=PASS", flush=True)
        venv = temp / "venv"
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
        cmd = [
            uv,
            "pip",
            "install",
            "--offline",
            "--python",
            str(python),
            "-r",
            str(requirements),
            str(wheel),
            str(NATIVE),
        ]
        run([*cmd, "--dry-run"])
        print("FRESH_VENV_OFFLINE_RESOLUTION=PASS", flush=True)
        run(cmd)
        assert (REPO / "uv.lock").read_bytes() == lock
        run([uv, "pip", "check", "--python", str(python)])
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
    print("WINDOWS_MANAGED_OFFLINE_RUNTIME_PREFLIGHT=PASS", flush=True)


if __name__ == "__main__":
    main()
