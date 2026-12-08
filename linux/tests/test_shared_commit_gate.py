from __future__ import annotations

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
    lock_active,
    owner_generation_revision,
    read_record,
    read_shared_commit,
    read_shared_probe_token,
    require_shared_commit_admission,
    require_shared_owner_commit_admission,
    require_shared_probe_admission,
    write_shared_commit,
)

OWNER_GENERATION = "1" * 32
OWNER_REVISION = owner_generation_revision(OWNER_GENERATION)
CORE_REVISIONS = {"alpha": "2" * 64, "beta": "3" * 64}


def _write(directory, phase, revision, transaction):
    with hold_activation(directory) as publish:
        publish(ActivationRecord(phase, revision, transaction))


def _topology(tmp_path):
    root = tmp_path / "topology"
    root.mkdir(mode=0o700)
    dirs = {}
    for name in ("owner", "alpha", "beta", "bridge-run"):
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


@pytest.mark.parametrize("mode", [0o700, 0o750])
def test_legacy_gate_is_compatible_until_one_way_sentinel(tmp_path, mode):
    dirs = _topology(tmp_path)
    dirs["bridge-run"].chmod(mode)
    _write(dirs["alpha"], "applied", CORE_REVISIONS["alpha"], "a" * 32)
    assert (
        require_shared_commit_admission(
            dirs["bridge-run"],
            dirs["alpha"],
            "alpha",
            OWNER_REVISION,
            CORE_REVISIONS["alpha"],
        )
        is None
    )

    ensure_shared_commit_required(dirs["bridge-run"])
    with pytest.raises(ActivationError):
        require_shared_commit_admission(
            dirs["bridge-run"],
            dirs["alpha"],
            "alpha",
            OWNER_REVISION,
            CORE_REVISIONS["alpha"],
        )


@pytest.mark.parametrize("mode", [0o700, 0o750])
def test_committed_marker_binds_topology_and_core_applied_state(tmp_path, mode):
    dirs = _topology(tmp_path)
    dirs["bridge-run"].chmod(mode)
    owner_tx = "a" * 32
    _write(dirs["owner"], "applied", OWNER_REVISION, owner_tx)
    _write(dirs["alpha"], "applied", CORE_REVISIONS["alpha"], owner_tx)
    _write(dirs["beta"], "applied", CORE_REVISIONS["beta"], owner_tx)
    ensure_shared_commit_required(dirs["bridge-run"])
    marker = SharedCommitRecord("committed", OWNER_REVISION, ("alpha", "beta"), owner_tx)
    write_shared_commit(dirs["bridge-run"], marker)

    assert (
        require_shared_owner_commit_admission(dirs["bridge-run"], dirs["owner"], OWNER_REVISION)
        == marker
    )
    assert (
        require_shared_commit_admission(
            dirs["bridge-run"],
            dirs["alpha"],
            "alpha",
            OWNER_REVISION,
            CORE_REVISIONS["alpha"],
        )
        == marker
    )
    with pytest.raises(ActivationError):
        require_shared_commit_admission(
            dirs["bridge-run"],
            dirs["alpha"],
            "removed",
            OWNER_REVISION,
            CORE_REVISIONS["alpha"],
        )

    _write(dirs["beta"], "blocked", CORE_REVISIONS["beta"], "d" * 32)
    with pytest.raises(ActivationError):
        require_shared_commit_admission(
            dirs["bridge-run"],
            dirs["beta"],
            "beta",
            OWNER_REVISION,
            CORE_REVISIONS["beta"],
        )


