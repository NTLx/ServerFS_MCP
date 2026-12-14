"""Native activation journal and failure ordering, using disposable state only."""

from pathlib import Path

import pytest

from serverfs_mcp.managed_activation import (
    ActivationBusy,
    ActivationError,
    ActivationRecord,
    apply_activation,
    hold_activation,
    lock_active,
    read_record,
    require_activation,
)
from serverfs_mcp.native_endpoint import current_user_sid
from serverfs_mcp.windows_private_artifacts import protect_new_file

OLD = "a" * 64
NEW = "b" * 64
LATER = "c" * 64
TRANSACTION = "d" * 32


@pytest.fixture
def journal(tmp_path: Path):
    root = tmp_path.resolve() / "private"
    root.mkdir(mode=0o700)
    sid = current_user_sid()
    protect_new_file(root, sid)
    options = {"sid": sid}
    return root, options


def test_missing_and_blocked_refuse_startup(journal):
    root, options = journal
    with pytest.raises(ActivationError):
        require_activation(root, OLD, **options)
    with hold_activation(root, **options) as write:
        write(ActivationRecord("applied", OLD, TRANSACTION))
        assert require_activation(root, OLD, **options).revision == OLD
        with pytest.raises(ActivationError):
            require_activation(root, NEW, **options)
        write(ActivationRecord("blocked", NEW, TRANSACTION))
        for rev in (OLD, NEW):
            with pytest.raises(ActivationError):
                require_activation(root, rev, **options)


def test_lock_excludes_second_manager_and_recovers(journal):
    root, options = journal
    with hold_activation(root, **options):
        with pytest.raises(ActivationBusy):
            with hold_activation(root, **options):
                pytest.fail("concurrent writer")
    with hold_activation(root, **options) as write:
        write(ActivationRecord("blocked", NEW, TRANSACTION))
        write(ActivationRecord("authorized", NEW, TRANSACTION))
        assert lock_active(root, **options, admission=True)
        assert require_activation(root, NEW, **options).revision == NEW
    assert not lock_active(root, **options, admission=True)
    with pytest.raises(ActivationError, match="interrupted"):
        require_activation(root, NEW, **options)
    # A new manager validating a candidate must not revive the stale journal.
    with hold_activation(root, **options):
        assert lock_active(root, **options)
        with pytest.raises(ActivationError, match="interrupted"):
            require_activation(root, NEW, **options)


def test_authorization_requires_blocked_generation(journal):
    root, options = journal
    with hold_activation(root, **options) as write:
        write(ActivationRecord("blocked", OLD, TRANSACTION))
        with pytest.raises(ActivationError, match="blocked"):
            write(ActivationRecord("authorized", NEW, TRANSACTION))
    assert read_record(root, **options).phase == "blocked"


@pytest.mark.parametrize("changed", ["candidate", "target"])
def test_activation_refuses_changed_artifact(journal, monkeypatch, changed):
    from serverfs_mcp import managed_activation as module

    root, options = journal
    original = ActivationRecord("blocked", OLD, TRANSACTION)
    candidate = ActivationRecord("blocked", NEW, TRANSACTION)
    with hold_activation(root, **options) as write:
        write(original)
        target = root / "activation.json"
        before = target.read_bytes()
        real_protect = module.protect_new_file

        def inject(path, sid):
            real_protect(path, sid)
            if path.name.startswith(".activation-"):
                changed_path = target if changed == "target" else path
                changed_path.write_bytes(b"changed")

        with monkeypatch.context() as m:
            m.setattr(module, "protect_new_file", inject)
            with pytest.raises(ActivationError, match="changed before publication"):
                write(candidate)
        assert target.read_bytes() == (b"changed" if changed == "target" else before)
        assert not list(root.glob(".activation-*"))
        write(candidate)
        assert read_record(root, **options) == candidate


