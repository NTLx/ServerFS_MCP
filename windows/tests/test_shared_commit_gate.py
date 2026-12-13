from __future__ import annotations

from contextlib import ExitStack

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
    read_shared_commit,
    read_shared_probe_token,
    require_shared_commit_admission,
    require_shared_owner_commit_admission,
    require_shared_probe_admission,
    write_shared_commit,
    write_shared_probe_token,
)
from serverfs_mcp.native_endpoint import current_user_sid
from serverfs_mcp.windows_private_artifacts import protect_new_file

OWNER_GENERATION = "1" * 32
OWNER_REVISION = owner_generation_revision(OWNER_GENERATION)
CORE_REVISIONS = {"alpha": "2" * 64, "beta": "3" * 64}


def _topology(tmp_path):
    root = tmp_path.resolve() / "topology"
    root.mkdir(mode=0o700)
    sid = current_user_sid()
    dirs = {}
    for name in ("owner", "alpha", "beta"):
        path = root / name
        path.mkdir(mode=0o700)
        protect_new_file(path, sid)
        dirs[name] = path
    return dirs, {"sid": sid}


def _write(directory, phase, revision, transaction, options):
    with hold_activation(directory, **options) as publish:
        publish(ActivationRecord(phase, revision, transaction))


def test_legacy_gate_and_one_way_requirement_sentinel(tmp_path):
    dirs, options = _topology(tmp_path)
    _write(dirs["owner"], "applied", OWNER_REVISION, "a" * 32, options)
    _write(dirs["alpha"], "applied", CORE_REVISIONS["alpha"], "b" * 32, options)
    assert (
        require_shared_commit_admission(
            dirs["owner"],
            dirs["owner"],
            dirs["alpha"],
            "alpha",
            OWNER_REVISION,
            CORE_REVISIONS["alpha"],
            **options,
        )
        is None
    )

    ensure_shared_commit_required(dirs["owner"], **options)
    with pytest.raises(ActivationError):
        require_shared_commit_admission(
            dirs["owner"],
            dirs["owner"],
            dirs["alpha"],
            "alpha",
            OWNER_REVISION,
            CORE_REVISIONS["alpha"],
            **options,
        )


def test_shared_commit_required_does_not_replace_racing_sentinel(tmp_path, monkeypatch):
    from serverfs_mcp import managed_activation as module

    dirs, options = _topology(tmp_path)
    target = dirs["owner"] / "shared-commit.required"
    original = module._write_through
    raced = b"1"

    def race(source, destination, *, replace_existing=True):
        assert replace_existing is False
        destination.write_bytes(raced)
        protect_new_file(destination, options["sid"])
        return original(source, destination, replace_existing=replace_existing)

    monkeypatch.setattr(module, "_write_through", race)
    assert ensure_shared_commit_required(dirs["owner"], **options) is False
    assert target.read_bytes() == raced


@pytest.mark.parametrize("kind", ["commit", "probe"])
def test_initial_shared_marker_does_not_replace_racing_file(tmp_path, monkeypatch, kind):
    from serverfs_mcp import managed_activation as module

    dirs, options = _topology(tmp_path)
    original = module._write_through
    raced = b"unexpected concurrent Shared marker"
    target_name = module.SHARED_COMMIT_NAME if kind == "commit" else module.SHARED_PROBE_NAME

    def race(source, destination, *, replace_existing=True):
        assert replace_existing is False
        destination.write_bytes(raced)
        protect_new_file(destination, options["sid"])
        return original(source, destination, replace_existing=replace_existing)

    monkeypatch.setattr(module, "_write_through", race)
    with pytest.raises(FileExistsError):
        if kind == "commit":
            module.write_shared_commit(
                dirs["owner"],
                SharedCommitRecord("committed", OWNER_REVISION, ("alpha", "beta"), "a" * 32),
                **options,
            )
        else:
            module.write_shared_probe_token(dirs["owner"], "b" * 32, **options)

    assert (dirs["owner"] / target_name).read_bytes() == raced
    assert not list(dirs["owner"].glob(".shared-*"))


def test_committed_marker_checks_full_topology_and_local_journal(tmp_path):
    dirs, options = _topology(tmp_path)
    transaction = "a" * 32
    _write(dirs["owner"], "applied", OWNER_REVISION, transaction, options)
    _write(dirs["alpha"], "applied", CORE_REVISIONS["alpha"], transaction, options)
    _write(dirs["beta"], "applied", CORE_REVISIONS["beta"], transaction, options)
    ensure_shared_commit_required(dirs["owner"], **options)
    marker = SharedCommitRecord("committed", OWNER_REVISION, ("alpha", "beta"), transaction)
    write_shared_commit(dirs["owner"], marker, **options)
    assert read_shared_commit(dirs["owner"], **options) == marker
    assert (
        require_shared_owner_commit_admission(
            dirs["owner"], dirs["owner"], OWNER_REVISION, **options
        )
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
            **options,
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
            **options,
        )