@pytest.mark.parametrize("committed", [False, True])
def test_independent_core_activation_preserves_owner_and_peer(tmp_path, committed):
    dirs = _topology(tmp_path)
    owner_tx = "a" * 32
    _write(dirs["owner"], "applied", OWNER_REVISION, owner_tx)
    for name, revision in CORE_REVISIONS.items():
        _write(dirs[name], "applied", revision, owner_tx)
    if committed:
        ensure_shared_commit_required(dirs["bridge-run"])
        write_shared_commit(
            dirs["bridge-run"],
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
            dirs["bridge-run"],
            dirs["alpha"],
            "alpha",
            OWNER_REVISION,
            revision,
            token,
        )
        with pytest.raises(ActivationError):
            require_shared_commit_admission(
                dirs["bridge-run"],
                dirs["alpha"],
                "alpha",
                OWNER_REVISION,
                revision,
            )
        with pytest.raises(ActivationError):
            require_shared_probe_admission(
                dirs["bridge-run"],
                dirs["alpha"],
                "alpha",
                OWNER_REVISION,
                revision,
                "0" * 64,
            )
        require_shared_commit_admission(
            dirs["bridge-run"],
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
        dirs["bridge-run"],
        dirs["alpha"],
        "alpha",
        OWNER_REVISION,
        new_revision,
    )
    with pytest.raises(ActivationError):
        require_shared_probe_admission(
            dirs["bridge-run"],
            dirs["alpha"],
            "alpha",
            OWNER_REVISION,
            new_revision,
            observed[0],
        )
    with pytest.raises(ActivationError):
        require_shared_commit_admission(
            dirs["bridge-run"],
            dirs["alpha"],
            "alpha",
            OWNER_REVISION,
            CORE_REVISIONS["alpha"],
        )


def test_pending_requires_transaction_bound_readiness_token(tmp_path):
    dirs = _topology(tmp_path)
    transaction = "e" * 32
    from serverfs_mcp.managed_activation import write_shared_probe_token

    ensure_shared_commit_required(dirs["bridge-run"])
    token = write_shared_probe_token(dirs["bridge-run"], transaction)
    with hold_activation(dirs["alpha"]) as publish:
        publish(ActivationRecord("blocked", CORE_REVISIONS["alpha"], transaction))
        publish(ActivationRecord("authorized", CORE_REVISIONS["alpha"], transaction))
        write_shared_commit(
            dirs["bridge-run"],
            SharedCommitRecord("pending", OWNER_REVISION, ("alpha", "beta"), transaction),
        )
        _, observed = read_shared_probe_token(dirs["bridge-run"])
        assert observed == token
        require_shared_probe_admission(
            dirs["bridge-run"],
            dirs["alpha"],
            "alpha",
            OWNER_REVISION,
            CORE_REVISIONS["alpha"],
            token,
        )
    with pytest.raises(ActivationError):
        require_shared_commit_admission(
            dirs["bridge-run"],
            dirs["alpha"],
            "alpha",
            OWNER_REVISION,
            CORE_REVISIONS["alpha"],
        )
    with pytest.raises(ActivationError):
        require_shared_probe_admission(
            dirs["bridge-run"],
            dirs["alpha"],
            "alpha",
            OWNER_REVISION,
            CORE_REVISIONS["alpha"],
            "0" * 64,
        )