def test_initial_activation_record_does_not_replace_racing_file(journal, monkeypatch):
    from serverfs_mcp import managed_activation as module

    root, options = journal
    raced = b"concurrent activation record"
    original = module._write_through

    def race(source, destination, *, replace_existing=True):
        assert replace_existing is False
        destination.write_bytes(raced)
        protect_new_file(destination, options["sid"])
        return original(source, destination, replace_existing=replace_existing)

    with hold_activation(root, **options) as write:
        monkeypatch.setattr(module, "_write_through", race)
        with pytest.raises(FileExistsError):
            write(ActivationRecord("blocked", NEW, TRANSACTION))

    assert (root / "activation.json").read_bytes() == raced
    assert not list(root.glob(".activation-*"))


def test_private_hardlink_refused(journal):
    import os

    root, options = journal
    with hold_activation(root, **options) as write:
        write(ActivationRecord("applied", OLD, TRANSACTION))
    os.link(root / "activation.json", root / "alias.json")
    with pytest.raises(ActivationError):
        require_activation(root, OLD, **options)


def test_activation_order_and_concurrent_later_edit(journal):
    root, options = journal
    current = NEW
    events = []

    def stop():
        assert read_record(root, **options).phase == "blocked"
        events.append("stop")

    def publish(candidate):
        assert candidate == NEW
        assert read_record(root, **options).phase == "blocked"
        events.append("publish")

    def start():
        assert require_activation(root, NEW, **options).phase == "authorized"
        events.append("start")

    def verify(revision):
        nonlocal current
        assert revision == NEW
        events.append("verify")
        current = LATER
        return True

    result = apply_activation(
        root,
        **options,
        capture=lambda: current,
        revision_of=lambda c: c,
        stop=stop,
        publish=publish,
        start=start,
        verify=verify,
    )
    assert events == ["stop", "publish", "start", "verify"]
    assert result.configuration_changed and result.revision == NEW
    assert read_record(root, **options).phase == "applied"
    with pytest.raises(ActivationError):
        require_activation(root, LATER, **options)


@pytest.mark.parametrize("restore_fails", [False, True])
def test_core_connector_restore_is_post_commit(journal, restore_fails):
    root, options = journal
    stopped = []
    observed = []

    def restore():
        observed.append(require_activation(root, NEW, **options))
        assert observed[-1].phase == "applied"
        with pytest.raises(ActivationBusy):
            with hold_activation(root, **options):
                pytest.fail("Connector recovery lost Core lifecycle lock")
        if restore_fails:
            raise ActivationError("fixture Connector restoration failed")

    def run():
        return apply_activation(
            root,
            **options,
            capture=lambda: NEW,
            revision_of=lambda value: value,
            stop=lambda: stopped.append(True),
            publish=lambda _: None,
            start=lambda: None,
            verify=lambda revision: revision == NEW,
            after_commit=restore,
        )

    if restore_fails:
        with pytest.raises(ActivationError, match="fixture Connector restoration failed"):
            run()
    else:
        assert run().revision == NEW
    assert stopped == [True]
    assert observed == [read_record(root, **options)]
    assert read_record(root, **options).phase == "applied"


def test_invalid_preflight_does_not_stop_or_change_authority(journal):
    root, options = journal
    with hold_activation(root, **options) as write:
        write(ActivationRecord("applied", OLD, TRANSACTION))

    def invalid():
        raise ValueError("invalid candidate")

    def unexpected(*args):
        pytest.fail("invalid preflight mutated service")

    with pytest.raises(ValueError, match="invalid candidate"):
        apply_activation(
            root,
            **options,
            capture=invalid,
            revision_of=unexpected,
            stop=unexpected,
            publish=unexpected,
            start=unexpected,
            verify=unexpected,
        )
    assert require_activation(root, OLD, **options).phase == "applied"


