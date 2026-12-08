from __future__ import annotations

import json
import os

import pytest

from serverfs_agent_bridge.managed_owner_gate import generation_revision, owner_admission


def _private_file(path, raw):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())


def _record(directory, phase, owner_revision, core_ids, transaction):
    raw = json.dumps(
        {
            "schema": 1,
            "phase": phase,
            "owner_revision": owner_revision,
            "core_ids": core_ids,
            "transaction": transaction,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    path = directory / "shared-commit.json"
    if path.exists():
        path.unlink()
    _private_file(path, raw)


def test_legacy_startup_before_runtime_directory_creation(tmp_path):
    owner = tmp_path / "owner"
    marker = tmp_path / "bridge-run"
    assert owner_admission(owner, None, shared_commit_directory=marker) is None
    marker.mkdir(mode=0o755)
    assert owner_admission(owner, None, shared_commit_directory=marker) is None
    for name in ("shared-commit.required", "shared-commit.json", "shared-probe.json"):
        path = marker / name
        path.write_bytes(b"invalid")
        with pytest.raises(ValueError, match="requires a generation"):
            owner_admission(owner, None, shared_commit_directory=marker)
        path.unlink()


def test_shared_commit_marker_fences_owner_bridge_admission(tmp_path):
    owner = tmp_path / "owner"
    marker = tmp_path / "bridge-run"
    owner.mkdir(mode=0o700)
    marker.mkdir(mode=0o700)
    generation = "1" * 32
    revision = generation_revision(generation)
    transaction = "2" * 32
    _private_file(
        owner / "activation.json",
        json.dumps(
            {
                "schema": 1,
                "phase": "applied",
                "revision": revision,
                "transaction": transaction,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode(),
    )

    # v0.27 Shared deployments remain compatible until the one-way marker exists.
    current = owner_admission(owner, generation, shared_commit_directory=marker)
    assert current is not None and current()
    # Native protocol startup changes an explicitly grouped socket parent
    # to 0750. This is not a change to owner-only artifact permissions.
    marker.chmod(0o750)
    assert current()
    marker.chmod(0o770)
    assert not current()
    marker.chmod(0o750)
    assert current()

    _private_file(marker / "shared-commit.required", b"1")
    _record(marker, "pending", revision, ["alpha"], transaction)
    with pytest.raises(ValueError, match="owner activation"):
        owner_admission(owner, generation, shared_commit_directory=marker)

    _record(marker, "committed", revision, ["alpha"], transaction)
    current = owner_admission(owner, generation, shared_commit_directory=marker)
    assert current is not None and current()

    # The already-loaded verifier must observe the pending fence on each signed RPC.
    _record(marker, "pending", revision, ["alpha"], "3" * 32)
    assert not current()

    _record(marker, "committed", revision, ["alpha"], "3" * 32)
    assert not current()

    (marker / "shared-commit.json").unlink()
    assert not current()


def test_shared_commit_marker_without_sentinel_fails_closed(tmp_path):
    owner = tmp_path / "owner"
    marker = tmp_path / "bridge-run"
    owner.mkdir(mode=0o700)
    marker.mkdir(mode=0o700)
    generation = "4" * 32
    revision = generation_revision(generation)
    transaction = "5" * 32
    _private_file(
        owner / "activation.json",
        json.dumps(
            {
                "schema": 1,
                "phase": "applied",
                "revision": revision,
                "transaction": transaction,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode(),
    )
    _record(marker, "committed", revision, ["alpha"], transaction)
    with pytest.raises(ValueError, match="owner activation"):
        owner_admission(owner, generation, shared_commit_directory=marker)


def test_pending_shared_commit_allows_only_bound_readiness_probe(tmp_path):
    import fcntl

    owner = tmp_path / "owner"
    marker = tmp_path / "bridge-run"
    owner.mkdir(mode=0o700)
    marker.mkdir(mode=0o700)
    generation = "6" * 32
    revision = generation_revision(generation)
    transaction = "7" * 32
    token = "8" * 64

    _private_file(
        owner / "activation.json",
        json.dumps(
            {
                "schema": 1,
                "phase": "authorized",
                "revision": revision,
                "transaction": transaction,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode(),
    )
    lock_fd = os.open(owner / "admission.lock", os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _private_file(marker / "shared-commit.required", b"1")
        _record(marker, "pending", revision, ["alpha"], transaction)
        _private_file(
            marker / "shared-probe.json",
            json.dumps(
                {"schema": 1, "transaction": transaction, "token": token},
                sort_keys=True,
                separators=(",", ":"),
            ).encode(),
        )

        current = owner_admission(owner, generation, shared_commit_directory=marker)
        assert current is not None
        assert current(allow_pending=True)
        assert not current()
        assert current(probe=("alpha", token))
        assert not current(probe=("beta", token))
        assert not current(probe=("alpha", "0" * 64))

        activation = owner / "activation.json"
        activation.unlink()
        _private_file(
            activation,
            json.dumps(
                {
                    "schema": 1,
                    "phase": "applied",
                    "revision": revision,
                    "transaction": transaction,
                },
                sort_keys=True,
                separators=(",", ":"),
            ).encode(),
        )
        _record(marker, "committed", revision, ["alpha"], transaction)
        assert current()
        assert not current(probe=("alpha", token))
    finally:
        os.close(lock_fd)
