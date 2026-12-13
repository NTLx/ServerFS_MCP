"""Windows grant capture regression: private ordinary files and hardlink rejection."""

import os

import pytest

from serverfs_agent_bridge import private_state
from serverfs_agent_bridge.core_grants_private import _read_private_grants
from serverfs_agent_bridge.store import TaskStore


def test_native_private_file_capture(tmp_path):
    store = TaskStore(tmp_path.resolve() / "state")
    path = store.state_dir / "core-grants.json"
    private_state.ensure_private_file(path, mode=0o600, not_regular="unsafe fixture")
    staging = store.state_dir / "staging.json"
    private_state.ensure_private_file(staging, mode=0o600, not_regular="unsafe fixture")
    fd = os.open(staging, private_state.open_flags("write"))
    try:
        os.write(fd, b"{}")
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(staging, path)
    # The production fsync/replace sequence must remain readable even
    # when CRT fstat and path stat disagree about ctime.
    fd = os.open(path, private_state.open_flags("read"))
    try:
        opened, named = os.fstat(fd), path.lstat()
        assert (opened.st_dev, opened.st_ino, opened.st_birthtime_ns) == (
            named.st_dev,
            named.st_ino,
            named.st_birthtime_ns,
        )
    finally:
        os.close(fd)
    assert _read_private_grants(store) == b"{}"
    second = store.state_dir / "second.json"
    os.link(path, second)
    with pytest.raises(ValueError):
        _read_private_grants(store)