@pytest.mark.parametrize("cleanup_write_fails", [False, True])
def test_first_block_publication_failure_attempts_both_safeguards(
    journal, monkeypatch, cleanup_write_fails
):
    from contextlib import contextmanager

    from serverfs_mcp import managed_activation as module

    root, options = journal
    with hold_activation(root, **options) as write:
        write(ActivationRecord("applied", OLD, TRANSACTION))
    real_hold = module.hold_activation
    events = []

    @contextmanager
    def hold_with_failure(directory, **kwargs):
        with real_hold(directory, **kwargs) as write:

            def injected(record):
                if record.phase == "failed" and cleanup_write_fails:
                    events.append("cleanup-write-refused")
                    raise OSError("injected cleanup publication failure")
                write(record)
                if record.phase == "blocked":
                    # The native replacement completed, but publication
                    # reported failure (e.g. durability/read-back error).
                    events.append("blocked")
                    raise OSError("injected post-publication failure")

            yield injected

    def stop():
        events.append("stop")
        assert read_record(root, **options).phase == (
            "blocked" if cleanup_write_fails else "failed"
        )

    def unexpected(*args):
        pytest.fail("failed initial publication must not publish or start")

    monkeypatch.setattr(module, "hold_activation", hold_with_failure)
    message = "recovery is unverified" if cleanup_write_fails else "Core stopped"
    with pytest.raises(module.ActivationFailed, match=message):
        apply_activation(
            root,
            **options,
            capture=lambda: NEW,
            revision_of=lambda c: c,
            stop=stop,
            publish=unexpected,
            start=unexpected,
            verify=unexpected,
        )
    assert events == (
        ["blocked", "cleanup-write-refused", "stop"]
        if cleanup_write_fails
        else ["blocked", "stop"]
    )
    for revision in (OLD, NEW):
        with pytest.raises(ActivationError):
            require_activation(root, revision, **options)


@pytest.mark.parametrize("failure", ["stop", "edit", "publish", "start", "verify"])
def test_failed_transition_never_allows_stale_start(journal, failure):
    root, options = journal
    with hold_activation(root, **options) as write:
        write(ActivationRecord("applied", OLD, TRANSACTION))
    current = NEW
    stopped = []
    started = []

    def stop():
        nonlocal current
        stopped.append(True)
        if failure == "stop":
            raise RuntimeError("stop unverified")
        if failure == "edit":
            current = LATER

    def publish(candidate):
        if failure == "publish":
            raise RuntimeError("publish failed")

    def start():
        started.append(True)
        if failure == "start":
            raise RuntimeError("start failed")

    with pytest.raises(ActivationError):
        apply_activation(
            root,
            **options,
            capture=lambda: current,
            revision_of=lambda c: c,
            stop=stop,
            publish=publish,
            start=start,
            verify=lambda rev: failure != "verify",
        )
    assert stopped
    assert bool(started) == (failure in {"start", "verify"})
    assert read_record(root, **options).phase == "failed"
    for rev in (OLD, NEW, LATER):
        with pytest.raises(ActivationError):
            require_activation(root, rev, **options)


def test_core_only_activation_serializes_with_owner_without_mutating_owner_gate(journal, tmp_path):
    core, options = journal
    owner = tmp_path.resolve() / "owner"
    owner.mkdir(mode=0o700)
    protect_new_file(owner, options["sid"])
    with hold_activation(owner, **options) as write:
        write(ActivationRecord("applied", OLD, TRANSACTION))
    owner_gate = read_record(owner, **options)
    events = []

    def capture():
        with pytest.raises(ActivationBusy):
            with hold_activation(owner, **options):
                pytest.fail("Core-only activation must retain the Shared owner lock")
        events.append("capture")
        return NEW

    def unchanged_owner():
        assert read_record(owner, **options) == owner_gate

    result = apply_activation(
        core,
        **options,
        capture=capture,
        revision_of=lambda candidate: candidate,
        stop=lambda: (unchanged_owner(), events.append("stop")),
        publish=lambda candidate: (unchanged_owner(), events.append("publish")),
        start=lambda: (unchanged_owner(), events.append("start")),
        verify=lambda revision: (unchanged_owner(), events.append("verify"), revision == NEW)[-1],
        unchanged_owner_directory=owner,
    )
    assert result.revision == NEW and not result.configuration_changed
    assert events == [
        "capture",
        "stop",
        "capture",
        "publish",
        "capture",
        "start",
        "verify",
        "capture",
    ]
    assert read_record(owner, **options) == owner_gate


