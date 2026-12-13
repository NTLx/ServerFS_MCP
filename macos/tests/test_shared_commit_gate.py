from pathlib import Path

import pytest

from serverfs_mcp.managed_activation import (
    ActivationError,
    ActivationFailed,
    ActivationRecord,
    SharedCommitRecord,
    apply_activation,
    apply_shared_activation,
    ensure_shared_commit_required,
    hold_activation,
    owner_generation_revision,
    read_record,
    read_shared_commit,
    read_shared_probe_token,
    require_shared_commit_admission,
    require_shared_owner_commit_admission,
    require_shared_probe_admission,
    write_shared_commit,
    write_shared_probe_token,
)

OWNER_GENERATION = "1" * 32
OWNER_REVISION = owner_generation_revision(OWNER_GENERATION)
CORE_REVISIONS = {"alpha": "2" * 64, "beta": "3" * 64}


def _write(directory, phase, revision, transaction):
    with hold_activation(directory) as publish:
        publish(ActivationRecord(phase, revision, transaction))


def _topology(tmp_path: Path):
    root = tmp_path.resolve() / "topology"
    root.mkdir(mode=0o700)
    dirs = {}
    for name in ("owner", "alpha", "beta"):
        path = root / name
        path.mkdir(mode=0o700)
        dirs[name] = path
    return dirs


@pytest.mark.parametrize("kind", ["commit", "probe"])
def test_initial_shared_marker_does_not_replace_racing_file(tmp_path, monkeypatch, kind):
    import os

    from serverfs_mcp import managed_activation as module

    dirs = _topology(tmp_path)
    original_link = module.os.link
    raced = b"unexpected concurrent Shared marker"
    target_name = module.SHARED_COMMIT_NAME if kind == "commit" else module.SHARED_PROBE_NAME

    def race_link(src, dst, *, src_dir_fd=None, dst_dir_fd=None, follow_symlinks=True):
        if dst == target_name:
            fd = os.open(
                dst,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
                dir_fd=dst_dir_fd,
            )
            try:
                os.write(fd, raced)
            finally:
                os.close(fd)
        return original_link(
            src,
            dst,
            src_dir_fd=src_dir_fd,
            dst_dir_fd=dst_dir_fd,
            follow_symlinks=follow_symlinks,
        )

    monkeypatch.setattr(module.os, "link", race_link)
    with pytest.raises(FileExistsError):
        if kind == "commit":
            module.write_shared_commit(
                dirs["owner"],
                SharedCommitRecord("committed", OWNER_REVISION, ("alpha", "beta"), "a" * 32),
            )
        else:
            module.write_shared_probe_token(dirs["owner"], "b" * 32)

    assert (dirs["owner"] / target_name).read_bytes() == raced
    assert not list(dirs["owner"].glob(".shared-*"))


def test_legacy_gate_and_one_way_requirement_sentinel(tmp_path):
    dirs = _topology(tmp_path)
    _write(dirs["owner"], "applied", OWNER_REVISION, "a" * 32)
    _write(dirs["alpha"], "applied", CORE_REVISIONS["alpha"], "b" * 32)
    assert (
        require_shared_commit_admission(
            dirs["owner"],
            dirs["owner"],
            dirs["alpha"],
            "alpha",
            OWNER_REVISION,
            CORE_REVISIONS["alpha"],
        )
        is None
    )

    ensure_shared_commit_required(dirs["owner"])
    with pytest.raises(ActivationError):
        require_shared_commit_admission(
            dirs["owner"],
            dirs["owner"],
            dirs["alpha"],
            "alpha",
            OWNER_REVISION,
            CORE_REVISIONS["alpha"],
        )


