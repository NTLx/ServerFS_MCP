"""Startup invalidation is not an authorization or stop-proof mechanism."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest

from serverfs_agent_bridge import linux_managed_start_fence as fence
from serverfs_agent_bridge import main as bridge_main
from serverfs_agent_bridge.managed_owner_gate import generation_revision, owner_admission


@pytest.fixture
def state(tmp_path):
    directory = tmp_path.resolve() / "state"
    directory.mkdir(mode=0o700)
    return directory


def _advance(state):
    with fence.hold_start_fence(state, initialize=True) as parent:
        fence.advance_start_generation(parent)
        return fence.read_start_generation(parent)


def _receipt(state, record):
    path = state / fence.RECEIPT
    path.write_text(json.dumps({"start": record}), encoding="ascii")
    path.chmod(0o600)
    return path


def _config(state, generation="a" * 32):
    return SimpleNamespace(
        state_dir=state,
        managed_generation=generation,
        protocol_mode="v2",
        socket_path=state / "socket",
    )


def _journal(state, generation, phase):
    path = state / "activation.json"
    path.write_text(
        json.dumps(
            {
                "schema": 1,
                "phase": phase,
                "revision": generation_revision(generation),
                "transaction": "b" * 32,
            }
        ),
        encoding="ascii",
    )
    path.chmod(0o600)


def test_start_generation_is_bound_to_process_and_never_reused(state):
    first = _advance(state)
    receipt = _receipt(state, first)
    proof = state / fence.OWNER_STOP_PROOF
    proof.write_text(json.dumps({"start": first}), encoding="ascii")
    proof.chmod(0o600)
    inode = (state / fence.LOCK).stat().st_ino
    second = _advance(state)
    assert first["token"] != second["token"]
    assert first["pid"] == second["pid"] == os.getpid()
    assert first["start_ticks"] == second["start_ticks"]
    assert first["boot_id"] == second["boot_id"]
    assert not receipt.exists()
    assert not proof.exists()
    assert (state / fence.LOCK).stat().st_ino == inode
    assert (state / fence.GENERATION).stat().st_mode & 0o777 == 0o600


def test_read_only_admission_does_not_consume_receipt(state):
    generation = "a" * 32
    _journal(state, generation, "applied")
    previous = _advance(state)
    receipt = _receipt(state, previous)
    original = receipt.read_bytes()
    assert owner_admission(state, generation)()
    assert receipt.read_bytes() == original
    with fence.hold_start_fence(state) as parent:
        assert fence.read_start_generation(parent) == previous


@pytest.mark.parametrize("phase", ["blocked", "failed", "authorized", "applied"])
def test_real_startup_gate_invalidates_before_admission(state, phase):
    config = _config(state)
    _journal(state, config.managed_generation, phase)
    previous = _advance(state)
    receipt = _receipt(state, previous)
    if phase == "applied":
        with bridge_main._startup_owner_admission(config) as current:
            assert current()
            with pytest.raises(ValueError, match="owner start fence busy"):
                with fence.hold_start_fence(state):
                    pytest.fail("live managed execution fence was acquired")
    else:
        with (
            pytest.raises(ValueError, match="owner activation"),
            bridge_main._startup_owner_admission(config),
        ):
            pytest.fail("unauthorized execution reached the body")
    assert not receipt.exists()
    with fence.hold_start_fence(state) as parent:
        assert fence.read_start_generation(parent)["token"] != previous["token"]


def test_independent_process_refuses_held_fence(state):
    previous = _advance(state)
    receipt = _receipt(state, previous)
    script = """
import sys
from pathlib import Path
from serverfs_agent_bridge.linux_managed_start_fence import (
    hold_start_fence, advance_start_generation,
)
try:
    with hold_start_fence(Path(sys.argv[1]), initialize=True) as parent:
        advance_start_generation(parent)
except ValueError as exc:
    assert str(exc) == "owner start fence busy"
    raise SystemExit(3)