def test_apply_shared_activation_publishes_global_commit_after_real_journals(tmp_path):
    dirs = _topology(tmp_path)
    observed = {"probe": False}

    def verify_core(core_id, revision):
        transaction, token = read_shared_probe_token(dirs["bridge-run"])
        assert transaction == read_record(dirs[core_id]).transaction
        require_shared_probe_admission(
            dirs["bridge-run"], dirs[core_id], core_id, OWNER_REVISION, revision, token
        )
        observed["probe"] = True
        return True

    result = apply_shared_activation(
        {"alpha": dirs["alpha"], "beta": dirs["beta"]},
        dirs["owner"],
        commit_directory=dirs["bridge-run"],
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
    marker = read_shared_commit(dirs["bridge-run"])
    assert observed["probe"]
    assert marker.phase == "committed"
    assert marker.owner_revision == OWNER_REVISION
    assert marker.core_ids == ("alpha", "beta")
    assert result.keys() == {"alpha", "beta"}
    with pytest.raises(ActivationError):
        read_shared_probe_token(dirs["bridge-run"])
    assert (
        require_shared_owner_commit_admission(dirs["bridge-run"], dirs["owner"], OWNER_REVISION)
        == marker
    )
    for core_id, revision in CORE_REVISIONS.items():
        assert (
            require_shared_commit_admission(
                dirs["bridge-run"], dirs[core_id], core_id, OWNER_REVISION, revision
            )
            == marker
        )


@pytest.mark.parametrize("failure", ["probe", "pending"])
def test_pre_fence_publication_failure_preserves_legacy_admission(tmp_path, monkeypatch, failure):
    from serverfs_mcp import managed_activation as module

    dirs = _topology(tmp_path)
    old_transaction = "9" * 32
    _write(dirs["owner"], "applied", OWNER_REVISION, old_transaction)
    _write(dirs["alpha"], "applied", CORE_REVISIONS["alpha"], old_transaction)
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
            commit_directory=dirs["bridge-run"],
            capture=lambda: "frozen",
            revisions_of=lambda _: ({"alpha": CORE_REVISIONS["alpha"]}, OWNER_REVISION),
            stop_core=lambda _: stopped.append("core"),
            stop_owner=lambda: stopped.append("owner"),
            publish=lambda *_: None,
            start_owner=lambda: None,
            verify_owner=lambda _: True,
            start_core=lambda _: None,
            verify_core=lambda *_: True,
        )
    assert stopped == []
    assert (
        require_shared_commit_admission(
            dirs["bridge-run"],
            dirs["alpha"],
            "alpha",
            OWNER_REVISION,
            CORE_REVISIONS["alpha"],
        )
        is None
    )
    with pytest.raises(ActivationError):
        read_shared_commit(dirs["bridge-run"])


