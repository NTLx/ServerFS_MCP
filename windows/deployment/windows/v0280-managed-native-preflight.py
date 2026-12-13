"""Read-only preflight for future disposable v0.28 managed Scheduler acceptance.

No installation, registration, service operation, credentials or ACL changes.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

from serverfs_mcp.native_endpoint import current_user_sid
from serverfs_mcp.windows_v25 import storage
from serverfs_mcp.windows_v25.tasks import Scheduler

REPO = Path(__file__).resolve().parents[2]
TARGET = "v028-b15b-smoke"
NATIVE = REPO / "native/windows"


def main():
    assert sys.platform == "win32"
    sid = current_user_sid()
    assert sid
    base = storage.root(TARGET)
    assert not base.exists() and not base.is_symlink()
    storage.check_private(storage.root(), directory=True, sid=sid)
    counts = {}
    for component in ("core", "bridge", "cloudflare", "openai"):
        manifests = storage.component_inventory(component)
        assert all(x.instance_id != TARGET for x in manifests)
        counts[component] = len(manifests)
    print("PRIVATE_INSTANCE_INVENTORY=PASS", counts, flush=True)
    query = subprocess.run(
        ["schtasks.exe", "/Query", "/FO", "CSV", "/NH"],
        capture_output=True,
        timeout=25,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert query.returncode == 0
    assert TARGET.encode("ascii") not in query.stdout.lower()
    print("ISOLATED_TASK_ID_AVAILABLE=PASS", flush=True)
    # Source version, not a historical fixture wheel pin, governs this run.
    cargo = tomllib.loads((NATIVE / "Cargo.toml").read_text(encoding="utf-8"))
    version = cargo["package"]["version"]
    assert (NATIVE / "Cargo.lock").is_file()
    print("NATIVE_SOURCE_VERSION:", version, flush=True)
    wheels = sorted((NATIVE / "target/wheels").glob("serverfs_windows_native-*.whl"))
    compatible = [
        wheel for wheel in wheels if wheel.name.startswith(f"serverfs_windows_native-{version}-")
    ]
    print("MATCHING_SOURCE_VERSION_WHEEL:", bool(compatible), flush=True)
    # A filename/version is not provenance proof. Build from the locked
    # source in a separate fixture environment before actual registration.
    for name in ("uv", "cargo", "rustc", "maturin"):
        executable = shutil.which(name)
        if not executable:
            print(f"BUILDER_{name.upper()}=UNAVAILABLE", flush=True)
            continue
        result = subprocess.run(
            [executable, "--version"],
            capture_output=True,
            timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        print(
            f"BUILDER_{name.upper()}={'AVAILABLE' if result.returncode == 0 else 'UNVERIFIED'}",
            flush=True,
        )
    from serverfs_mcp.instance_operator import NativeOperator
    from serverfs_mcp.managed_activation import require_activation

    assert callable(NativeOperator.restart) and callable(require_activation)
    assert callable(Scheduler.install)
    print("CURRENT_MANAGED_MODULE_IMPORT=PASS", flush=True)
    print("WINDOWS_MANAGED_NATIVE_READONLY_INVENTORY=PASS", flush=True)
    if not compatible:
        print("WINDOWS_NATIVE_BUILD_REQUIRED", flush=True)
        raise SystemExit(3)
    # Even a matching filename needs provenance validation before use.
    print("WINDOWS_NATIVE_WHEEL_PROVENANCE_NOT_VERIFIED", flush=True)
    raise SystemExit(3)


if __name__ == "__main__":
    main()
