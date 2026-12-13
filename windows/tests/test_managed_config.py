"""v0.28 managed configuration snapshot parsing (no service changes)."""

from pathlib import Path

import pytest

from serverfs_mcp.native_config import (
    NativeConfigError,
    load_native_config,
    parse_managed_config,
)

BASE = """\
[[workdirs]]
alias = "docs"
path = 'C:\\ServerFS-fixtures\\docs'
"""


def test_managed_parse_uses_captured_bytes(tmp_path: Path) -> None:
    config = tmp_path / "serverfs.toml"
    config.write_text(BASE, encoding="utf-8")
    snapshot = config.read_bytes()
    config.write_text(BASE + "read_only = false\n", encoding="utf-8")

    workdirs, settings = parse_managed_config(snapshot)
    assert len(workdirs) == 1
    assert workdirs[0].alias == "docs"
    assert workdirs[0].read_only is True
    assert settings.bridge_required is False
    assert load_native_config(config)[0][0].read_only is False


@pytest.mark.parametrize(
    "policy",
    [
        b"\xff",
        b"[[workdirs]",
        BASE.encode() + b'alias = "duplicate-key"\n',
        b"unknown = true\n" + BASE.encode(),
        b"[server]\nunknown = true\n" + BASE.encode(),
        BASE.encode() + b"unknown_key = true\n",
        BASE.encode() + b'agent_mode = "workspace-write"\n',
        (
            BASE + "\n[[workdirs]]\nalias = \"docs\"\npath = 'C:\\ServerFS-fixtures\\other'\n"
        ).encode(),
    ],
)
def test_managed_policy_rejects_invalid_snapshot(policy: bytes) -> None:
    with pytest.raises(NativeConfigError):
        parse_managed_config(policy)


def test_managed_snapshot_preserves_existing_policy(tmp_path: Path) -> None:
    config = tmp_path / "serverfs.toml"
    config.write_text(BASE, encoding="utf-8")
    assert parse_managed_config(config.read_bytes()) == load_native_config(config)
