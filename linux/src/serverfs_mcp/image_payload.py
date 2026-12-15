"""Narrow, bounded PNG validation for native MCP image delivery.

No pixel decoding, resizing, remote fetching, compressed metadata, or format
guessing beyond the existing binary MIME and a verified PNG byte stream.
"""

from __future__ import annotations

import struct
import zlib

from .binary_payload import BinaryRead, BinaryTransferError

MAX_IMAGE_BYTES = 8 * 1024 * 1024
_MAX_INFLATED_BYTES = 32 * 1024 * 1024
_MAX_PIXELS = 8 * 1024 * 1024
_MAX_DIMENSION = 8192
_MAX_CHUNKS = 4096
_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_CHANNELS = {0: 1, 2: 3, 4: 2, 6: 4}


def _invalid() -> BinaryTransferError:
    return BinaryTransferError("INVALID_IMAGE", "malformed PNG image")


def _unsupported() -> BinaryTransferError:
    return BinaryTransferError(
        "UNSUPPORTED_IMAGE_FORMAT",
        "image channel accepts non-interlaced 8-bit grayscale/RGB/RGBA PNG; use binary download",
    )


def _limit() -> BinaryTransferError:
    return BinaryTransferError("IMAGE_LIMIT_EXCEEDED", "image exceeds validation limits")


def _check_metadata(kind: bytes, payload: memoryview, color: int) -> None:
    # Only uncompressed, fixed-size color/physical metadata. In particular,
    # ICC profiles, compressed text, animation and unknown chunks are refused.
    if kind == b"sRGB":
        valid = len(payload) == 1 and payload[0] <= 3
    elif kind == b"gAMA":
        valid = len(payload) == 4 and int.from_bytes(payload) > 0
    elif kind == b"cHRM":
        valid = len(payload) == 32
    elif kind == b"pHYs":
        valid = len(payload) == 9 and payload[8] <= 1
    elif kind == b"sBIT":
        valid = len(payload) == _CHANNELS[color] and all(1 <= n <= 8 for n in payload)
    elif kind in (b"tRNS", b"bKGD"):
        if kind == b"tRNS" and color not in (0, 2):
            raise _invalid()
        channels = 1 if color in (0, 4) else 3
        valid = len(payload) == channels * 2 and all(
            payload[index] == 0 for index in range(0, len(payload), 2)
        )
    else:
        raise _unsupported()
    if not valid:
        raise _invalid()


def validate_png(binary: BinaryRead) -> None:
    """Validate the original byte stream under a fixed resource ceiling."""
    if binary.mime_type != "image/png":
        raise _unsupported()
    data = binary.data
    if len(data) > MAX_IMAGE_BYTES:
        raise _limit()
    if not data.startswith(_SIGNATURE):
        raise _invalid()

    view = memoryview(data)
    offset = len(_SIGNATURE)
    color = width = height = row_size = expected = 0
    seen: set[bytes] = set()
    compressed: list[memoryview] = []
    ended = False
    for index in range(_MAX_CHUNKS):
        if offset + 12 > len(view):
            raise _invalid()
        size, kind = struct.unpack_from(">I4s", view, offset)
        end = offset + 12 + size
        if end > len(view):
            raise _invalid()
        payload = view[offset + 8 : end - 4]
        crc = struct.unpack_from(">I", view, end - 4)[0]
        if zlib.crc32(view[offset + 4 : end - 4]) != crc:
            raise _invalid()
        offset = end
        if index == 0:
            if kind != b"IHDR" or size != 13:
                raise _invalid()
            width, height, depth, color, compression, filtering, interlace = struct.unpack(
                ">IIBBBBB", payload
            )
            if not width or not height:
                raise _invalid()
            if depth != 8 or color not in _CHANNELS or interlace != 0:
                raise _unsupported()
            if compression != 0 or filtering != 0:
                raise _invalid()
            if (
                width > _MAX_DIMENSION
                or height > _MAX_DIMENSION
                or width * height > _MAX_PIXELS
            ):
                raise _limit()
            row_size = width * _CHANNELS[color] + 1
            expected = row_size * height
            if expected > _MAX_INFLATED_BYTES:
                raise _limit()
        elif kind == b"IDAT":
            compressed.append(payload)
        elif kind == b"IEND":
            if size or not compressed or offset != len(view):
                raise _invalid()
            ended = True
            break
        else:
            # This narrow subset accepts metadata only before contiguous IDAT.
            if kind == b"IHDR" or kind in seen or compressed:
                raise _invalid()
            _check_metadata(kind, payload, color)
        seen.add(kind)
    if not ended:
        raise _limit()
    try:
        inflater = zlib.decompressobj()
        scanlines = inflater.decompress(b"".join(compressed), expected + 1)
    except zlib.error:
        raise _invalid() from None
    if (
        len(scanlines) != expected
        or not inflater.eof
        or inflater.unused_data
        or inflater.unconsumed_tail
        or any(value > 4 for value in scanlines[::row_size])
    ):
        raise _invalid()
