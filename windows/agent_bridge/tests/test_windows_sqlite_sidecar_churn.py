"""Native Windows SQLite sidecar churn regression using the real Bridge store.

The test never contacts a provider or an installed service. Four threads
repeatedly open/close actual SQLite connections beneath the owner-only DACL,
exercising concurrent WAL/SHM teardown rather than mocking file existence.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from platform_contract import require_windows_kernel
from serverfs_agent_bridge.errors import BridgeError
from serverfs_agent_bridge.store import TaskStore

require_windows_kernel("real NTFS sidecar ACL and SQLite handle lifecycle required")


def test_concurrent_read_connections_do_not_fail_on_vanishing_sidecars(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "state")
    store.create_task(
        task_id="agt_acl_churn",
        runtime="fake",
        workdir_alias="repo",
        workdir_slot=1,
        relative_cwd="",
        profile="review",
        continue_from_task_id=None,
    )

    def read_many(_: int) -> int:
        for _step in range(60):
            task = store.get_task("agt_acl_churn")
            assert task.status == "queued"
        return 60

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert sum(pool.map(read_many, range(4))) == 240

    store._secure_database_files()
    assert store.get_task("agt_acl_churn").status == "queued"


def test_connection_lifecycle_serializes_acl_verification_and_releases_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = TaskStore(tmp_path / "state")
    verify = store._secure_database_files
    checks = 0
    fail = False

    def checked_verify() -> None:
        nonlocal checks
        assert store._connection_lock.locked()
        checks += 1
        if fail:
            raise BridgeError("PRIVATE_STATE_CHECK_FAILED", "simulated ACL failure")
        verify()

    monkeypatch.setattr(store, "_secure_database_files", checked_verify)
    with store._connect() as connection:
        assert store._connection_lock.locked()
        assert connection.execute("SELECT 1").fetchone()[0] == 1
    assert checks == 1 and not store._connection_lock.locked()

    fail = True
    with pytest.raises(BridgeError) as exc:
        with store._connect() as connection:
            connection.execute("SELECT 1")
    assert exc.value.code == "PRIVATE_STATE_CHECK_FAILED"
    assert checks == 2 and not store._connection_lock.locked()

    fail = False
    with store._connect() as connection:
        assert connection.execute("SELECT 1").fetchone()[0] == 1
    assert checks == 3 and not store._connection_lock.locked()