@pytest.fixture
def shared_journals(journal, tmp_path):
    first, options = journal
    peer = tmp_path.resolve() / "peer"
    owner = tmp_path.resolve() / "owner"
    unrelated = tmp_path.resolve() / "unrelated"
    for directory in (peer, owner, unrelated):
        directory.mkdir(mode=0o700)
        protect_new_file(directory, options["sid"])
    cores = {"z-peer": peer, "a-core": first}
    for directory in (*cores.values(), owner, unrelated):
        with hold_activation(directory, **options) as write:
            write(ActivationRecord("applied", OLD, TRANSACTION))
    return cores, owner, unrelated, options


def test_shared_owner_admission_matches_live_transaction(shared_journals):
    from serverfs_mcp.managed_activation import require_shared_owner_admission

    cores, owner, _, options = shared_journals
    primary, peer = cores["a-core"], cores["z-peer"]
    transaction = "1" * 32
    foreign = "2" * 32

    def admit(directory, *, coordinated=True):
        return require_shared_owner_admission(
            owner, NEW, directory, LATER, allow_coordinated=coordinated, **options
        )

    with hold_activation(owner, **options) as write_owner:
        with hold_activation(primary, **options) as write_core:
            with hold_activation(peer, **options) as write_peer:
                write_owner(ActivationRecord("blocked", NEW, transaction))
                write_core(ActivationRecord("blocked", LATER, transaction))
                write_peer(ActivationRecord("blocked", LATER, foreign))
                with pytest.raises(ActivationError):
                    admit(primary)
                write_owner(ActivationRecord("authorized", NEW, transaction))
                with pytest.raises(ActivationError):
                    admit(primary)
                write_peer(ActivationRecord("authorized", LATER, foreign))
                with pytest.raises(ActivationError, match="transaction differs"):
                    admit(peer)
                write_core(ActivationRecord("authorized", LATER, transaction))
                assert admit(primary).transaction == transaction
                with pytest.raises(ActivationError, match="not applied"):
                    admit(primary, coordinated=False)
                with pytest.raises(ActivationError):
                    require_shared_owner_admission(
                        owner, OLD, primary, LATER, allow_coordinated=True, **options
                    )
                # A partial commit is not permission to restart a Core while
                # the Owner still depends on a temporary admission lease.
                write_core(ActivationRecord("applied", LATER, transaction))
                with pytest.raises(ActivationError, match="transaction differs"):
                    admit(primary)
        # The applied Owner transaction need not equal its generation or the
        # next independent Core-only transaction.
        write_owner(ActivationRecord("applied", NEW, transaction))
        assert admit(primary, coordinated=False).phase == "applied"

    with hold_activation(owner, **options) as write_owner:
        with hold_activation(primary, **options) as write_core:
            write_owner(ActivationRecord("blocked", NEW, foreign))
            write_core(ActivationRecord("blocked", LATER, foreign))
            write_owner(ActivationRecord("authorized", NEW, foreign))
            write_core(ActivationRecord("authorized", LATER, foreign))
            assert admit(primary).phase == "authorized"
        with pytest.raises(ActivationError, match="interrupted"):
            admit(primary)
    with pytest.raises(ActivationError, match="interrupted"):
        admit(primary)


def test_shared_preflight_refuses_incomplete_inventory(shared_journals):
    from serverfs_mcp.managed_activation import apply_shared_activation

    cores, owner, unrelated, options = shared_journals
    directories = (*cores.values(), owner, unrelated)
    before = {p: (p / "activation.json").read_bytes() for p in directories}

    def unexpected(*args):
        pytest.fail("preflight failure must not mutate service")

    with pytest.raises(ActivationError, match="inventory differs"):
        apply_shared_activation(
            cores,
            owner,
            **options,
            capture=lambda: NEW,
            revisions_of=lambda _: ({"a-core": NEW}, LATER),
            stop_core=unexpected,
            stop_owner=unexpected,
            publish=unexpected,
            start_owner=unexpected,
            verify_owner=unexpected,
            start_core=unexpected,
            verify_core=unexpected,
        )
    assert before == {p: (p / "activation.json").read_bytes() for p in directories}


