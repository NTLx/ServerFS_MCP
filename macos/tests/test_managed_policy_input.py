"""Native POSIX snapshot capture; no installed services."""

import os
import subprocess
from pathlib import Path

import pytest

from serverfs_mcp.managed_policy_input import PolicyInputError, capture_candidate, capture_policy
from serverfs_mcp.native_config import parse_managed_config


@pytest.fixture
def policy(tmp_path: Path) -> Path:
    directory = tmp_path.resolve() / "policy"
    directory.mkdir(mode=0o700)
    path = directory / "serverfs.toml"
    path.write_text('[[workdirs]]\nalias = "docs"\npath = "/srv/docs"\n')
    path.chmod(0o600)
    return path


def test_capture_atomic_editor_save(policy: Path) -> None:
    before = capture_policy(policy.parent)
    replacement = policy.with_name("new.toml")
    replacement.write_bytes(before.raw + b"read_only = false\n")
    replacement.chmod(0o600)
    replacement.replace(policy)
    after = capture_policy(policy.parent)
    assert before.directory_id == after.directory_id
    assert before.file_id != after.file_id
    assert parse_managed_config(before.raw)[0][0].read_only
    assert not parse_managed_config(after.raw)[0][0].read_only


@pytest.mark.parametrize("mode", [0o644, 0o666])
def test_refuse_untrusted_file_mode(policy: Path, mode: int) -> None:
    policy.chmod(mode)
    with pytest.raises(PolicyInputError):
        capture_policy(policy.parent)


def test_refuse_untrusted_directory(policy: Path) -> None:
    policy.parent.chmod(0o755)
    with pytest.raises(PolicyInputError):
        capture_policy(policy.parent)


def test_refuse_linked_file_and_directory(policy: Path) -> None:
    target = policy.with_name("target")
    policy.rename(target)
    policy.symlink_to(target)
    with pytest.raises(PolicyInputError):
        capture_policy(policy.parent)
    link = policy.parent.parent / "redirect"
    link.symlink_to(policy.parent, target_is_directory=True)
    with pytest.raises(PolicyInputError):
        capture_policy(link)


def test_refuse_hardlink(policy: Path) -> None:
    os.link(policy, policy.with_name("other"))
    with pytest.raises(PolicyInputError):
        capture_policy(policy.parent)


def test_refuse_fifo(policy: Path) -> None:
    policy.unlink()
    os.mkfifo(policy, 0o600)
    with pytest.raises(PolicyInputError):
        capture_policy(policy.parent)


def test_refuse_oversized(policy: Path) -> None:
    policy.write_bytes(b"x" * (1024 * 1024 + 1))
    with pytest.raises(PolicyInputError):
        capture_policy(policy.parent)


def test_refuse_acl_allow_even_with_private_mode(policy: Path) -> None:
    subprocess.run(
        ["/bin/chmod", "+a", "everyone allow read", str(policy)],
        check=True,
        capture_output=True,
    )
    assert policy.stat().st_mode & 0o777 == 0o600
    with pytest.raises(PolicyInputError, match="ACL"):
        capture_policy(policy.parent)


def test_deny_only_acl_does_not_expand_access(policy: Path) -> None:
    subprocess.run(
        ["/bin/chmod", "+a", "everyone deny delete", str(policy.parent)],
        check=True,
        capture_output=True,
    )
    assert capture_policy(policy.parent).raw == policy.read_bytes()


def _set_workdir(path: Path, root: Path) -> None:
    path.write_text(f"[[workdirs]]\nalias = 'docs'\npath = '{root.as_posix()}'\n")


def test_candidate_detects_rebound_root(policy: Path) -> None:
    path = policy
    root = path.parent.parent / "data"
    root.mkdir()
    _set_workdir(path, root)
    before = capture_candidate(path.parent, protected_directories=())
    root.rename(root.with_name("old-data"))
    root.mkdir()
    after = capture_candidate(path.parent, protected_directories=())
    assert before.snapshot == after.snapshot
    assert before.root_chains != after.root_chains
    assert before != after


@pytest.mark.parametrize("which", ["ancestor", "inside", "same", "other-private"])
def test_candidate_refuses_control_plane_overlap(policy: Path, which: str) -> None:
    path = policy
    sibling = path.parent.parent / "private-state"
    sibling.mkdir()
    inside = path.parent / "data"
    inside.mkdir()
    root = {
        "ancestor": path.parent.parent,
        "inside": inside,
        "same": path.parent,
        "other-private": sibling,
    }[which]
    _set_workdir(path, root)
    with pytest.raises(PolicyInputError, match="overlaps"):
        capture_candidate(path.parent, protected_directories=(sibling,))


def test_candidate_refuses_non_directory(policy: Path) -> None:
    path = policy
    root = path.parent.parent / "not-dir"
    root.write_text("not a directory")
    _set_workdir(path, root)
    with pytest.raises(PolicyInputError):
        capture_candidate(path.parent, protected_directories=())