@pytest.mark.parametrize("committed", [False, True])
def test_independent_core_activation_preserves_owner_and_peer(tmp_path, committed):
    dirs, options = _topology(tmp_path)
    owner_tx = "a" * 32
    _write(dirs["owner"], "applied", OWNER_REVISION, owner_tx, options)
    for name, revision in CORE_REVISIONS.items():
        _write(dirs[name], "applied", revision, owner_tx, options)
    if committed:
        ensure_shared_commit_required(dirs["owner"], **options)
        write_shared_commit(
            dirs["owner"],
            SharedCommitRecord("committed", OWNER_REVISION, ("alpha", "beta"), owner_tx),
            **options,
        )
    owner_before = (dirs["owner"] / "activation.json").read_bytes()
    peer_before = (dirs["beta"] / "activation.json").read_bytes()
    new_revision = "4" * 64
    observed = []

    def verify(revision):
        transaction, token = read_shared_probe_token(dirs["alpha"], **options)
        assert transaction != owner_tx
        require_shared_probe_admission(
            dirs["owner"],
            dirs["owner"],
            dirs["alpha"],
            "alpha",
            OWNER_REVISION,
            revision,
            token,
            **options,
        )
        with pytest.raises(ActivationError):
            require_shared_commit_admission(
                dirs["owner"],
                dirs["owner"],
                dirs["alpha"],
                "alpha",
                OWNER_REVISION,
                revision,
                **options,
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
                **options,
            )
        require_shared_commit_admission(
            dirs["owner"],
            dirs["owner"],
            dirs["beta"],
            "beta",
            OWNER_REVISION,
            CORE_REVISIONS["beta"],
            **options,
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
        **options,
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
        **options,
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
            **options,
        )
    with pytest.raises(ActivationError):
        require_shared_commit_admission(
            dirs["owner"],
            dirs["owner"],
            dirs["alpha"],
            "alpha",
            OWNER_REVISION,
            CORE_REVISIONS["alpha"],
            **options,
        )


def test_pending_probe_requires_token_and_live_admission_leases(tmp_path):
    dirs, options = _topology(tmp_path)
    transaction = "d" * 32
    ensure_shared_commit_required(dirs["owner"], **options)
    token = write_shared_probe_token(dirs["owner"], transaction, **options)
    with ExitStack() as stack:
        writers = {
            name: stack.enter_context(hold_activation(dirs[name], **options))
            for name in ("owner", "alpha")
        }
        writers["owner"](ActivationRecord("blocked", OWNER_REVISION, transaction))
        writers["alpha"](ActivationRecord("blocked", CORE_REVISIONS["alpha"], transaction))
        writers["owner"](ActivationRecord("authorized", OWNER_REVISION, transaction))
        writers["alpha"](ActivationRecord("authorized", CORE_REVISIONS["alpha"], transaction))
        write_shared_commit(
            dirs["owner"],
            SharedCommitRecord("pending", OWNER_REVISION, ("alpha", "beta"), transaction),
            **options,
        )
        assert read_shared_probe_token(dirs["owner"], **options) == (transaction, token)
        require_shared_probe_admission(
            dirs["owner"],
            dirs["owner"],
            dirs["alpha"],
            "alpha",
            OWNER_REVISION,
            CORE_REVISIONS["alpha"],
            token,
            **options,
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
                **options,
            )
        with pytest.raises(ActivationError):
            require_shared_commit_admission(
                dirs["owner"],
                dirs["owner"],
                dirs["alpha"],
                "alpha",
                OWNER_REVISION,
                CORE_REVISIONS["alpha"],
                **options,
            )


@pytest.mark.parametrize("restore_fails", [False, True])
def test_apply_shared_activation_commits_after_all_participants(tmp_path, restore_fails):
    dirs, options = _topology(tmp_path)
    probe_seen = []

    def verify_core(core_id, revision):
        transaction, token = read_shared_probe_token(dirs["owner"], **options)
        require_shared_probe_admission(
            dirs["owner"],
            dirs["owner"],
            dirs[core_id],
            core_id,
            OWNER_REVISION,
            revision,
            token,
            **options,
        )
        probe_seen.append(transaction)
        return True

    restored = []
    stopped = []

    def restore():
        marker = read_shared_commit(dirs["owner"], **options)
        assert marker.phase == "committed"
        for core_id, revision in CORE_REVISIONS.items():
            require_shared_commit_admission(
                dirs["owner"],
                dirs["owner"],
                dirs[core_id],
                core_id,
                OWNER_REVISION,
                revision,
                **options,
            )
        restored.append(marker)
        if restore_fails:
            raise ActivationError("fixture ingress restore failure")

    def run():
        return apply_shared_activation(
            {"alpha": dirs["alpha"], "beta": dirs["beta"]},
            dirs["owner"],
            capture=lambda: "frozen",
            revisions_of=lambda _: (CORE_REVISIONS, OWNER_REVISION),
            stop_core=stopped.append,
            stop_owner=lambda: stopped.append("owner"),
            publish=lambda *_: None,
            start_owner=lambda: None,
            verify_owner=lambda _: True,
            start_core=lambda _: None,
            verify_core=verify_core,
            after_commit=restore,
            **options,
        )

    if restore_fails:
        with pytest.raises(ActivationError, match="fixture ingress restore failure"):
            run()
    else:
        assert run().keys() == {"alpha", "beta"}
    marker = read_shared_commit(dirs["owner"], **options)
    assert restored == [marker]
    assert stopped == ["alpha", "beta", "owner"]
    assert marker.phase == "committed"
    assert marker.core_ids == ("alpha", "beta")
    assert len(set(probe_seen)) == 1
    assert (
        require_shared_owner_commit_admission(
            dirs["owner"], dirs["owner"], OWNER_REVISION, **options
        )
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
                **options,
            )
            == marker
        )


