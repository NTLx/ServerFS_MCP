"""Build pinned historical and candidate Bridges and verify private macOS rollback."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2] / "macos"
BASELINE = "fd1019498b281cdeb8c5805242f1a71222f5eebd"
REPORT = ROOT / "dist/v0270-historical-rollback-result.json"
TEST = "tests/test_darwin_v027_installed_bridge_rollback.py"
CASE = "test_installed_four_generation_bridge_rollback"
data = {"status": "running", "baseline": BASELINE, "steps": [], "wheels": []}


def save():
    temp = REPORT.with_suffix(".tmp")
    temp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    temp.replace(REPORT)


def run(name, argv, env, *, cwd=ROOT):
    result = subprocess.run(
        [str(arg) for arg in argv], cwd=cwd, env=env, capture_output=True,
        text=True, encoding="utf-8", errors="replace", timeout=600,
    )
    data["steps"].append({
        "name": name, "exit": result.returncode,
        "output": (result.stdout + "\n" + result.stderr)[-16000:],
    })
    save()
    print(f"{name}: {result.returncode}", flush=True)
    if result.returncode:
        raise RuntimeError(f"{name} failed: {result.returncode}")
    return result.stdout


def install(label, source, expected_version, scratch, uv, env):
    manifest = tomllib.loads((source / "pyproject.toml").read_text(encoding="utf-8"))
    assert manifest["project"]["name"] == "serverfs-agent-bridge"
    assert manifest["project"]["version"] == expected_version
    wheels = scratch / (label + "-wheels")
    requirements = scratch / (label + ".txt")
    venv = scratch / (label + "-venv")
    python = venv / "bin/python"
    run(label + "-build", [uv, "build", "--offline", "--wheel", "--out-dir", wheels],
        env, cwd=source)
    built = list(wheels.glob(f"serverfs_agent_bridge-{expected_version}-*.whl"))
    assert len(built) == 1
    wheel = built[0]
    data["wheels"].append({
        "name": wheel.name, "role": label,
        "sha256": hashlib.sha256(wheel.read_bytes()).hexdigest(),
    })
    save()
    run(label + "-lock", [uv, "export", "--offline", "--locked", "--no-dev",
        "--no-emit-project", "--output-file", requirements], env, cwd=source)
    run(label + "-venv", [uv, "venv", "--offline", "--no-project", "--python",
        sys._base_executable, venv], env, cwd=source)
    run(label + "-sync", [uv, "pip", "sync", "--offline", "--python",
        python, requirements], env, cwd=source)
    run(label + "-install", [uv, "pip", "install", "--offline", "--no-deps",
        "--python", python, wheel], env, cwd=source)
    run(label + "-check", [uv, "pip", "check", "--python", python], env, cwd=source)
    run(label + "-provenance", [python, "-I", "-B", "-c",
        "import sys; from pathlib import Path; from importlib.metadata import version; "
        "import serverfs_agent_bridge as b; "
        "assert Path(b.__file__).resolve().is_relative_to(Path(sys.prefix).resolve()); "
        "assert version('serverfs-agent-bridge') == sys.argv[1]", expected_version],
        env, cwd=scratch)
    return python


def main():
    if sys.platform != "darwin":
        raise SystemExit("Requires native macOS")
    REPORT.parent.mkdir(exist_ok=True)
    save()
    uv = shutil.which("uv")
    if not uv:
        raise RuntimeError("uv unavailable")
    env = {
        k: v for k, v in os.environ.items()
        if not k.upper().startswith(("SERVERFS_", "CONTROL_PLANE_", "PYTHON", "UV_PROJECT"))
        and k.upper() not in {"VIRTUAL_ENV", "CONDA_PREFIX", "UV_WORKING_DIR",
                              "PYTEST_ADDOPTS", "PYTEST_PLUGINS"}
    }
    env.update(UV_OFFLINE="1", UV_LINK_MODE="copy")
    ruff = ROOT / ".venv/bin/ruff"
    run("lint", [ruff, "check", TEST], env)
    run("format", [ruff, "format", "--check", TEST], env)
    with tempfile.TemporaryDirectory(prefix="sf27-mac-history-", dir="/tmp") as temporary:
        scratch = Path(temporary).resolve()
        archive = scratch / "baseline.tar"
        with archive.open("xb") as output:
            subprocess.run(
                ["git", "-C", str(ROOT.parent), "archive", BASELINE, "agent_bridge"],
                stdout=output, check=True, timeout=60,
            )
        with tarfile.open(archive) as bundle:
            bundle.extractall(scratch, filter="data")
        candidate = ROOT / "agent_bridge"
        candidate_version = tomllib.loads(
            (candidate / "pyproject.toml").read_text(encoding="utf-8")
        )["project"]["version"]
        old = install("historical", scratch / "agent_bridge", "0.26.0", scratch, uv, env)
        new = install("candidate", candidate, candidate_version, scratch, uv, env)
        env.update(
            SERVERFS_V27_MACOS_ROLLBACK_TEST="1",
            SERVERFS_V27_MACOS_HISTORICAL_PYTHON=str(old),
            SERVERFS_V27_MACOS_CANDIDATE_PYTHON=str(new),
        )
        xml = scratch / "rollback.xml"
        output = run("four-generation-native-ipc", [
            ROOT / ".venv/bin/python", "-I", "-B", "-m", "pytest", "-q", "-s",
            "-o", "addopts=", "-p", "no:cacheprovider", TEST, f"--junitxml={xml}",
        ], env)
        cases = list(ET.parse(xml).iter("testcase"))
        if (len(cases) != 1 or cases[0].get("name") != CASE or
                any(cases[0].find(k) is not None for k in ("failure", "error", "skipped")) or
                "MACOS_FOUR_GENERATION_ROLLBACK_PASS" not in output):
            raise RuntimeError("required four-generation rollback test did not pass")
    data["status"] = "passed"
    save()
    print("MACOS_HISTORICAL_ROLLBACK_PASS", flush=True)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        data["status"] = "failed"
        save()
        raise