"""
    with fence.hold_start_fence(state) as parent:
        result = subprocess.run(
            [sys.executable, "-B", "-c", script, str(state)],
            capture_output=True,
            timeout=10,
            check=False,
        )
        assert result.returncode == 3, result.stderr
        assert fence.read_start_generation(parent) == previous
        assert receipt.exists()


@pytest.mark.parametrize(
    "artifact", [fence.LOCK, fence.GENERATION, fence.RECEIPT, fence.OWNER_STOP_PROOF]
)
def test_symlink_refused_without_modifying_target(state, artifact):
    if artifact != fence.LOCK:
        _advance(state)
    target = state / "target"
    target.write_bytes(b"unchanged")
    target.chmod(0o600)
    path = state / artifact
    path.unlink(missing_ok=True)
    path.symlink_to(target)
    with pytest.raises((OSError, ValueError)):
        _advance(state)
    assert target.read_bytes() == b"unchanged"
    assert path.is_symlink()


def test_lost_lock_cannot_be_recreated_with_existing_generation(state):
    previous = _advance(state)
    receipt = _receipt(state, previous)
    proof = state / fence.OWNER_STOP_PROOF
    proof.write_text(json.dumps({"start": previous}), encoding="ascii")
    proof.chmod(0o600)
    (state / fence.LOCK).unlink()
    with pytest.raises(ValueError, match="fence missing"):
        _advance(state)
    assert not (state / fence.LOCK).exists()
    assert receipt.exists()
    assert proof.exists()


def test_partial_publication_refuses_real_startup_before_admission(state, monkeypatch):
    config = _config(state)
    _journal(state, config.managed_generation, "applied")
    previous = _advance(state)
    receipt = _receipt(state, previous)
    unlink = os.unlink

    def fail_receipt_unlink(path, *args, **kwargs):
        if path == fence.RECEIPT:
            raise OSError("injected invalidation failure")
        return unlink(path, *args, **kwargs)

    def forbid_admission(*args, **kwargs):
        pytest.fail("startup reached admission after failed invalidation")

    monkeypatch.setattr(fence.os, "unlink", fail_receipt_unlink)
    monkeypatch.setattr(bridge_main, "owner_admission", forbid_admission)
    with (
        pytest.raises(ValueError, match="owner activation start fence"),
        bridge_main._startup_owner_admission(config),
    ):
        pytest.fail("failed invalidation admitted execution")
    with fence.hold_start_fence(state) as parent:
        assert fence.read_start_generation(parent)["token"] != previous["token"]
    assert json.loads(receipt.read_text())["start"] == previous


def test_legacy_startup_is_read_only(state):
    config = _config(state, None)
    with bridge_main._startup_owner_admission(config) as current:
        assert current is None
    assert list(state.iterdir()) == []


@pytest.mark.parametrize(
    "marker",
    (fence.LOCK, fence.GENERATION, fence.RECEIPT, fence.OWNER_STOP_PROOF),
)
def test_legacy_admission_refuses_managed_start_fence_artifacts(state, marker):
    path = state / marker
    path.write_bytes(b"")
    path.chmod(0o600)
    with pytest.raises(ValueError, match="requires a generation"):
        owner_admission(state, None)
    assert path.is_file()


def test_serve_holds_fence_until_execution_finishes(state, monkeypatch):
    config = _config(state)
    config.lease_key = "alias"
    config.policies = SimpleNamespace(_by_alias={})
    _journal(state, config.managed_generation, "applied")

    async def exercise():
        entered = asyncio.Event()
        release = asyncio.Event()
        calls = 0

        async def admitted(*args, **kwargs):
            nonlocal calls
            calls += 1
            entered.set()
            await release.wait()

        monkeypatch.setattr(bridge_main, "_serve_admitted", admitted)
        task = asyncio.create_task(bridge_main._serve(config))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            marker = (state / fence.GENERATION).read_bytes()
            with pytest.raises(ValueError, match="owner activation start fence"):
                await bridge_main._serve(config)
            assert calls == 1
            assert (state / fence.GENERATION).read_bytes() == marker
            assert owner_admission(state, config.managed_generation)()
        finally:
            release.set()
            await asyncio.wait_for(task, 2)

        # Once the live execution has finished, a new start can advance.
        await bridge_main._serve(config)
        assert calls == 2
        assert (state / fence.GENERATION).read_bytes() != marker

    asyncio.run(exercise())


def test_serve_refuses_before_task_store_or_provider_initialization(state, monkeypatch):
    config = _config(state)
    config.lease_key = "alias"
    config.policies = SimpleNamespace(_by_alias={})
    _journal(state, config.managed_generation, "failed")
    previous = _advance(state)
    receipt = _receipt(state, previous)

    def forbid_store(*args, **kwargs):
        pytest.fail("TaskStore opened despite failed owner journal")

    monkeypatch.setattr(bridge_main, "TaskStore", forbid_store)
    with pytest.raises(ValueError, match="owner activation"):
        asyncio.run(bridge_main._serve(config))
    assert not receipt.exists()


@pytest.mark.parametrize(
    ("crash_point", "exit_code", "generation_advanced", "remaining_markers"),
    [
        ("before-generation-replace", 91, False, {fence.RECEIPT, fence.OWNER_STOP_PROOF}),
        ("after-generation-replace", 92, True, {fence.RECEIPT, fence.OWNER_STOP_PROOF}),
        ("after-receipt-unlink", 93, True, {fence.OWNER_STOP_PROOF}),
        ("after-proof-unlink-before-fsync", 94, True, set()),
    ],
)
def test_process_crash_during_start_fence_invalidation_never_reuses_stop_proof(
    state, crash_point, exit_code, generation_advanced, remaining_markers
):
    initial = _advance(state)
    _receipt(state, initial)
    proof = state / fence.OWNER_STOP_PROOF
    proof.write_text(json.dumps({"start": initial}), encoding="ascii")
    proof.chmod(0o600)
    config = _config(state)
    _journal(state, config.managed_generation, "applied")

    script = r"""
