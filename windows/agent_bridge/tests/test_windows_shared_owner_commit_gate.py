from __future__ import annotations

import json
import os
import sys

import pytest

from serverfs_agent_bridge import private_state
from serverfs_agent_bridge.managed_owner_gate import generation_revision, owner_admission
from serverfs_agent_bridge.windows_security import current_user_sid

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="native Windows Shared owner gate")


def _write_private(path, raw, sid):
    assert sid == current_user_sid()
    assert not path.exists()
    private_state.ensure_private_file(
        path, mode=0o600, not_regular="invalid Shared commit artifact"
    )
    with path.open("wb") as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())


def _marker(path, phase, revision, transaction, sid):
    raw = json.dumps(
        {
            "schema": 1,
            "phase": phase,
            "owner_revision": revision,
            "core_ids": ["alpha"],
            "transaction": transaction,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    target = path / "shared-commit.json"
    if target.exists():
        target.write_bytes(raw)
    else:
        _write_private(target, raw, sid)


def test_shared_commit_marker_fences_owner_bridge_admission(tmp_path):
    sid = current_user_sid()
    state = tmp_path.resolve() / "state"
    private_state.ensure_private_directory(
        state,
        mode=0o700,
        messages=private_state.DirectoryMessages("not directory", "not owner", "not private"),
    )
    generation = "1" * 32
    revision = generation_revision(generation)
    transaction = "2" * 32
    activation = json.dumps(
        {
            "schema": 1,
            "phase": "applied",
            "revision": revision,
            "transaction": transaction,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    _write_private(state / "activation.json", activation, sid)

    # No Shared fence means a v0.27 Shared owner retains legacy admission.
    current = owner_admission(state, generation, shared_commit_directory=state)
    assert current is not None and current()

    _write_private(state / "shared-commit.required", b"1", sid)
    _marker(state, "pending", revision, transaction, sid)
    with pytest.raises(ValueError, match="owner activation"):
        owner_admission(state, generation, shared_commit_directory=state)

    _marker(state, "committed", revision, transaction, sid)
    current = owner_admission(state, generation, shared_commit_directory=state)
    assert current is not None and current()

    _marker(state, "pending", revision, "3" * 32, sid)
    assert not current()
    _marker(state, "committed", revision, "3" * 32, sid)
    assert not current()

    (state / "shared-commit.json").unlink()
    assert not current()


def test_shared_commit_marker_without_sentinel_fails_closed(tmp_path):
    sid = current_user_sid()
    state = tmp_path.resolve() / "state"
    private_state.ensure_private_directory(
        state,
        mode=0o700,
        messages=private_state.DirectoryMessages("not directory", "not owner", "not private"),
    )
    generation = "4" * 32
    revision = generation_revision(generation)
    transaction = "5" * 32
    activation = json.dumps(
        {
            "schema": 1,
            "phase": "applied",
            "revision": revision,
            "transaction": transaction,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    _write_private(state / "activation.json", activation, sid)
    _marker(state, "committed", revision, transaction, sid)
    with pytest.raises(ValueError, match="owner activation"):
        owner_admission(state, generation, shared_commit_directory=state)
