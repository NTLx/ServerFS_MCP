"""Test-only transaction fence over the actual Shared journal coordinator.

No service, Docker, Provider or recovery operations. All lifecycle callbacks
are synthetic. Real journal writes, file locks, fsync and OS process deaths
exercise the commit boundary; this is not a product admission implementation.
"""

from __future__ import annotations

import fcntl
import json
import os
import secrets
import signal
import sys
from contextlib import ExitStack, contextmanager
from pathlib import Path

from serverfs_mcp import managed_activation as activation

from serverfs_agent_bridge.managed_owner_gate import (
    _directory,
    _pairs,
    _private_file,
    _read,
    generation_revision,
    owner_admission,
)

MEMBERS = ("alpha", "beta", "owner")
OLD = "1" * 32
NEW = "2" * 32
OLD_TX = "a" * 32
MARKER = "shared-commit.json"
LIMIT = 16384


def revision(member, generation):
    if member == "owner":
        return generation_revision(generation)
    return generation_revision(("a" if member == "alpha" else "b") + generation[1:])


# Core revisions must change between the two fixture generations.
def revisions(generation):
    result = {member: revision(member, generation) for member in MEMBERS}
    assert len(set(result.values())) == len(MEMBERS)
    return result


def crash(selected, point):
    if selected == point:
        os.kill(os.getpid(), signal.SIGKILL)


def inventory(root):
    result = {}
    for member in MEMBERS:
        with _directory(root / member) as fd:
            stat = os.fstat(fd)
            result[member] = [stat.st_dev, stat.st_ino]
    if len({tuple(v) for v in result.values()}) != len(MEMBERS):
        raise ValueError("duplicate directory")
    return result


def records(root):
    result = {}
    for member in MEMBERS:
        with _directory(root / member) as fd:
            result[member] = list(_read(fd))
    return result


def marker(root, phase, transaction, revs):
    return {
        "schema": 1,
        "phase": phase,
        "transaction": transaction,
        "revisions": revs,
        "directories": inventory(root),
    }


def read_marker(root):
    with _directory(root / "owner") as parent:
        fd = os.open(
            MARKER,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
            dir_fd=parent,
        )
        with os.fdopen(fd, "rb") as stream:
            before = _private_file(stream.fileno())
            raw = stream.read(LIMIT + 1)
            after = _private_file(stream.fileno())
            named = os.stat(MARKER, dir_fd=parent, follow_symlinks=False)

            def stamp(info):
                return (
                    info.st_dev,
                    info.st_ino,
                    info.st_mode,
                    info.st_uid,
                    info.st_nlink,
                    info.st_size,
                    info.st_mtime_ns,
                    info.st_ctime_ns,
                )

            if (
                not 0 < len(raw) == before.st_size <= LIMIT
                or stamp(before) != stamp(after)
                or stamp(after) != stamp(named)
            ):
                raise ValueError("invalid marker read")
    data = json.loads(raw, object_pairs_hook=_pairs)
    if (
        not isinstance(data, dict)
        or set(data) != {"schema", "phase", "transaction", "revisions", "directories"}
        or type(data["schema"]) is not int
        or data["schema"] != 1
        or data["phase"] not in {"pending", "committed"}
        or not isinstance(data["revisions"], dict)
        or set(data["revisions"]) != set(MEMBERS)
        or data["directories"] != inventory(root)
    ):
        raise ValueError("invalid marker")
    for value in data["revisions"].values():
        activation.ActivationRecord("blocked", value, data["transaction"])
    return data


def write_marker(root, value, point=""):
    raw = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    with _directory(root / "owner") as parent:
        name = ".shared-commit-" + secrets.token_hex(12)
        fd = os.open(
            name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=parent,
        )
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            label = value["phase"]
            crash(point, "before-rename-" + label)
            os.replace(name, MARKER, src_dir_fd=parent, dst_dir_fd=parent)
            crash(point, "after-rename-" + label)
            if point == "fsync-error-" + label:
                raise OSError("injected marker directory fsync failure")
            os.fsync(parent)
            if read_marker(root) != value:
                raise ValueError("marker readback differs")
        finally:
            try:
                os.unlink(name, dir_fd=parent)
            except FileNotFoundError:
                pass


def local_admission(root, member, generation):
    """Existing local gates, including exact owner revision for Core probes."""
    if member == "owner":
        return bool(owner_admission(root / "owner", generation)())
    record = activation.require_activation(root / member, revision(member, generation))
    owner = activation.read_record(root / "owner")
    return record.transaction == owner.transaction and bool(
        owner_admission(root / "owner", generation)()
    )


