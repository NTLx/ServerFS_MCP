"""Isolated offline native wheel build for managed Core acceptance.

Build only a copied source tree and locked Cargo dependencies, never touch
installed runtime or original native target/wheels. No network fallback.
"""

from __future__ import annotations

import hashlib
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import tomllib
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
NATIVE = REPO / "native/windows"


def main():
    assert sys.platform == "win32"
    uv = shutil.which("uv")
    cargo = shutil.which("cargo")
    assert uv and cargo
    metadata = tomllib.loads((NATIVE / "Cargo.toml").read_text(encoding="utf-8"))
    version = metadata["package"]["version"]
    lock = (NATIVE / "Cargo.lock").read_bytes()
    output = NATIVE / "target" / ("v0280-fixture-" + secrets.token_hex(8))
    assert not output.exists()
    output.mkdir()
    success = False
    try:
        with tempfile.TemporaryDirectory(prefix="serverfs-native-b15b-") as directory:
            temp = Path(directory)
            source = temp / "source"
            shutil.copytree(
                NATIVE,
                source,
                ignore=shutil.ignore_patterns("target", "__pycache__", "*.pyc", ".git"),
            )
            assert (source / "Cargo.lock").read_bytes() == lock
            env = dict(os.environ)
            env["CARGO_NET_OFFLINE"] = "true"
            env["UV_OFFLINE"] = "true"
            env["CARGO_TARGET_DIR"] = str(temp / "cargo-target")

            def run(command, timeout):
                result = subprocess.run(
                    command,
                    cwd=source,
                    env=env,
                    capture_output=True,
                    timeout=timeout,
                    check=False,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                if result.returncode:
                    # Local build error is diagnostic; redact private paths.
                    stderr = result.stderr.decode("utf-8", errors="replace")
                    for path in (str(REPO), str(temp), str(Path.home())):
                        stderr = stderr.replace(path, "<local>")
                    print(stderr[-4000:], file=sys.stderr)
                    raise SystemExit(result.returncode)

            run([cargo, "metadata", "--offline", "--locked", "--format-version", "1"], 120)
            print("CARGO_LOCKED_OFFLINE_METADATA=PASS", flush=True)
            run([uv, "build", "--wheel", "--offline", "--out-dir", str(output)], 300)
            assert (source / "Cargo.lock").read_bytes() == lock
            assert (NATIVE / "Cargo.lock").read_bytes() == lock
            wheels = list(output.glob("*.whl"))
            assert len(wheels) == 1
            wheel = wheels[0]
            assert wheel.name.startswith(f"serverfs_windows_native-{version}-")
            with zipfile.ZipFile(wheel) as archive:
                assert archive.testzip() is None
                names = archive.namelist()
                assert any(name.endswith(".pyd") for name in names)
                metadata = [name for name in names if name.endswith(".dist-info/METADATA")]
                assert len(metadata) == 1
                assert f"Version: {version}\n" in archive.read(metadata[0]).decode("utf-8")
            digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
            print("NATIVE_WHEEL_SHA256:", digest, flush=True)
            print("NATIVE_WHEEL_REPO_RELATIVE:", wheel.relative_to(REPO).as_posix(), flush=True)
            print("WINDOWS_LOCKED_OFFLINE_NATIVE_BUILD=PASS", flush=True)
            success = True
    finally:
        if not success:
            shutil.rmtree(output)


if __name__ == "__main__":
    main()
