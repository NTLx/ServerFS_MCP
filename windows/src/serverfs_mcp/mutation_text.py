"""Platform-neutral text-mutation semantics shared by every backend kernel.

These are the pure decisions the mutation contract makes before any
platform object is touched: content encoding, edit validation/application,
and UTF-8/BOM/NUL decoding. They lived beside the Linux fdio walk in
mutations.py; extracting them keeps the Windows backend from re-implementing
them (a second text-semantics implementation is a defect, not a shortcut),
and this module must never import fdio, fcntl or the native extension.
"""

from __future__ import annotations

import difflib
import io
from typing import TYPE_CHECKING

from .errors import (
    BinaryContentError,
    BinaryFileError,
    EditConflictError,
    TooManyEditsError,
    UnsupportedTextEncodingError,
    WriteTooLargeError,
)

if TYPE_CHECKING:
    from .models import TextEdit

UTF8_BOM = b"\xef\xbb\xbf"


def utf8_size(text: str) -> int:
    try:
        return len(text.encode("utf-8"))
    except UnicodeEncodeError:
        raise BinaryContentError("text is not valid UTF-8") from None


def encode_new_content(content: str, max_write_bytes: int) -> bytes:
    if "\x00" in content:
        raise BinaryContentError()
    try:
        data = content.encode("utf-8")
    except UnicodeEncodeError:
        raise BinaryContentError("text is not valid UTF-8") from None
    if len(data) > max_write_bytes:
        raise WriteTooLargeError(f"content exceeds {max_write_bytes} bytes")
    return data


def validate_edits(edits: list[TextEdit], *, max_write_bytes: int, max_edits_per_call: int) -> None:
    if not edits:
        raise EditConflictError("no edits supplied")
    if len(edits) > max_edits_per_call:
        raise TooManyEditsError(f"at most {max_edits_per_call} edits per call")
    for edit in edits:
        # The source file is verified NUL-free, so a request that carries no
        # NUL cannot produce a binary result — and edit must not become the
        # one way to create a file no text channel can read again.
        if "\x00" in edit.old_text or "\x00" in edit.new_text:
            raise BinaryContentError()
    total = sum(utf8_size(e.old_text) + utf8_size(e.new_text) for e in edits)
    if total > max_write_bytes:
        raise WriteTooLargeError(f"edits exceed {max_write_bytes} bytes")


def apply_edits(text: str, edits: list[TextEdit], *, max_bytes: int | None = None) -> str:
    """Apply exact-match edits in order to the in-memory text.

    Nothing is written until every edit has been validated and applied, so
    one failing edit leaves the file untouched.
    """
    size = utf8_size(text) if max_bytes is not None else 0
    if max_bytes is not None and size > max_bytes:
        raise WriteTooLargeError("source exceeds the write limit")
    for edit in edits:
        old_text = edit.old_text
        if old_text == "" and (text != "" or edit.expected_count != 1):
            # the only legal empty match is filling a completely empty file
            raise EditConflictError("empty old_text is only allowed when the file is empty")
        found = text.count(old_text)
        if found != edit.expected_count:
            raise EditConflictError(f"expected {edit.expected_count} occurrence(s), found {found}")
        if max_bytes is not None:
            # Refuse amplification before allocating the replacement string.
            size += found * (utf8_size(edit.new_text) - utf8_size(old_text))
            if size > max_bytes:
                raise WriteTooLargeError("intermediate edit result exceeds the write limit")
        text = text.replace(old_text, edit.new_text)
    return text


def decode_text(data: bytes) -> tuple[str, bool]:
    """Decode a text file, hiding the physical BOM from the caller."""
    has_bom = data.startswith(UTF8_BOM)
    body = data[3:] if has_bom else data
    if b"\x00" in body:
        raise BinaryFileError()
    try:
        return body.decode("utf-8"), has_bom
    except UnicodeDecodeError:
        raise UnsupportedTextEncodingError() from None


def build_edit_payload(data: bytes, edits: list[TextEdit], *, max_write_bytes: int) -> bytes:
    """Build the exact UTF-8/BOM-preserving payload within the write budget."""
    if len(data) > max_write_bytes:
        raise WriteTooLargeError(f"file exceeds {max_write_bytes} bytes")
    text, has_bom = decode_text(data)
    bom = UTF8_BOM if has_bom else b""
    edited = apply_edits(text, edits, max_bytes=max_write_bytes - len(bom))
    return bom + edited.encode("utf-8")


def bounded_edit_diff(
    before: bytes, after: bytes, *, max_bytes: int, max_lines: int
) -> tuple[str, bool]:
    """Bound diff computation and returned text; never normalize the payload."""
    if before == after:
        return "", False
    # Avoid quadratic SequenceMatcher work and unbounded line lists.
    if len(before) + len(after) > 256 * 1024:
        return "", True
    original, had_bom = decode_text(before)
    edited = after[len(UTF8_BOM) if had_bom else 0 :].decode("utf-8")
    old_lines = list(io.StringIO(original))
    new_lines = list(io.StringIO(edited))
    if max(len(old_lines), len(new_lines)) > 2000 or len(old_lines) * len(new_lines) > 1_000_000:
        return "", True
    chunks: list[str] = []
    used_bytes = used_lines = 0
    for line in difflib.unified_diff(old_lines, new_lines, fromfile="before", tofile="after"):
        if not line.endswith("\n"):
            line += "\n\\ No newline at end of file\n"
        size = utf8_size(line)
        lines = line.count("\n")
        if used_bytes + size > max_bytes or used_lines + lines > max_lines:
            return "".join(chunks), True
        chunks.append(line)
        used_bytes += size
        used_lines += lines
    return "".join(chunks), False


__all__ = [
    "UTF8_BOM",
    "apply_edits",
    "bounded_edit_diff",
    "build_edit_payload",
    "decode_text",
    "encode_new_content",
    "utf8_size",
    "validate_edits",
]