def test_committed_marker_checks_full_topology_and_local_journal(tmp_path):
    dirs = _topology(tmp_path)
    transaction = "a" * 32
    _write(dirs["owner"], "applied", OWNER_REVISION, transaction)
    _write(dirs["alpha"], "applied", CORE_REVISIONS["alpha"], "b" * 32)
    _write(dirs["beta"], "applied", CORE_REVISIONS["beta"], "c" * 32)
    ensure_shared_commit_required(dirs["owner"])
    marker = SharedCommitRecord("committed", OWNER_REVISION, ("alpha", "beta"), transaction)
    write_shared_commit(dirs["owner"], marker)
    assert read_shared_commit(dirs["owner"]) == marker
    assert (
        require_shared_owner_commit_admission(dirs["owner"], dirs["owner"], OWNER_REVISION)
        == marker
    )
    assert (
        require_shared_commit_admission(
            dirs["owner"],
            dirs["owner"],
            dirs["alpha"],
            "alpha",
            OWNER_REVISION,
            CORE_REVISIONS["alpha"],
        )
        == marker
    )
    with pytest.raises(ActivationError):
        require_shared_commit_admission(
            dirs["owner"],
            dirs["owner"],
            dirs["alpha"],
            "removed",
            OWNER_REVISION,
            CORE_REVISIONS["alpha"],
        )


@pytest.mark.parametrize("committed", [False, True])
def test_independent_core_activation_preserves_owner_and_peer(tmp_path, committed):
    dirs = _topology(tmp_path)
    owner_tx = "a" * 32
    _write(dirs["owner"], "applied", OWNER_REVISION, owner_tx)
    for name, revision in CORE_REVISIONS.items():
        _write(dirs[name], "applied", revision, owner_tx)
    if committed:
        ensure_shared_commit_required(dirs["owner"])
        write_shared_commit(
            dirs["owner"],
            SharedCommitRecord("committed", OWNER_REVISION, ("alpha", "beta"), owner_tx),
        )
    owner_before = (dirs["owner"] / "activation.json").read_bytes()
    peer_before = (dirs["beta"] / "activation.json").read_bytes()
    new_revision = "4" * 64
    observed = []

    def verify(revision):
        transaction, token = read_shared_probe_token(dirs["alpha"])
        assert transaction != owner_tx
        require_shared_probe_admission(
            dirs["owner"],
            dirs["owner"],
            dirs["alpha"],
            "alpha",
            OWNER_REVISION,
            revision,
            token,
        )
        with pytest.raises(ActivationError):
            require_shared_commit_admission(
                dirs["owner"],
                dirs["owner"],
                dirs["alpha"],
                "alpha",
                OWNER_REVISION,
                revision,
            )
        with pytest.raises(ActivationError):
            require_shared_probe_admission(
                dirs["owner"],
                dirs["owner"],
                dirs["alpha"],
                "alpha",
                OWNER_REVISION,
                revision,
                "0" * 64,
            )
        require_shared_commit_admission(
            dirs["owner"],
            dirs["owner"],
            dirs["beta"],
            "beta",
            OWNER_REVISION,
            CORE_REVISIONS["beta"],
        )
        observed.append(token)
        return True

    result = apply_activation(
        dirs["alpha"],
        capture=lambda: "candidate",
        revision_of=lambda _: new_revision,
        stop=lambda: None,
        publish=lambda _: None,
        start=lambda: None,
        verify=verify,
        unchanged_owner_directory=dirs["owner"],
        shared_probe=True,
    )
    assert result.revision == new_revision
    assert observed
    assert (dirs["owner"] / "activation.json").read_bytes() == owner_before
    assert (dirs["beta"] / "activation.json").read_bytes() == peer_before
    require_shared_commit_admission(
        dirs["owner"],
        dirs["owner"],
        dirs["alpha"],
        "alpha",
        OWNER_REVISION,
        new_revision,
    )
    with pytest.raises(ActivationError):
        require_shared_probe_admission(
            dirs["owner"],
            dirs["owner"],
            dirs["alpha"],
            "alpha",
            OWNER_REVISION,
            new_revision,
            observed[0],
        )
    with pytest.raises(ActivationError):
        require_shared_commit_admission(
            dirs["owner"],
            dirs["owner"],
            dirs["alpha"],
            "alpha",
            OWNER_REVISION,
            CORE_REVISIONS["alpha"],
        )


