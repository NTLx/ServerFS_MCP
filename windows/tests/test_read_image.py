"""Native image content is separate from the unchanged binary resource channel."""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import hashlib
import struct
import zlib

import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.types import ImageContent

from helpers import call_error, call_success, error_code, make_server, registry_for
from serverfs_mcp.config import Settings
from serverfs_mcp.main import create_server
from test_mcp_http_wire_compat import _serve


def chunk(kind: bytes, payload: bytes) -> bytes:
    return (
        struct.pack(">I", len(payload))
        + kind
        + payload
        + struct.pack(">I", zlib.crc32(kind + payload))
    )


def png(
    *,
    width: int = 1,
    color: int = 6,
    scanlines: bytes | None = None,
    split_idat: bool = False,
) -> bytes:
    channels = {0: 1, 2: 3, 4: 2, 6: 4}[color]
    if scanlines is None:
        scanlines = b"\x00" + b"\xff" * (width * channels)
    compressed = zlib.compress(scanlines)
    if split_idat and len(compressed) > 1:
        midpoint = len(compressed) // 2
        image_data = chunk(b"IDAT", compressed[:midpoint]) + chunk(b"IDAT", compressed[midpoint:])
    else:
        image_data = chunk(b"IDAT", compressed)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, 1, 8, color, 0, 0, 0))
        + image_data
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


@pytest.mark.parametrize(
    ("color", "samples"),
    [
        (0, b"\x11"),
        (2, b"\x11\x22\x33"),
        (4, b"\x11\xff"),
        (6, b"\x11\x22\x33\xff"),
    ],
)
def test_supported_png_color_types_are_preserved(workdir, color, samples) -> None:
    data = png(color=color, scanlines=b"\x00" + samples)
    (workdir.container_path / "color.png").write_bytes(data)
    server = make_server(workdir, binary_transfer_enabled=True)

    async def call():
        return await server.call_tool(
            "read_image", {"workdir": "test", "path": "color.png"}
        )

    result = asyncio.run(call())
    assert not result.is_error
    assert len(result.content) == 1
    assert isinstance(result.content[0], ImageContent)
    assert result.content[0].mime_type == "image/png"
    assert base64.b64decode(result.content[0].data, validate=True) == data


def test_png_accepts_contiguous_split_idat_chunks(workdir) -> None:
    data = png(split_idat=True)
    (workdir.container_path / "split.png").write_bytes(data)
    server = make_server(workdir, binary_transfer_enabled=True)

    async def call():
        return await server.call_tool(
            "read_image", {"workdir": "test", "path": "split.png"}
        )

    result = asyncio.run(call())
    assert not result.is_error
    assert isinstance(result.content[0], ImageContent)
    assert base64.b64decode(result.content[0].data, validate=True) == data


@pytest.mark.parametrize(
    ("kind", "expected_code"),
    [
        ("bad_crc", "INVALID_IMAGE"),
        ("noncontiguous_idat", "INVALID_IMAGE"),
        ("unknown_chunk", "UNSUPPORTED_IMAGE_FORMAT"),
    ],
)
def test_png_chunk_integrity_and_order_are_enforced(workdir, kind, expected_code) -> None:
    if kind == "bad_crc":
        damaged = bytearray(png())
        damaged[-1] ^= 0x01
        data = bytes(damaged)
    else:
        compressed = zlib.compress(b"\x00\xff\x00\x00\xff")
        header = chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 6, 0, 0, 0))
        if kind == "noncontiguous_idat":
            midpoint = len(compressed) // 2
            data = (
                b"\x89PNG\r\n\x1a\n"
                + header
                + chunk(b"IDAT", compressed[:midpoint])
                + chunk(b"sRGB", b"\x00")
                + chunk(b"IDAT", compressed[midpoint:])
                + chunk(b"IEND", b"")
            )
        else:
            data = (
                b"\x89PNG\r\n\x1a\n"
                + header
                + chunk(b"vpAg", b"")
                + chunk(b"IDAT", compressed)
                + chunk(b"IEND", b"")
            )
    (workdir.container_path / "malformed.png").write_bytes(data)
    server = make_server(workdir, binary_transfer_enabled=True)
    args = {"workdir": "test", "path": "malformed.png"}
    assert error_code(call_error(server, "read_image", args)) == expected_code


