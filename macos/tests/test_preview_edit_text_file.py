"""Public MCP preview acceptance on the owning native kernel."""

from __future__ import annotations

import hashlib
import os

import pytest

from helpers import call_error, call_success, error_code, make_server
from serverfs_mcp.mutation_text import bounded_edit_diff


def test_preview_and_actual_edit_agree(workdir) -> None:
    server = make_server(workdir, read_write_access=True)
    target = workdir.container_path / "preview.txt"
    original = b"\xef\xbb\xbfa\r\nb\r\n"
    target.write_bytes(original)
    args = {"workdir": "test", "path": "preview.txt"}
    revision = call_success(server, "stat_file", args)["revision"]
    edit_args = {
        **args,
        "expected_revision": revision,
        "edits": [{"old_text": "a", "new_text": "é"}],
    }
    before_entries = sorted(p.name for p in target.parent.iterdir())
    preview = call_success(server, "preview_edit_text_file", edit_args)
    assert preview["changed"] is True
    assert preview["diff_truncated"] is False
    assert "-a\r\n" in preview["diff"]
    assert "+é\r\n" in preview["diff"]
    assert target.read_bytes() == original
    assert sorted(p.name for p in target.parent.iterdir()) == before_entries
    assert call_success(server, "stat_file", args)["revision"] == revision
    result = call_success(server, "edit_text_file", edit_args)
    payload = target.read_bytes()
    assert payload == b"\xef\xbb\xbf" + "é\r\nb\r\n".encode()
    assert preview["bytes_after"] == result["bytes_after"] == len(payload)
    assert preview["result_sha256"] == hashlib.sha256(payload).hexdigest()
    error = call_error(server, "preview_edit_text_file", edit_args)
    assert error_code(error) == "REVISION_CONFLICT"


def test_preview_requires_write_authority(workdir) -> None:
    server = make_server(workdir)
    args = {
        "workdir": "test",
        "path": "absent.txt",
        "expected_revision": "stale",
        "edits": [{"old_text": "a", "new_text": "b"}],
    }
    assert error_code(call_error(server, "preview_edit_text_file", args)) == "WORKDIR_READ_ONLY"


def test_diff_output_and_computation_are_bounded() -> None:
    assert bounded_edit_diff(b"a\n", b"a\n", max_bytes=1, max_lines=1) == ("", False)
    diff, truncated = bounded_edit_diff(b"a\n", b"b\n", max_bytes=8, max_lines=1)
    assert truncated
    assert len(diff.encode()) <= 8
    result = bounded_edit_diff(b"a\n" * 2000, b"b\n" * 2000, max_bytes=100, max_lines=10)
    assert result == ("", True)


@pytest.mark.parametrize(
    ("path", "code"),
    [
        ("id_rsa", "DENIED_PATH"),
        (".notes", "HIDDEN_PATH_NOT_ALLOWED"),
        (".serverfs-tmp-probe", "RESERVED_PATH"),
    ],
)
def test_preview_uses_existing_path_gate(workdir, path, code) -> None:
    server = make_server(workdir, read_write_access=True)
    args = {
        "workdir": "test",
        "path": path,
        "expected_revision": "stale",
        "edits": [{"old_text": "a", "new_text": "b"}],
    }
    assert error_code(call_error(server, "preview_edit_text_file", args)) == code


def test_preview_refuses_hardlink_and_leaves_both_names(workdir) -> None:
    source = workdir.container_path / "a.txt"
    other = workdir.container_path / "b.txt"
    source.write_bytes(b"a")
    os.link(source, other)
    server = make_server(workdir, read_write_access=True)
    args = {"workdir": "test", "path": "a.txt"}
    revision = call_success(server, "stat_file", args)["revision"]
    args.update(expected_revision=revision, edits=[{"old_text": "a", "new_text": "b"}])
    error = call_error(server, "preview_edit_text_file", args)
    assert error_code(error) == "MULTIPLE_HARDLINKS_NOT_SUPPORTED"
    assert source.read_bytes() == other.read_bytes() == b"a"
    assert source.stat().st_ino == other.stat().st_ino


@pytest.mark.parametrize(
    ("original", "old", "new", "limit", "code"),
    [
        (b"aa", "a", "b", 32, "EDIT_CONFLICT"),
        (b"\xff", "a", "b", 32, "UNSUPPORTED_TEXT_ENCODING"),
        (b"a\x00", "a", "b", 32, "BINARY_FILE"),
        (b"aaaa", "aaaa", "b" * 32, 32, "WRITE_TOO_LARGE"),
    ],
)
def test_preview_refusal_does_not_modify_file(workdir, original, old, new, limit, code):
    target = workdir.container_path / "a.txt"
    target.write_bytes(original)
    server = make_server(workdir, read_write_access=True, max_write_bytes=limit)
    args = {"workdir": "test", "path": "a.txt"}
    revision = call_success(server, "stat_file", args)["revision"]
    edit_args = {
        **args,
        "expected_revision": revision,
        "edits": [{"old_text": old, "new_text": new}],
    }
    assert error_code(call_error(server, "preview_edit_text_file", edit_args)) == code
    assert target.read_bytes() == original
    assert call_success(server, "stat_file", args)["revision"] == revision


def test_noop_preview_and_stale_commit(workdir) -> None:
    target = workdir.container_path / "a.txt"
    target.write_bytes(b"a\n")
    server = make_server(workdir, read_write_access=True)
    args = {"workdir": "test", "path": "a.txt"}
    revision = call_success(server, "stat_file", args)["revision"]
    edit_args = {
        **args,
        "expected_revision": revision,
        "edits": [{"old_text": "a", "new_text": "a"}],
    }
    result = call_success(server, "preview_edit_text_file", edit_args)
    assert not result["changed"]
    assert result["diff"] == "" and not result["diff_truncated"]
    target.write_bytes(b"external update\n")
    assert error_code(call_error(server, "edit_text_file", edit_args)) == "REVISION_CONFLICT"
    assert target.read_bytes() == b"external update\n"
