"""Native Windows policy snapshot tests using disposable NTFS fixtures."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from serverfs_mcp.managed_policy_input import PolicyInputError, capture_candidate, capture_policy
from serverfs_mcp.native_config import parse_managed_config
from serverfs_mcp.native_endpoint import current_user_sid
from serverfs_mcp.windows_private_artifacts import protect_new_file

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="requires native Windows")


@pytest.fixture
def policy(tmp_path: Path) -> tuple[Path, str]:
    sid = current_user_sid()
    directory = tmp_path.resolve() / "policy"
    directory.mkdir()
    protect_new_file(directory, sid)
    path = directory / "serverfs.toml"
    path.write_text("[[workdirs]]\nalias = 'docs'\npath = 'C:/ServerFS-fixtures/docs'\n")
    protect_new_file(path, sid)
    return path, sid


def test_capture_atomic_editor_save(policy: tuple[Path, str]) -> None:
    path, sid = policy
    before = capture_policy(path.parent, sid=sid)
    replacement = path.with_name("new.toml")
    replacement.write_bytes(before.raw + b"read_only = false\n")
    protect_new_file(replacement, sid)
    replacement.replace(path)
    after = capture_policy(path.parent, sid=sid)
    assert before.directory_id == after.directory_id
    assert before.file_id != after.file_id
    assert parse_managed_config(before.raw)[0][0].read_only
    assert not parse_managed_config(after.raw)[0][0].read_only


def test_refuse_unprotected_file(policy: tuple[Path, str]) -> None:
    path, sid = policy
    path.unlink()
    path.write_bytes(b"unprotected")
    with pytest.raises(PolicyInputError):
        capture_policy(path.parent, sid=sid)


def test_refuse_hardlink(policy: tuple[Path, str]) -> None:
    path, sid = policy
    os.link(path, path.with_name("other"))
    with pytest.raises(PolicyInputError):
        capture_policy(path.parent, sid=sid)


def test_refuse_oversized(policy: tuple[Path, str]) -> None:
    path, sid = policy
    path.write_bytes(b"x" * (1024 * 1024 + 1))
    with pytest.raises(PolicyInputError):
        capture_policy(path.parent, sid=sid)


def test_refuse_redirected_directory(policy: tuple[Path, str]) -> None:
    path, sid = policy
    redirect = path.parent.parent / "redirect"
    subprocess.run(
        ["cmd.exe", "/d", "/c", "mklink", "/J", str(redirect), str(path.parent)],
        check=True,
        capture_output=True,
    )
    try:
        with pytest.raises(PolicyInputError):
            capture_policy(redirect, sid=sid)
    finally:
        redirect.rmdir()


def _set_workdir(path: Path, root: Path) -> None:
    path.write_text(f"[[workdirs]]\nalias = 'docs'\npath = '{root.as_posix()}'\n")


def test_candidate_detects_rebound_root(policy: tuple[Path, str]) -> None:
    path, sid = policy
    root = path.parent.parent / "data"
    root.mkdir()
    _set_workdir(path, root)
    before = capture_candidate(path.parent, protected_directories=(), sid=sid)
    root.rename(root.with_name("old-data"))
    root.mkdir()
    after = capture_candidate(path.parent, protected_directories=(), sid=sid)
    assert before.snapshot == after.snapshot
    assert before.root_chains != after.root_chains
    assert before != after


@pytest.mark.parametrize("which", ["ancestor", "inside", "same", "other-private"])
def test_candidate_refuses_control_plane_overlap(policy: tuple[Path, str], which: str) -> None:
    path, sid = policy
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
        capture_candidate(path.parent, protected_directories=(sibling,), sid=sid)


def test_candidate_refuses_non_directory(policy: tuple[Path, str]) -> None:
    path, sid = policy
    root = path.parent.parent / "not-dir"
    root.write_text("not a directory")
    _set_workdir(path, root)
    with pytest.raises(PolicyInputError):
        capture_candidate(path.parent, protected_directories=(), sid=sid)
