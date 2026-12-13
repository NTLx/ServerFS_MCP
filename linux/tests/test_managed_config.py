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
path = '/srv/serverfs-fixtures/docs'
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
            BASE + "\n[[workdirs]]\nalias = \"docs\"\npath = '/srv/serverfs-fixtures/other'\n"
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


def test_managed_linux_preserves_legacy_policy_dimensions() -> None:
    policy = """\
[defaults]
allow_hidden = true
disable_default_deny = true
extra_deny_globs = ["*.secret", "private/**"]
max_read_bytes = 500
max_read_lines = 10
max_write_bytes = 700
binary_transfer_enabled = true
max_binary_transfer_bytes = 1000

[[workdirs]]
alias = "one"
path = "/srv/one"
allow_hidden = false
disable_default_deny = false
extra_deny_globs = ["*.secret", "local/**"]
max_read_bytes = 200
max_read_lines = 3
max_write_bytes = 300
binary_transfer_enabled = false
max_binary_transfer_bytes = 400

[[workdirs]]
alias = "two"
path = "/srv/two"
extra_deny_globs = []
"""
    (first, second), _ = parse_managed_config(policy.encode())
    assert first.policy.allow_hidden is False
    assert first.policy.disable_default_deny is False
    assert first.policy.extra_deny_globs == ("*.secret", "private/**", "local/**")
    assert first.policy.max_read_bytes == 200
    assert first.policy.max_read_lines == 3
    assert first.policy.max_write_bytes == 300
    assert first.policy.binary_transfer_enabled is False
    assert first.policy.max_binary_transfer_bytes == 400
    assert second.policy.allow_hidden is True
    assert second.policy.disable_default_deny is True
    assert second.policy.extra_deny_globs == ("*.secret", "private/**")
    assert second.policy.max_read_bytes == 500
    assert second.policy.max_read_lines == 10
    assert second.policy.max_write_bytes == 700
    assert second.policy.binary_transfer_enabled is True
    assert second.policy.max_binary_transfer_bytes == 1000


@pytest.mark.parametrize(
    "override",
    [
        'allow_hidden = "true"',
        "disable_default_deny = 1",
        'extra_deny_globs = "private/**"',
        'extra_deny_globs = [""]',
        "extra_deny_globs = [1]",
        "max_read_bytes = 0",
        "max_read_lines = true",
        "max_write_bytes = -1",
        "binary_transfer_enabled = 1",
        "max_binary_transfer_bytes = -1",
    ],
)
def test_managed_linux_rejects_invalid_overrides(override: str) -> None:
    with pytest.raises(NativeConfigError):
        parse_managed_config((BASE + override + "\n").encode())


def test_managed_linux_retains_slot_ceiling() -> None:
    text = "".join(f'[[workdirs]]\nalias = "w{i}"\npath = "/srv/w{i}"\n' for i in range(17))
    with pytest.raises(NativeConfigError, match="too many workdirs"):
        parse_managed_config(text.encode())


def test_legacy_native_input_keeps_original_schema(tmp_path: Path) -> None:
    config = tmp_path / "serverfs.toml"
    config.write_text(BASE + "disable_default_deny = true\n", encoding="utf-8")
    with pytest.raises(NativeConfigError, match="unknown keys"):
        load_native_config(config)
