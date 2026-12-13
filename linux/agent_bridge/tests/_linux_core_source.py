"""Load only the owning Linux Core's journal source for cross-component fixtures.

The Bridge test environment intentionally does not install the Core package.
Use the same test-only package stub as the legacy provisioning fixture, without
depending on collection order or the caller's installed packages. Child
processes import this module independently.
"""

from __future__ import annotations

import sys
import tomllib
from importlib import import_module
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "src/serverfs_mcp"
package = sys.modules.get("serverfs_mcp")
if package is None:
    package = ModuleType("serverfs_mcp")
    package.__path__ = [str(PACKAGE)]
    metadata = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    package.SERVER_VERSION = metadata["project"]["version"]
    sys.modules["serverfs_mcp"] = package
if [Path(path).resolve() for path in package.__path__] != [PACKAGE]:
    raise RuntimeError("cross-component fixture must load the owning Linux Core source")

activation = import_module("serverfs_mcp.managed_activation")
if Path(activation.__file__).resolve() != PACKAGE / "managed_activation.py":
    raise RuntimeError("cross-component fixture loaded a foreign activation writer")

ActivationRecord = activation.ActivationRecord
hold_activation = activation.hold_activation
read_record = activation.read_record
