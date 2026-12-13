"""Signed-v2 identity and atomic retry claims, independent of transport/provider."""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from serverfs_agent_bridge import store as store_module
from serverfs_agent_bridge.errors import BridgeError
from serverfs_agent_bridge.models import TaskStatus
from serverfs_agent_bridge.store import TaskStore
from serverfs_agent_bridge.submission_identity import CoreExecutionIdentity, CoreRetryKey
from serverfs_agent_bridge.util import utc_after

ROOT_A = "a" * 64
ROOT_B = "b" * 64
IDENTITY = CoreExecutionIdentity(ROOT_A, "c" * 64)
FINGERPRINT = "d" * 64


def key(now: int, seconds: int = 60) -> str:
    return f"v2.{now + seconds}.{'e' * 32}"


def create(
    store: TaskStore,
    task_id: str,
    *,
    core: str | None = "alpha",
    alias: str = "repo",
    identity: CoreExecutionIdentity | None = IDENTITY,
    retry: str | None = None,
    fingerprint: str = FINGERPRINT,
    legacy_key: str | None = None,
    retention: int = 120,
):
    return store.create_task(
        task_id=task_id,
        runtime="fake",
        workdir_alias=alias,
        workdir_slot=1,
        relative_cwd="",
        profile="review",
        continue_from_task_id=None,
        owner_core_id=core,
        core_execution=identity,
        core_retry_key=retry,
        retry_retention_seconds=retention if retry else None,
        request_fingerprint=fingerprint,
        idempotency_key=legacy_key,
    )


def lookup(
    store: TaskStore,
    retry: str,
    *,
    core: str = "alpha",
    alias: str = "repo",
    identity: CoreExecutionIdentity = IDENTITY,
    fingerprint: str = FINGERPRINT,
):
    return store.get_core_retry(
        core_id=core,
        workdir_alias=alias,
        identity=identity,
        key=retry,
        request_fingerprint=fingerprint,
    )


def test_key_format_and_bounds():
    now = 1_800_000_000
    parsed = CoreRetryKey.parse(key(now), now=now)
    parsed.validate_new(now=now, retention_seconds=60)
    for invalid in (
        "legacy",
        f"v2.0.{'a' * 32}",
        f"v2.01800000060.{'a' * 32}",
        f"v2.{now + 60}.{'A' * 32}",
        key(now) + "\n",
    ):
        with pytest.raises(BridgeError) as exc:
            CoreRetryKey.parse(invalid, now=now)
        assert exc.value.code == "INVALID_REQUEST"
    with pytest.raises(BridgeError) as exc:
        CoreRetryKey.parse(key(now, 0), now=now)
    assert exc.value.code == "AGENT_IDEMPOTENCY_EXPIRED"
    for duration, retention in ((61, 60), (86401, 100000)):
        with pytest.raises(BridgeError) as exc:
            CoreRetryKey.parse(key(now, duration), now=now).validate_new(
                now=now, retention_seconds=retention
            )
        assert exc.value.code == "INVALID_REQUEST"


def test_scoped_retry_and_legacy_index_are_independent(tmp_path: Path):
    store = TaskStore(tmp_path / "state")
    retry = key(int(time.time()))
    create(store, "agt_legacy", core=None, identity=None, legacy_key=retry)
    assert lookup(store, retry) is None
    create(store, "agt_alpha", retry=retry)
    assert store.get_task_by_idempotency_key(retry).task_id == "agt_legacy"
    assert lookup(store, retry).task_id == "agt_alpha"
    assert lookup(store, retry, core="beta") is None
    assert lookup(store, retry, alias="other") is None
    assert lookup(store, retry, identity=CoreExecutionIdentity(ROOT_B, "c" * 64)) is None
    create(store, "agt_beta", core="beta", retry=retry)
    create(store, "agt_other", alias="other", retry=retry)
    create(store, "agt_root_b", identity=CoreExecutionIdentity(ROOT_B, "c" * 64), retry=retry)
    reopened = TaskStore(tmp_path / "state")
    assert lookup(reopened, retry).task_id == "agt_alpha"
    assert lookup(reopened, retry, core="beta").task_id == "agt_beta"
    assert lookup(reopened, retry, alias="other").task_id == "agt_other"
    assert (
        lookup(reopened, retry, identity=CoreExecutionIdentity(ROOT_B, "c" * 64)).task_id
        == "agt_root_b"
    )