def test_shared_transaction_failure_and_fresh_recovery(shared_journals):
    from serverfs_mcp.managed_activation import ActivationFailed, apply_shared_activation

    cores, owner, unrelated, options = shared_journals
    directories = (*cores.values(), owner)
    unrelated_bytes = (unrelated / "activation.json").read_bytes()
    events = []
    running = {"a-core", "z-peer", "owner"}
    fail_final = True
    owner_checks = 0
    revisions = {"a-core": NEW, "z-peer": LATER}
    owner_revision = "e" * 64

    def capture():
        for directory in directories:
            with pytest.raises(ActivationBusy):
                with hold_activation(directory, **options):
                    pytest.fail("Shared transaction did not retain every lock")
        return "candidate"

    def stop_core(core_id):
        assert read_record(cores[core_id], **options).phase in {"blocked", "failed"}
        assert read_record(owner, **options).phase in {"blocked", "failed"}
        running.discard(core_id)
        events.append(("stop", core_id))

    def stop_owner():
        assert not running.intersection(cores)
        running.discard("owner")
        events.append(("stop", "owner"))

    def publish(candidate, transaction):
        assert candidate == "candidate" and not running
        for directory in directories:
            record = read_record(directory, **options)
            assert record.phase == "blocked" and record.transaction == transaction
        events.append(("publish", "all"))

    def start_owner():
        assert not running
        assert require_activation(owner, owner_revision, **options).phase == "authorized"
        running.add("owner")
        events.append(("start", "owner"))

    def verify_owner(revision):
        nonlocal owner_checks
        owner_checks += 1
        assert revision == owner_revision and "owner" in running
        return not (fail_final and owner_checks == 2)

    def start_core(core_id):
        assert "owner" in running
        assert (
            require_activation(cores[core_id], revisions[core_id], **options).phase == "authorized"
        )
        running.add(core_id)
        events.append(("start", core_id))

    def verify_core(core_id, revision):
        assert core_id in running and revision == revisions[core_id]
        return require_activation(cores[core_id], revision, **options).phase == "authorized"

    def apply():
        return apply_shared_activation(
            cores,
            owner,
            **options,
            capture=capture,
            revisions_of=lambda _: (revisions, owner_revision),
            stop_core=stop_core,
            stop_owner=stop_owner,
            publish=publish,
            start_owner=start_owner,
            verify_owner=verify_owner,
            start_core=start_core,
            verify_core=verify_core,
        )

    with pytest.raises(ActivationFailed, match="final readiness"):
        apply()
    assert not running
    failed = {p: read_record(p, **options) for p in directories}
    assert all(r.phase == "failed" for r in failed.values())
    assert len({r.transaction for r in failed.values()}) == 1
    for directory in directories:
        for revision in (OLD, failed[directory].revision):
            with pytest.raises(ActivationError):
                require_activation(directory, revision, **options)
    assert (unrelated / "activation.json").read_bytes() == unrelated_bytes

    fail_final = False
    owner_checks = 0
    revisions = {"a-core": "1" * 64, "z-peer": "2" * 64}
    owner_revision = "3" * 64
    events.clear()
    result = apply()
    assert set(result) == set(cores)
    assert all(not item.configuration_changed for item in result.values())
    assert {i: item.revision for i, item in result.items()} == revisions
    assert running == {*cores, "owner"}
    assert events == [
        ("stop", "a-core"),
        ("stop", "z-peer"),
        ("stop", "owner"),
        ("publish", "all"),
        ("start", "owner"),
        ("start", "a-core"),
        ("start", "z-peer"),
    ]
    applied = {p: read_record(p, **options) for p in directories}
    assert all(r.phase == "applied" for r in applied.values())
    assert len({r.transaction for r in applied.values()}) == 1
    assert applied[owner].transaction != failed[owner].transaction
    for directory in directories:
        with pytest.raises(ActivationError):
            require_activation(directory, failed[directory].revision, **options)
    assert (unrelated / "activation.json").read_bytes() == unrelated_bytes