@pytest.mark.parametrize("failure", ["probe", "pending"])
def test_pre_fence_publication_failure_preserves_legacy_admission(tmp_path, monkeypatch, failure):
    from serverfs_mcp import managed_activation as module

    dirs, options = _topology(tmp_path)
    old_transaction = "9" * 32
    _write(dirs["owner"], "applied", OWNER_REVISION, old_transaction, options)
    _write(dirs["alpha"], "applied", CORE_REVISIONS["alpha"], old_transaction, options)
    stopped = []

    def fail(*_args, **_kwargs):
        raise OSError("synthetic pre-fence publication failure")

    monkeypatch.setattr(
        module,
        "write_shared_probe_token" if failure == "probe" else "write_shared_commit",
        fail,
    )
    with pytest.raises(OSError, match="synthetic pre-fence"):
        apply_shared_activation(
            {"alpha": dirs["alpha"]},
            dirs["owner"],
            capture=lambda: "frozen",
            revisions_of=lambda _: ({"alpha": CORE_REVISIONS["alpha"]}, OWNER_REVISION),
            stop_core=lambda _: stopped.append("core"),
            stop_owner=lambda: stopped.append("owner"),
            publish=lambda *_: None,
            start_owner=lambda: None,
            verify_owner=lambda _: True,
            start_core=lambda _: None,
            verify_core=lambda *_: True,
            **options,
        )
    assert stopped == []
    assert (
        require_shared_commit_admission(
            dirs["owner"],
            dirs["owner"],
            dirs["alpha"],
            "alpha",
            OWNER_REVISION,
            CORE_REVISIONS["alpha"],
            **options,
        )
        is None
    )
    with pytest.raises(ActivationError):
        read_shared_commit(dirs["owner"], **options)


def test_pending_marker_write_failure_keeps_legacy_gate_closed(tmp_path, monkeypatch):
    from serverfs_mcp import managed_activation as module

    dirs, options = _topology(tmp_path)
    old_transaction = "8" * 32
    _write(dirs["owner"], "applied", OWNER_REVISION, old_transaction, options)
    _write(dirs["alpha"], "applied", CORE_REVISIONS["alpha"], old_transaction, options)
    original = module.write_shared_commit

    def publish_then_fail(directory, record, **kwargs):
        original(directory, record, **kwargs)
        if record.phase == "pending":
            raise OSError("synthetic post-publication failure")

    monkeypatch.setattr(module, "write_shared_commit", publish_then_fail)
    with pytest.raises(OSError, match="synthetic post-publication"):
        apply_shared_activation(
            {"alpha": dirs["alpha"]},
            dirs["owner"],
            capture=lambda: "frozen",
            revisions_of=lambda _: ({"alpha": CORE_REVISIONS["alpha"]}, OWNER_REVISION),
            stop_core=lambda *_: pytest.fail("must not stop before pending publication completes"),
            stop_owner=lambda: pytest.fail("must not stop before pending publication completes"),
            publish=lambda *_: None,
            start_owner=lambda: None,
            verify_owner=lambda _: True,
            start_core=lambda _: None,
            verify_core=lambda *_: True,
            **options,
        )
    assert read_shared_commit(dirs["owner"], **options).phase == "pending"
    with pytest.raises(ActivationError):
        require_shared_commit_admission(
            dirs["owner"],
            dirs["owner"],
            dirs["alpha"],
            "alpha",
            OWNER_REVISION,
            CORE_REVISIONS["alpha"],
            **options,
        )


def test_failed_shared_activation_keeps_every_member_refused(tmp_path):
    dirs, options = _topology(tmp_path)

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
            **options,
        )
    assert read_shared_commit(dirs["owner"], **options).phase == "failed"
    for core_id, revision in CORE_REVISIONS.items():
        with pytest.raises(ActivationError):
            require_shared_commit_admission(
                dirs["owner"],
                dirs["owner"],
                dirs[core_id],
                core_id,
                OWNER_REVISION,
                revision,
                **options,
            )