def test_conflicting_submission_and_no_implicit_provenance(tmp_path: Path):
    store = TaskStore(tmp_path / "state")
    retry = key(int(time.time()))
    create(store, "agt_old", identity=None)
    create(store, "agt_new", retry=retry)
    assert (
        store.require_core_execution(
            "agt_new", core_id="alpha", workdir_alias="repo", root_digest=ROOT_A
        )
        == IDENTITY
    )
    for task_id, core, alias, root in (
        ("agt_old", "alpha", "repo", ROOT_A),
        ("agt_new", "beta", "repo", ROOT_A),
        ("agt_new", "alpha", "other", ROOT_A),
        ("agt_new", "alpha", "repo", ROOT_B),
        ("agt_unknown", "alpha", "repo", ROOT_A),
    ):
        with pytest.raises(BridgeError) as exc:
            store.require_core_execution(
                task_id, core_id=core, workdir_alias=alias, root_digest=root
            )
        assert exc.value.code == "CORE_TASK_NOT_FOUND"
        assert exc.value.message == "Core task is not available"
    for identity, fingerprint in (
        (IDENTITY, "0" * 64),
        (CoreExecutionIdentity(ROOT_A, "0" * 64), FINGERPRINT),
    ):
        with pytest.raises(BridgeError) as exc:
            lookup(store, retry, identity=identity, fingerprint=fingerprint)
        assert exc.value.code == "AGENT_IDEMPOTENCY_CONFLICT"
    with pytest.raises(BridgeError) as exc:
        create(store, "agt_duplicate", retry=retry)
    assert exc.value.code == "AGENT_IDEMPOTENCY_CONFLICT"
    with pytest.raises(BridgeError):
        store.get_task("agt_duplicate")
    assert lookup(store, retry).task_id == "agt_new"


def test_concurrent_retry_claim_has_one_winner(tmp_path: Path):
    store = TaskStore(tmp_path / "state")
    retry = key(int(time.time()))

    def claim(i: int):
        try:
            return create(store, f"agt_{i}", retry=retry).task_id
        except BridgeError as exc:
            assert exc.code == "AGENT_IDEMPOTENCY_CONFLICT"
            return None

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(claim, range(8)))
    winners = [r for r in results if r is not None]
    assert len(winners) == 1
    assert lookup(store, retry).task_id == winners[0]
    with store._connect() as con:
        assert con.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 1
        assert con.execute("SELECT COUNT(*) FROM core_task_owners").fetchone()[0] == 1
        assert con.execute("SELECT COUNT(*) FROM core_task_execution").fetchone()[0] == 1


def test_failed_identity_insert_rolls_back_task_and_owner(tmp_path: Path):
    store = TaskStore(tmp_path / "state")
    retry = key(int(time.time()))
    with store._connect() as con:
        con.execute(
            "CREATE TRIGGER refuse_claim BEFORE INSERT ON core_task_execution "
            "BEGIN SELECT RAISE(ABORT, 'synthetic refusal'); END"
        )
    with pytest.raises(BridgeError):
        create(store, "agt_refused", retry=retry)
    assert lookup(store, retry) is None
    with store._connect() as con:
        for table in ("tasks", "core_task_owners", "core_task_execution"):
            assert con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0


def test_unexpired_claim_protects_task_and_expired_key_cannot_revive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    now = int(time.time())
    clock = SimpleNamespace(time=lambda: now)
    monkeypatch.setattr(store_module, "time", clock)
    store = TaskStore(tmp_path / "state")
    retry = key(now, 60)
    create(store, "agt_retained", retry=retry)
    store.transition_task("agt_retained", TaskStatus.STARTING)
    store.transition_task("agt_retained", TaskStatus.RUNNING)
    store.transition_task("agt_retained", TaskStatus.SUCCEEDED, final_response="done")
    cutoff = utc_after(3600)
    assert store.list_terminal_before(cutoff) == []
    assert store.delete_tasks(["agt_retained"]) == 0
    assert lookup(store, retry).status == "succeeded"
    # A shorter retention horizon cannot invalidate an already admitted claim.
    clock.time = lambda: now + 61
    assert [task.task_id for task in store.list_terminal_before(cutoff)] == ["agt_retained"]
    assert store.delete_tasks(["agt_retained"]) == 1
    with pytest.raises(BridgeError) as exc:
        lookup(store, retry)
    assert exc.value.code == "AGENT_IDEMPOTENCY_EXPIRED"
    with pytest.raises(BridgeError) as exc:
        create(store, "agt_replayed", retry=retry)
    assert exc.value.code == "AGENT_IDEMPOTENCY_EXPIRED"
    with store._connect() as con:
        assert con.execute("SELECT COUNT(*) FROM core_task_execution").fetchone()[0] == 0


def test_invalid_binding_fails_closed(tmp_path: Path):
    store = TaskStore(tmp_path / "state")
    retry = key(int(time.time()))
    for args in (
        {"core": None, "retry": retry},
        {"identity": None, "retry": retry},
        {"legacy_key": retry, "retry": retry},
        {"fingerprint": "not-a-digest", "retry": retry},
    ):
        with pytest.raises(BridgeError):
            create(store, "agt_invalid", **args)
    with pytest.raises(BridgeError):
        CoreExecutionIdentity("alias-only", "c" * 64)
    assert lookup(store, retry) is None
