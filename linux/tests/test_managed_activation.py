"""Native activation journal and failure ordering, using disposable state only."""

from pathlib import Path

import pytest

from serverfs_mcp.managed_activation import (
    ActivationBusy,
    ActivationError,
    ActivationRecord,
    apply_activation,
    apply_owned_activation,
    hold_activation,
    lock_active,
    read_record,
    require_activation,
)

OLD = "a" * 64
NEW = "b" * 64
LATER = "c" * 64
TRANSACTION = "d" * 32


@pytest.fixture
def journal(tmp_path: Path):
    root = tmp_path.resolve() / "private"
    root.mkdir(mode=0o700)
    options = {}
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


def test_initial_activation_record_does_not_replace_racing_file(journal, monkeypatch):
    import os

    from serverfs_mcp import managed_activation as module

    root, options = journal
    original_link = module.os.link
    raced = b"unexpected concurrent activation record"

    def race_link(src, dst, *, src_dir_fd=None, dst_dir_fd=None, follow_symlinks=True):
        if dst == module.GATE_NAME:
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
    with hold_activation(root, **options) as write:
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
        ["blocked", "cleanup-write-refused", "stop"] if cleanup_write_fails else ["blocked", "stop"]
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


@pytest.mark.parametrize(
    "failure",
    [
        None,
        "preflight",
        "stop-core",
        "stop-owner",
        "publish",
        "start-owner",
        "verify-owner",
        "start-core",
        "verify-core",
        "owner-lost",
    ],
)
def test_owned_pair_activation_order_and_fail_closed(journal, failure):
    core, _ = journal
    owner = core.with_name("owner")
    owner.mkdir(mode=0o700)
    owner_revision = "e" * 64
    for directory in (core, owner):
        with hold_activation(directory) as write:
            write(ActivationRecord("applied", OLD, TRANSACTION))
    events = []
    transactions = set()

    def phase(directory, expected):
        record = read_record(directory)
        assert record.phase == expected
        transactions.add(record.transaction)

    def event(name):
        events.append(name)
        if failure == name:
            raise RuntimeError("fixture failure")

    def capture():
        if failure == "preflight":
            raise ValueError("invalid candidate")
        return NEW

    def stop_core():
        if read_record(core).phase == "failed":
            events.append("cleanup-core")
            return
        phase(core, "blocked")
        phase(owner, "blocked")
        event("stop-core")

    def stop_owner():
        if read_record(owner).phase == "failed":
            events.append("cleanup-owner")
            return
        phase(core, "blocked")
        phase(owner, "blocked")
        event("stop-owner")

    def publish(candidate, transaction):
        assert candidate == NEW
        phase(core, "blocked")
        phase(owner, "blocked")
        assert transactions == {transaction}
        event("publish")

    def start_owner():
        phase(core, "blocked")
        assert require_activation(owner, owner_revision).phase == "authorized"
        event("start-owner")

    def verify_owner(revision):
        assert revision == owner_revision
        event("verify-owner")
        return not (failure == "owner-lost" and "verify-core" in events)

    def start_core():
        assert require_activation(owner, owner_revision).phase == "authorized"
        assert require_activation(core, NEW).phase == "authorized"
        event("start-core")

    def verify_core(revision):
        assert revision == NEW
        event("verify-core")
        return True

    kwargs = dict(
        capture=capture,
        revisions_of=lambda value: (value, owner_revision),
        stop_core=stop_core,
        stop_owner=stop_owner,
        publish=publish,
        start_owner=start_owner,
        verify_owner=verify_owner,
        start_core=start_core,
        verify_core=verify_core,
    )
    if failure is None:
        result = apply_owned_activation(core, owner, **kwargs)
        assert result.revision == NEW and not result.configuration_changed
        assert events == [
            "stop-core",
            "stop-owner",
            "publish",
            "start-owner",
            "verify-owner",
            "start-core",
            "verify-core",
            "verify-owner",
        ]
        assert require_activation(core, NEW).phase == "applied"
        assert require_activation(owner, owner_revision).phase == "applied"
        assert read_record(core).transaction == read_record(owner).transaction
    elif failure == "preflight":
        with pytest.raises(ValueError, match="invalid candidate"):
            apply_owned_activation(core, owner, **kwargs)
        assert events == []
        assert require_activation(core, OLD).phase == "applied"
        assert require_activation(owner, OLD).phase == "applied"
    else:
        with pytest.raises(ActivationError):
            apply_owned_activation(core, owner, **kwargs)
        assert events[-2:] == ["cleanup-core", "cleanup-owner"]
        for directory in (core, owner):
            assert read_record(directory).phase == "failed"
            for revision in (OLD, NEW, owner_revision):
                with pytest.raises(ActivationError):
                    require_activation(directory, revision)


def test_owned_pair_busy_owner_never_changes_core(journal):
    core, _ = journal
    owner = core.with_name("owner")
    owner.mkdir(mode=0o700)
    with hold_activation(core) as write:
        write(ActivationRecord("applied", OLD, TRANSACTION))

    def unexpected(*args):
        pytest.fail("busy owner must not mutate Core or capture candidate")

    with hold_activation(owner):
        with pytest.raises(ActivationBusy):
            apply_owned_activation(
                core,
                owner,
                capture=unexpected,
                revisions_of=unexpected,
                stop_core=unexpected,
                stop_owner=unexpected,
                publish=unexpected,
                start_owner=unexpected,
                verify_owner=unexpected,
                start_core=unexpected,
                verify_core=unexpected,
            )
    assert require_activation(core, OLD).phase == "applied"


def test_live_http_admission_rechecks_private_journal(journal):
    import asyncio

    from serverfs_mcp.http_auth import ManagedActivationMiddleware, StaticAPIKeyMiddleware

    directory, _ = journal
    dispatched = []

    async def target(scope, receive, send):
        dispatched.append(True)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    app = StaticAPIKeyMiddleware(ManagedActivationMiddleware(target, directory, NEW), "fixture")

    def request(key="fixture"):
        messages = []

        async def send(message):
            messages.append(message)

        async def receive():
            pytest.fail("fixture did not expect HTTP request body")

        asyncio.run(
            app(
                {"type": "http", "headers": [(b"authorization", ("Bearer " + key).encode())]},
                receive,
                send,
            )
        )
        return messages[0]["status"]

    assert request() == 503
    assert request("wrong") == 401
    with hold_activation(directory) as write:
        write(ActivationRecord("blocked", NEW, TRANSACTION))
        assert request() == 503
        write(ActivationRecord("authorized", NEW, TRANSACTION))
        assert request() == 200
    assert request() == 503  # interrupted authorization lease
    with hold_activation(directory) as write:
        write(ActivationRecord("blocked", NEW, TRANSACTION))
        write(ActivationRecord("authorized", NEW, TRANSACTION))
        write(ActivationRecord("applied", NEW, TRANSACTION))
    assert request() == 200
    with hold_activation(directory) as write:
        write(ActivationRecord("blocked", LATER, TRANSACTION))
        assert request() == 503
    assert dispatched == [True, True]