import os
import sys
from pathlib import Path
from serverfs_agent_bridge import linux_managed_start_fence as fence

state = Path(sys.argv[1])
point = sys.argv[2]
exit_code = int(sys.argv[3])
with fence.hold_start_fence(state) as parent:
    original_replace = os.replace
    original_unlink = os.unlink

    def replace(source, destination, *args, **kwargs):
        if point == "before-generation-replace" and destination == fence.GENERATION:
            os._exit(exit_code)
        result = original_replace(source, destination, *args, **kwargs)
        if point == "after-generation-replace" and destination == fence.GENERATION:
            os._exit(exit_code)
        return result

    def unlink(path, *args, **kwargs):
        result = original_unlink(path, *args, **kwargs)
        if (
            (point == "after-receipt-unlink" and path == fence.RECEIPT)
            or (point == "after-proof-unlink-before-fsync" and path == fence.OWNER_STOP_PROOF)
        ):
            os._exit(exit_code)
        return result

    os.replace = replace
    os.unlink = unlink
    fence.advance_start_generation(parent)

raise SystemExit(99)
"""
    result = subprocess.run(
        [sys.executable, "-B", "-c", script, str(state), crash_point, str(exit_code)],
        capture_output=True,
        timeout=10,
        check=False,
        close_fds=True,
    )
    assert result.returncode == exit_code, result.stderr.decode(errors="replace")

    with fence.hold_start_fence(state) as parent:
        observed = fence.read_start_generation(parent)
    assert (observed["token"] != initial["token"]) is generation_advanced
    assert {
        name for name in (fence.RECEIPT, fence.OWNER_STOP_PROOF) if (state / name).exists()
    } == remaining_markers

    # The next real startup entry must advance again and invalidate every
    # partially published or stale stop artifact before admission.
    with bridge_main._startup_owner_admission(config) as current:
        assert current()
    assert not (state / fence.RECEIPT).exists()
    assert not (state / fence.OWNER_STOP_PROOF).exists()
    with fence.hold_start_fence(state) as parent:
        recovered = fence.read_start_generation(parent)
    assert recovered["token"] != observed["token"]