@contextmanager
def read_locks(root):
    """Read-only shared native locks; never repair or create a missing lock.

    Ordinary probes cannot pass while any transaction writer is live,
    including the interval between final rename and directory fsync.
    """
    with ExitStack() as stack:
        for member in MEMBERS:
            parent = stack.enter_context(_directory(root / member))
            fd = os.open(
                "activation.lock",
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=parent,
            )
            stack.callback(os.close, fd)
            info = _private_file(fd)
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            named = os.stat("activation.lock", dir_fd=parent, follow_symlinks=False)
            if (info.st_dev, info.st_ino) != (named.st_dev, named.st_ino):
                raise ValueError("lock changed")
        yield


def public_admission(root, member, generation, *, guarded):
    try:
        if not guarded:
            return local_admission(root, member, generation)
        with read_locks(root):
            value = read_marker(root)
            revs = revisions(generation)
            if value["phase"] != "committed" or value["revisions"] != revs:
                return False
            expected = {m: ["applied", revs[m], value["transaction"]] for m in MEMBERS}
            # Ordinary use cannot depend on a partial local commit or live
            # authorization lease. Read all participants and recheck the barrier.
            return (
                records(root) == expected
                and local_admission(root, member, generation)
                and records(root) == expected
                and read_marker(root) == value
            )
    except (OSError, ValueError, TypeError, KeyError):
        return False


def probe(root):
    return {
        mode: {
            generation: {
                member: public_admission(root, member, generation, guarded=guarded)
                for member in MEMBERS
            }
            for generation in (OLD, NEW)
        }
        for mode, guarded in (("baseline", False), ("guarded", True))
    }


def initialize(root):
    for member in MEMBERS:
        with activation.hold_activation(root / member) as write:
            write(activation.ActivationRecord("applied", revision(member, OLD), OLD_TX))
    write_marker(root, marker(root, "committed", OLD_TX, revisions(OLD)))


def advance(root, point, guarded):
    """Instrument actual apply_shared_activation; only callbacks are synthetic."""
    original_hold = activation.hold_activation
    original_replace = os.replace
    revs = revisions(NEW)
    current_label = None
    transaction = None

    def replace(src, dst, *args, **kwargs):
        original_replace(src, dst, *args, **kwargs)
        if dst == activation.GATE_NAME and current_label is not None:
            crash(point, "after-rename-" + current_label)

    @contextmanager
    def instrumented_hold(directory, **kwargs):
        nonlocal transaction, current_label
        with original_hold(directory, **kwargs) as original_write:
            if kwargs:  # internal admission lock; do not intercept
                yield original_write
                return
            member = directory.name

            def write(record):
                nonlocal transaction, current_label
                if transaction is None:
                    transaction = record.transaction
                    crash(point, "before-pending")
                    if guarded:
                        write_marker(root, marker(root, "pending", transaction, revs), point)
                    crash(point, "after-pending")
                label = record.phase + "-" + member
                current_label = label
                try:
                    original_write(record)
                finally:
                    current_label = None
                crash(point, label)
                if guarded and label == "applied-beta":
                    expected = {m: ["applied", revs[m], transaction] for m in MEMBERS}
                    if records(root) != expected:
                        raise ValueError("partial commit")
                    crash(point, "before-commit")
                    write_marker(root, marker(root, "committed", transaction, revs), point)
                    crash(point, "after-commit")

            yield write

    def publish(_candidate, _transaction):
        crash(point, "during-publication")
        if point == "publication-error":
            raise OSError("synthetic publication error")

    def verify(member):
        # Synthetic readiness only. During a live transaction, the actual
        # local gate can be used for a manager-only readiness check. It
        # is not a public admission authorization.
        if guarded and any(public_admission(root, m, NEW, guarded=True) for m in MEMBERS):
            raise ValueError("premature ordinary admission")
        return local_admission(root, member, NEW)

    activation.hold_activation = instrumented_hold
    os.replace = replace
    try:
        activation.apply_shared_activation(
            {m: root / m for m in ("alpha", "beta")},
            root / "owner",
            commit_directory=root / "product-commit",
            capture=lambda: "fixture-only",
            revisions_of=lambda _: ({"alpha": revs["alpha"], "beta": revs["beta"]}, revs["owner"]),
            stop_core=lambda _: None,
            stop_owner=lambda: None,
            publish=publish,
            start_owner=lambda: None,
            verify_owner=lambda _: verify("owner"),
            start_core=lambda _: None,
            verify_core=lambda member, _: verify(member),
        )
    finally:
        activation.hold_activation = original_hold
        os.replace = original_replace


if __name__ == "__main__":
    operation, directory, *args = sys.argv[1:]
    root = Path(directory)
    try:
        if operation == "init":
            initialize(root)
        elif operation == "advance":
            advance(root, args[0], args[1] == "guarded")
        elif operation == "probe":
            print(json.dumps(probe(root), sort_keys=True))
        else:
            raise ValueError("unknown fixture operation")
    except (OSError, ValueError, TypeError, KeyError):
        print("REFUSED", flush=True)
        raise SystemExit(3) from None