def test_failed_shared_transaction_leaves_global_refusal(tmp_path):
    dirs = _topology(tmp_path)

    def fail_publish(*_):
        raise OSError("synthetic publish failure")

    with pytest.raises(ActivationFailed):
        apply_shared_activation(
            {"alpha": dirs["alpha"], "beta": dirs["beta"]},
            dirs["owner"],
            commit_directory=dirs["bridge-run"],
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
    marker = read_shared_commit(dirs["bridge-run"])
    assert marker.phase == "failed"
    for core_id, revision in CORE_REVISIONS.items():
        with pytest.raises(ActivationError):
            require_shared_commit_admission(
                dirs["bridge-run"], dirs[core_id], core_id, OWNER_REVISION, revision
            )


@pytest.mark.parametrize("crash_after", ["owner", "alpha", "beta"])
def test_hard_crash_after_applied_journals_keeps_http_and_bridge_fenced(tmp_path, crash_after):
    import json
    import os
    import subprocess
    import sys

    dirs = _topology(tmp_path)
    root = Path(__file__).resolve().parents[1]
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join((str(root / "src"), str(root / "agent_bridge/src")))

    def run_fresh(code, *args):
        return subprocess.run(
            [sys.executable, "-B", "-c", code, *(str(arg) for arg in args)],
            cwd=root,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            close_fds=True,
            check=False,
        )

    crash_code = r"""
import contextlib
import os
import sys
from pathlib import Path

from serverfs_mcp import managed_activation as activation

alpha, beta, owner, commit, target, alpha_revision, beta_revision, owner_revision = sys.argv[1:]
real_hold = activation.hold_activation

@contextlib.contextmanager
def crash_after_applied(directory, *, _lock_name=activation._LOCK_NAME):
    with real_hold(directory, _lock_name=_lock_name) as write:
        def publish(record):
            write(record)
            if (
                _lock_name == activation._LOCK_NAME
                and record.phase == "applied"
                and directory.name == target
            ):
                os._exit(91)
        yield publish

activation.hold_activation = crash_after_applied
activation.apply_shared_activation(
    {"alpha": Path(alpha), "beta": Path(beta)},
    Path(owner),
    commit_directory=Path(commit),
    capture=lambda: "stable",
    revisions_of=lambda _: (
        {"alpha": alpha_revision, "beta": beta_revision},
        owner_revision,
    ),
    stop_core=lambda _: None,
    stop_owner=lambda: None,
    publish=lambda *_: None,
    start_owner=lambda: None,
    verify_owner=lambda _: True,
    start_core=lambda _: None,
    verify_core=lambda *_: True,
)
raise SystemExit(92)
"""
    crashed = run_fresh(
        crash_code,
        dirs["alpha"],
        dirs["beta"],
        dirs["owner"],
        dirs["bridge-run"],
        crash_after,
        CORE_REVISIONS["alpha"],
        CORE_REVISIONS["beta"],
        OWNER_REVISION,
    )
    assert crashed.returncode == 91, crashed.stderr
    assert not lock_active(dirs["owner"])
    assert not lock_active(dirs["owner"], admission=True)
    for core_id in CORE_REVISIONS:
        assert not lock_active(dirs[core_id])
        assert not lock_active(dirs[core_id], admission=True)

    marker = read_shared_commit(dirs["bridge-run"])
    assert marker.phase == "pending"
    assert marker.owner_revision == OWNER_REVISION
    assert marker.core_ids == ("alpha", "beta")
    assert read_record(dirs["owner"]) == ActivationRecord(
        "applied", OWNER_REVISION, marker.transaction
    )
    for core_id, revision in CORE_REVISIONS.items():
        expected_phase = (
            "applied"
            if crash_after == "beta" or (crash_after == "alpha" and core_id == "alpha")
            else "authorized"
        )
        assert read_record(dirs[core_id]) == ActivationRecord(
            expected_phase, revision, marker.transaction
        )
        assert not list(dirs[core_id].glob(".activation-*"))
    assert not list(dirs["owner"].glob(".activation-*"))
    assert not list(dirs["bridge-run"].glob(".shared-*"))

    admission_code = r"""
import asyncio
import json
import sys
from pathlib import Path

from serverfs_agent_bridge.managed_owner_gate import owner_admission
from serverfs_mcp.http_auth import ManagedActivationMiddleware

owner, commit, alpha, beta = map(Path, sys.argv[1:5])
generation, owner_revision, alpha_revision, beta_revision = sys.argv[5:9]

async def target(scope, receive, send):
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})

async def request(core_id, directory, revision):
    messages = []
    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}
    async def send(message):
        messages.append(message)
    app = ManagedActivationMiddleware(
        target,
        directory,
        revision,
        shared_commit=(commit, core_id, owner_revision),
    )
    await app(
        {"type": "http", "method": "GET", "path": "/", "headers": []},
        receive,
        send,
    )
    return messages[0]["status"]

http = {
    "alpha": asyncio.run(request("alpha", alpha, alpha_revision)),
    "beta": asyncio.run(request("beta", beta, beta_revision)),
}
try:
    verifier = owner_admission(owner, generation, shared_commit_directory=commit)
    bridge = bool(verifier and verifier())
except (OSError, ValueError, TypeError):
    bridge = False
print(json.dumps({"bridge": bridge, "http": http}, sort_keys=True))
"""

    def assert_fenced():
        observed = run_fresh(
            admission_code,
            dirs["owner"],
            dirs["bridge-run"],
            dirs["alpha"],
            dirs["beta"],
            OWNER_GENERATION,
            OWNER_REVISION,
            CORE_REVISIONS["alpha"],
            CORE_REVISIONS["beta"],
        )
        assert observed.returncode == 0, observed.stderr
        assert json.loads(observed.stdout) == {
            "bridge": False,
            "http": {"alpha": 503, "beta": 503},
        }

    assert_fenced()
    write_shared_commit(
        dirs["bridge-run"],
        SharedCommitRecord("failed", OWNER_REVISION, ("alpha", "beta"), marker.transaction),
    )
    assert_fenced()

    if crash_after == "beta":
        write_shared_commit(
            dirs["bridge-run"],
            SharedCommitRecord("committed", OWNER_REVISION, ("alpha", "beta"), marker.transaction),
        )
        admitted = run_fresh(
            admission_code,
            dirs["owner"],
            dirs["bridge-run"],
            dirs["alpha"],
            dirs["beta"],
            OWNER_GENERATION,
            OWNER_REVISION,
            CORE_REVISIONS["alpha"],
            CORE_REVISIONS["beta"],
        )
        assert admitted.returncode == 0, admitted.stderr
        assert json.loads(admitted.stdout) == {
            "bridge": True,
            "http": {"alpha": 200, "beta": 200},
        }
