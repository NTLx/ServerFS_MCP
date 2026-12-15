"""Native image content is separate from the unchanged binary resource channel."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import struct
import zlib

import pytest
from mcp.types import ImageContent

from helpers import call_error, call_success, error_code, make_server


def chunk(kind: bytes, payload: bytes) -> bytes:
    return (
        struct.pack(">I", len(payload))
        + kind
        + payload
        + struct.pack(">I", zlib.crc32(kind + payload))
    )


def png(*, width: int = 1, scanlines: bytes = b"\x00\xff\x00\x00\xff") -> bytes:
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, 1, 8, 6, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(scanlines))
        + chunk(b"IEND", b"")
    )


def test_image_content_and_integrity_on_read_only_workdir(workdir) -> None:
    data = png()
    (workdir.container_path / "pixel.png").write_bytes(data)
    server = make_server(workdir, binary_transfer_enabled=True)
    args = {"workdir": "test", "path": "pixel.png"}

    async def call():
        return await server.call_tool("read_image", args)

    result = asyncio.run(call())
    assert not result.is_error
    assert len(result.content) == 1
    image = result.content[0]
    assert isinstance(image, ImageContent)
    assert image.mime_type == "image/png"
    assert base64.b64decode(image.data, validate=True) == data
    metadata = result.structured_content
    assert metadata["size"] == len(data)
    assert metadata["mime_type"] == "image/png"
    assert metadata["sha256"] == hashlib.sha256(data).hexdigest()
    assert metadata["revision"] == call_success(server, "stat_file", args)["revision"]


def test_image_tool_is_absent_without_binary_authority(workdir) -> None:
    async def names():
        return {tool.name for tool in await make_server(workdir).list_tools()}

    assert "read_image" not in asyncio.run(names())


@pytest.mark.parametrize(
    ("data", "code"),
    [
        (b"not a png", "INVALID_IMAGE"),
        (png()[:-1], "INVALID_IMAGE"),
        (png(scanlines=b"\x05\x00\x00\x00\x00"), "INVALID_IMAGE"),
        (png(scanlines=b"\x00" * 50), "INVALID_IMAGE"),
        (png(width=8193), "IMAGE_LIMIT_EXCEEDED"),
    ],
)
def test_invalid_or_excessive_image_is_refused(workdir, data, code) -> None:
    (workdir.container_path / "bad.png").write_bytes(data)
    server = make_server(workdir, binary_transfer_enabled=True)
    args = {"workdir": "test", "path": "bad.png"}
    assert error_code(call_error(server, "read_image", args)) == code


def test_image_uses_workdir_binary_ceiling(workdir) -> None:
    (workdir.container_path / "pixel.png").write_bytes(png())
    server = make_server(workdir, binary_transfer_enabled=True, max_binary_transfer_bytes=16)
    args = {"workdir": "test", "path": "pixel.png"}
    assert error_code(call_error(server, "read_image", args)) == "BINARY_FILE_TOO_LARGE"


def test_unsupported_suffix_does_not_relabel_bytes(workdir) -> None:
    (workdir.container_path / "pixel.jpg").write_bytes(png())
    server = make_server(workdir, binary_transfer_enabled=True)
    args = {"workdir": "test", "path": "pixel.jpg"}
    assert error_code(call_error(server, "read_image", args)) == "UNSUPPORTED_IMAGE_FORMAT"
