"""Public MCP preview acceptance on the owning native kernel."""

from __future__ import annotations

import hashlib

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
