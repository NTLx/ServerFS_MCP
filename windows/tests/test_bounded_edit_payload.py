"""Bounded exact edits: shared semantics within each independent platform."""

from __future__ import annotations

import pytest

from serverfs_mcp.errors import EditConflictError, WriteTooLargeError
from serverfs_mcp.models import TextEdit
from serverfs_mcp.mutation_text import build_edit_payload


def test_amplification_is_refused_before_replace() -> None:
    edits = [TextEdit(old_text="a", new_text="b" * 40, expected_count=64)]
    with pytest.raises(WriteTooLargeError):
        build_edit_payload(b"a" * 64, edits, max_write_bytes=128)


def test_intermediate_result_is_bounded_even_if_later_edit_shrinks_it() -> None:
    edits = [
        TextEdit(old_text="a", new_text="bb", expected_count=64),
        TextEdit(old_text="bb", new_text="c", expected_count=64),
    ]
    with pytest.raises(WriteTooLargeError):
        build_edit_payload(b"a" * 64, edits, max_write_bytes=64)


def test_bom_crlf_and_utf8_byte_budget() -> None:
    before = b"\xef\xbb\xbf" + "a\r\n".encode()
    edits = [TextEdit(old_text="a", new_text="é")]
    assert build_edit_payload(before, edits, max_write_bytes=7) == (
        b"\xef\xbb\xbf" + "é\r\n".encode()
    )
    with pytest.raises(WriteTooLargeError):
        build_edit_payload(before, edits, max_write_bytes=6)


def test_exact_count_refusal_is_preserved() -> None:
    with pytest.raises(EditConflictError):
        build_edit_payload(
            b"aa", [TextEdit(old_text="a", new_text="b")], max_write_bytes=16
        )