def test_pending_probe_requires_token_and_live_admission_leases(tmp_path):
    dirs = _topology(tmp_path)
    transaction = "d" * 32
    ensure_shared_commit_required(dirs["owner"])
    token = write_shared_probe_token(dirs["owner"], transaction)
    with (
        hold_activation(dirs["owner"]) as owner_write,
        hold_activation(dirs["alpha"]) as core_write,
    ):
        owner_write(ActivationRecord("blocked", OWNER_REVISION, transaction))
        core_write(ActivationRecord("blocked", CORE_REVISIONS["alpha"], transaction))
        owner_write(ActivationRecord("authorized", OWNER_REVISION, transaction))
        core_write(ActivationRecord("authorized", CORE_REVISIONS["alpha"], transaction))
        write_shared_commit(
            dirs["owner"],
            SharedCommitRecord("pending", OWNER_REVISION, ("alpha", "beta"), transaction),
        )
        assert read_shared_probe_token(dirs["owner"]) == (transaction, token)
        require_shared_probe_admission(
            dirs["owner"],
            dirs["owner"],
            dirs["alpha"],
            "alpha",
            OWNER_REVISION,
            CORE_REVISIONS["alpha"],
            token,
        )
        with pytest.raises(ActivationError):
            require_shared_probe_admission(
                dirs["owner"],
                dirs["owner"],
                dirs["alpha"],
                "alpha",
                OWNER_REVISION,
                CORE_REVISIONS["alpha"],
                "0" * 64,
            )
        with pytest.raises(ActivationError):
            require_shared_commit_admission(
                dirs["owner"],
                dirs["owner"],
                dirs["alpha"],
                "alpha",
                OWNER_REVISION,
                CORE_REVISIONS["alpha"],
            )


def test_apply_shared_activation_commits_after_all_participants(tmp_path):
    dirs = _topology(tmp_path)
    probes = []

    def verify_core(core_id, revision):
        transaction, token = read_shared_probe_token(dirs["owner"])
        assert transaction == read_record(dirs[core_id]).transaction
        require_shared_probe_admission(
            dirs["owner"],
            dirs["owner"],
            dirs[core_id],
            core_id,
            OWNER_REVISION,
            revision,
            token,
        )
        probes.append(transaction)
        return True

    result = apply_shared_activation(
        {"alpha": dirs["alpha"], "beta": dirs["beta"]},
        dirs["owner"],
        capture=lambda: "frozen",
        revisions_of=lambda _: (CORE_REVISIONS, OWNER_REVISION),
        stop_core=lambda _: None,
        stop_owner=lambda: None,
        publish=lambda *_: None,
        start_owner=lambda: None,
        verify_owner=lambda _: True,
        start_core=lambda _: None,
        verify_core=verify_core,
    )
    marker = read_shared_commit(dirs["owner"])
    assert marker.phase == "committed"
    assert marker.core_ids == ("alpha", "beta")
    assert len(set(probes)) == 1
    assert result.keys() == {"alpha", "beta"}
    assert (
        require_shared_owner_commit_admission(dirs["owner"], dirs["owner"], OWNER_REVISION)
        == marker
    )
    for core_id, revision in CORE_REVISIONS.items():
        assert (
            require_shared_commit_admission(
                dirs["owner"],
                dirs["owner"],
                dirs[core_id],
                core_id,
                OWNER_REVISION,
                revision,
            )
            == marker
        )


def test_failed_shared_activation_keeps_every_member_refused(tmp_path):
    dirs = _topology(tmp_path)

    def fail_publish(*_):
        raise OSError("synthetic publication failure")

    with pytest.raises(ActivationFailed):
        apply_shared_activation(
            {"alpha": dirs["alpha"], "beta": dirs["beta"]},
            dirs["owner"],
            capture=lambda: "frozen",
            revisions_of=lambda _: (CORE_REVISIONS, OWNER_REVISION),
            stop_core=lambda _: None,
            stop_owner=lambda: None,
            publish=fail_publish,
            start_owner=lambda: None,
            verify_owner=lambda _: True,
            start_core=lambda _: None,
            verify_core=lambda *_: True,
        )
    assert read_shared_commit(dirs["owner"]).phase == "failed"
    for core_id, revision in CORE_REVISIONS.items():
        with pytest.raises(ActivationError):
            require_shared_commit_admission(
                dirs["owner"],
                dirs["owner"],
                dirs[core_id],
                core_id,
                OWNER_REVISION,
                revision,
            )
