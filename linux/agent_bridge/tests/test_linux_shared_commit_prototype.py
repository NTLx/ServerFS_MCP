"""Shared commit crash matrix. Native file/process evidence, synthetic services."""

from __future__ import annotations

import json
import signal
import subprocess
import sys
from pathlib import Path

import pytest
from serverfs_mcp.managed_activation import ActivationRecord, hold_activation

import _linux_shared_commit_prototype as shared

HELPER = Path(shared.__file__).resolve()


def run(root, operation, *args):
    return subprocess.run(
        [sys.executable, "-B", str(HELPER), operation, str(root), *args],
        capture_output=True,
        text=True,
        timeout=20,
        close_fds=True,
    )


@pytest.fixture
def root(tmp_path):
    directory = tmp_path.resolve() / "topology"
    directory.mkdir(mode=0o700)
    for member in shared.MEMBERS:
        (directory / member).mkdir(mode=0o700)
    (directory / "product-commit").mkdir(mode=0o700)
    result = run(directory, "init")
    assert result.returncode == 0, result.stderr
    return directory


def observe(root):
    result = run(root, "probe")
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def admitted(result, mode, generation):
    return tuple(m for m in shared.MEMBERS if result[mode][generation][m])


@pytest.mark.parametrize(
    ("point", "new_members"),
    [
        ("applied-owner", ("owner",)),
        ("applied-alpha", ("alpha", "owner")),
        ("applied-beta", shared.MEMBERS),
    ],
)
def test_existing_partial_commit_counterexample(root, point, new_members):
    result = run(root, "advance", point, "baseline")
    assert result.returncode == -signal.SIGKILL, result.stderr
    observed = observe(root)
    assert admitted(observed, "baseline", shared.NEW) == new_members
    assert admitted(observed, "guarded", shared.NEW) == ()
    print(f"BASELINE_CRASH={point}:ADMITTED={','.join(new_members)}", flush=True)


@pytest.mark.parametrize(
    ("point", "expected_old", "expected_new", "code"),
    [
        ("before-pending", True, False, -signal.SIGKILL),
        ("before-rename-pending", True, False, -signal.SIGKILL),
        ("after-rename-pending", False, False, -signal.SIGKILL),
        ("after-pending", False, False, -signal.SIGKILL),
        ("blocked-alpha", False, False, -signal.SIGKILL),
        ("blocked-beta", False, False, -signal.SIGKILL),
        ("blocked-owner", False, False, -signal.SIGKILL),
        ("during-publication", False, False, -signal.SIGKILL),
        ("authorized-owner", False, False, -signal.SIGKILL),
        ("authorized-alpha", False, False, -signal.SIGKILL),
        ("authorized-beta", False, False, -signal.SIGKILL),
        ("after-rename-applied-owner", False, False, -signal.SIGKILL),
        ("applied-owner", False, False, -signal.SIGKILL),
        ("applied-alpha", False, False, -signal.SIGKILL),
        ("after-rename-applied-beta", False, False, -signal.SIGKILL),
        ("applied-beta", False, False, -signal.SIGKILL),
        ("before-commit", False, False, -signal.SIGKILL),
        ("before-rename-committed", False, False, -signal.SIGKILL),
        # All participant journals have been fsynced before final marker rename.
        # A complete visible marker is the same-boot commit point; this does
        # NOT establish power-loss persistence of the final directory entry.
        ("after-rename-committed", False, True, -signal.SIGKILL),
        ("after-commit", False, True, -signal.SIGKILL),
        ("publication-error", False, False, 3),
        ("fsync-error-pending", False, False, 3),
        ("fsync-error-committed", False, False, 3),
        ("complete", False, True, 0),
    ],
)
def test_guarded_crash_matrix(root, point, expected_old, expected_new, code):
    result = run(root, "advance", point, "guarded")
    assert result.returncode == code, (result.stdout, result.stderr)
    before = {
        path: path.read_bytes()
        for path in [
            root / "owner" / shared.MARKER,
            *(root / m / "activation.json" for m in shared.MEMBERS),
        ]
    }
    observed = observe(root)
    assert admitted(observed, "guarded", shared.OLD) == (shared.MEMBERS if expected_old else ())
    assert admitted(observed, "guarded", shared.NEW) == (shared.MEMBERS if expected_new else ())
    assert all(path.read_bytes() == content for path, content in before.items())
    print(
        f"SHARED_CRASH={point}:OLD={int(expected_old)}:NEW={int(expected_new)}",
        flush=True,
    )


@pytest.mark.parametrize(
    "damage",
    ["missing", "duplicate", "truncated", "foreign", "replay", "journal", "directory", "lock"],
)
def test_committed_marker_damage_refuses_every_member(root, damage):
    marker = root / "owner" / shared.MARKER
    old = marker.read_bytes()
    assert run(root, "advance", "complete", "guarded").returncode == 0
    if damage == "missing":
        marker.unlink()
    elif damage == "duplicate":
        marker.write_text('{"schema":1,"schema":1}')
    elif damage == "truncated":
        marker.write_bytes(b'{"schema":1')
    elif damage == "foreign":
        value = json.loads(marker.read_bytes())
        value["revisions"].pop("beta")
        marker.write_text(json.dumps(value))
    elif damage == "replay":
        marker.write_bytes(old)
    elif damage == "journal":
        (root / "beta" / "activation.json").unlink()
    elif damage == "directory":
        beta = root / "beta"
        beta.rename(root / "old-beta")
        beta.mkdir(mode=0o700)
        for name in ("activation.json", "activation.lock"):
            path = beta / name
            path.write_bytes((root / "old-beta" / name).read_bytes())
            path.chmod(0o600)
    elif damage == "lock":
        (root / "beta" / "activation.lock").chmod(0o644)
    observed = observe(root)
    assert admitted(observed, "guarded", shared.OLD) == ()
    assert admitted(observed, "guarded", shared.NEW) == ()


def test_live_writer_refuses_ordinary_admission(root):
    with hold_activation(root / "beta"):
        observed = observe(root)
        assert admitted(observed, "baseline", shared.OLD) == shared.MEMBERS
        assert admitted(observed, "guarded", shared.OLD) == ()
    assert admitted(observe(root), "guarded", shared.OLD) == shared.MEMBERS


def test_unrelated_journal_unchanged(root):
    unrelated = root / "unrelated"
    unrelated.mkdir(mode=0o700)
    with hold_activation(unrelated) as write:
        write(ActivationRecord("applied", "e" * 64, "f" * 32))
    before = (unrelated / "activation.json").read_bytes()
    assert run(root, "advance", "applied-alpha", "guarded").returncode == -signal.SIGKILL
    assert (unrelated / "activation.json").read_bytes() == before
    assert not (unrelated / shared.MARKER).exists()