def test_image_tool_is_absent_without_binary_authority(workdir) -> None:
    async def names():
        return {tool.name for tool in await make_server(workdir).list_tools()}

    assert not {"read_image", "download_binary_file", "upload_binary_file"} & asyncio.run(names())


def test_binary_surface_includes_image_without_replacing_existing_tools(workdir) -> None:
    async def names(enabled):
        server = make_server(workdir, binary_transfer_enabled=enabled)
        return {tool.name for tool in await server.list_tools()}

    base = asyncio.run(names(False))
    binary = asyncio.run(names(True))
    assert len(base) == 12
    assert binary == base | {"read_image", "download_binary_file", "upload_binary_file"}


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


@pytest.mark.parametrize(
    ("path", "code"),
    [
        ("id_rsa", "DENIED_PATH"),
        (".hidden.png", "HIDDEN_PATH_NOT_ALLOWED"),
        (".serverfs-tmp-probe.png", "RESERVED_PATH"),
    ],
)
def test_image_uses_existing_path_gate(workdir, path, code) -> None:
    server = make_server(workdir, binary_transfer_enabled=True)
    assert error_code(call_error(server, "read_image", {"workdir": "test", "path": path})) == code


def test_image_checks_selected_workdir_even_when_tool_is_registered(workdir) -> None:
    enabled_root = workdir.container_path.parent / "02"
    enabled_root.mkdir(exist_ok=True)
    enabled = dataclasses.replace(
        workdir,
        alias="enabled",
        legacy_slot=2,
        root=enabled_root,
        policy=dataclasses.replace(workdir.policy, binary_transfer_enabled=True),
    )
    (workdir.container_path / "pixel.png").write_bytes(png())
    server = create_server(Settings(), registry_for(workdir, enabled))
    args = {"workdir": "test", "path": "pixel.png"}
    assert error_code(call_error(server, "read_image", args)) == "BINARY_TRANSFER_DISABLED"


@pytest.mark.parametrize("mode", ["legacy", "2026-07-28"])
def test_image_and_preview_roundtrip_over_mcp_http(workdir, mode) -> None:
    data = png()
    (workdir.container_path / "pixel.png").write_bytes(data)
    target = workdir.container_path / "note.txt"
    target.write_bytes(b"before\n")
    server = make_server(workdir, read_write_access=True, binary_transfer_enabled=True)

    async def roundtrip(url):
        async with httpx2.AsyncClient(trust_env=False) as http:
            transport = streamable_http_client(url, http_client=http)
            async with Client(transport, mode=mode, raise_exceptions=True) as client:
                tools = await client.list_tools()
                assert {"read_image", "preview_edit_text_file"} <= {t.name for t in tools.tools}
                image = await client.call_tool(
                    "read_image", {"workdir": "test", "path": "pixel.png"}
                )
                assert not image.is_error and len(image.content) == 1
                assert isinstance(image.content[0], ImageContent)
                assert image.content[0].mime_type == "image/png"
                assert base64.b64decode(image.content[0].data, validate=True) == data
                assert image.structured_content["sha256"] == hashlib.sha256(data).hexdigest()
                args = {"workdir": "test", "path": "note.txt"}
                stat = await client.call_tool("stat_file", args)
                preview = await client.call_tool(
                    "preview_edit_text_file",
                    {
                        **args,
                        "expected_revision": stat.structured_content["revision"],
                        "edits": [{"old_text": "before", "new_text": "after"}],
                    },
                )
                assert not preview.is_error
                assert preview.structured_content["changed"]
                assert (
                    preview.structured_content["result_sha256"]
                    == hashlib.sha256(b"after\n").hexdigest()
                )
                assert target.read_bytes() == b"before\n"

    with _serve(server.streamable_http_app()) as (url, _):
        asyncio.run(roundtrip(url))
