"""Executed evidence for the wheel-release helper (tag-only workflow logic).

The workflow itself can only run on a release tag, so its two non-trivial
gates -- METADATA-authoritative version matching and the paired-marker
release-notes rewrite -- are unit-tested here for every push:
version normalization against real wheel filenames (the pitfall that
filename-position parsing misread ``cp312``/``py3`` as versions), and the
full notes matrix: human text before/after the block, empty body, re-run
idempotence, digest replacement and fail-closed orphan markers.
"""

from __future__ import annotations

import importlib.util
import io
import sys
import tempfile
import zipfile
from contextlib import redirect_stderr
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "wheel_release",
    Path(__file__).resolve().parents[1] / "deployment" / "native" / "wheel_release.py",
)
assert _SPEC and _SPEC.loader
wheel_release = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = wheel_release  # dataclass resolution needs a registered module
_SPEC.loader.exec_module(wheel_release)

START = wheel_release.MARKER_START
END = wheel_release.MARKER_END

BLOCK_ARGS = {
    "product_name": "serverfs_mcp-0.10.0-py3-none-any.whl",
    "product_url": "https://github.com/o/r/releases/download/v0.10.0/serverfs_mcp-0.10.0-py3-none-any.whl",
    "product_sha": "a" * 64,
    "bridge_name": "serverfs_agent_bridge-0.11.0-py3-none-any.whl",
    "bridge_url": "https://github.com/o/r/releases/download/v0.11.0/serverfs_agent_bridge-0.11.0-py3-none-any.whl",
    "bridge_sha": "c" * 64,
    "native_name": "serverfs_windows_native-0.11.0-cp312-abi3-win_amd64.whl",
    "native_url": "https://github.com/o/r/releases/download/v0.11.0/serverfs_windows_native-0.11.0-cp312-abi3-win_amd64.whl",
    "native_sha": "b" * 64,
}


def make_wheel(directory: Path, filename: str, *, name: str, version: str) -> Path:
    wheel = directory / filename
    with zipfile.ZipFile(wheel, "w") as bundle:
        metadata = f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n"
        bundle.writestr(f"{name.replace('-', '_')}-{version}.dist-info/METADATA", metadata)
    return wheel


def gate_main(tag: str, *wheels: Path) -> int:
    argv = ["version-gate", "--tag", tag]
    for wheel in wheels:
        argv += ["--wheel", str(wheel)]
    with redirect_stderr(io.StringIO()):
        return wheel_release.main(argv)


def notes_main(body: str, **overrides: str) -> tuple[int, str]:
    """Run notes-update with full block args (overridable) in a scratch dir."""
    args = {**BLOCK_ARGS, **overrides}
    with tempfile.TemporaryDirectory() as scratch:
        body_file = Path(scratch) / "body.md"
        out_file = Path(scratch) / "out.md"
        body_file.write_text(body, encoding="utf-8")
        argv = ["notes-update", "--body-file", str(body_file), "--out-file", str(out_file)]
        flags = {
            "product_name": "--product-name",
            "product_url": "--product-url",
            "product_sha": "--product-sha",
            "bridge_name": "--bridge-name",
            "bridge_url": "--bridge-url",
            "bridge_sha": "--bridge-sha",
            "native_name": "--native-name",
            "native_url": "--native-url",
            "native_sha": "--native-sha",
        }
        for key, flag in flags.items():
            argv += [flag, args[key]]
        with redirect_stderr(io.StringIO()):
            code = wheel_release.main(argv)
        result = out_file.read_text(encoding="utf-8") if out_file.exists() else ""
    return code, result


class TestVersionGate:
    def test_real_abi3_filename_is_read_by_metadata_not_position(self, tmp_path: Path) -> None:
        # The regression this replaces: splitting the file name on '-' yields
        # 'cp312'/'py3' at index 2, not the version.
        native = make_wheel(
            tmp_path,
            "serverfs_windows_native-0.10.0-cp312-abi3-win_amd64.whl",
            name="serverfs-windows-native",
            version="0.10.0",
        )
        product = make_wheel(
            tmp_path, "serverfs_mcp-0.10.0-py3-none-any.whl", name="serverfs-mcp", version="0.10.0"
        )
        assert gate_main("v0.10.0", native, product) == 0

    @pytest.mark.parametrize(
        ("tag", "metadata_version"),
        [
            ("v0.10.0", "0.10.0"),
            ("v0.10.0b1", "0.10.0b1"),
            ("v0.10.0-rc1", "0.10.0rc1"),
            ("v0.10.0-dev", "0.10.0.dev0"),
            ("V0.10.0+a390c16", "0.10.0"),
        ],
    )
    def test_accepted_tag_shapes(self, tmp_path: Path, tag: str, metadata_version: str) -> None:
        wheel = make_wheel(tmp_path, "x-1.whl", name="serverfs-mcp", version=metadata_version)
        assert gate_main(tag, wheel) == 0

    def test_crlf_shell_member_fails(self, tmp_path: Path) -> None:
        wheel = make_wheel(tmp_path, "crlf.whl", name="serverfs-mcp", version="0.25.0")
        with zipfile.ZipFile(wheel, "a") as bundle:
            bundle.writestr("serverfs_mcp/build.sh", b"#!/bin/bash\r\nset -euo pipefail\r\n")
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            result = wheel_release.main(["version-gate", "--tag", "v0.25.0", "--wheel", str(wheel)])
        assert result == wheel_release.EXIT_VERSION_MISMATCH
        diagnostic = "shell script member serverfs_mcp/build.sh contains CRLF line endings"
        assert diagnostic in stderr.getvalue()

    def test_lf_shell_member_passes(self, tmp_path: Path) -> None:
        wheel = make_wheel(tmp_path, "lf.whl", name="serverfs-mcp", version="0.25.0")
        with zipfile.ZipFile(wheel, "a") as bundle:
            bundle.writestr("serverfs_mcp/build.sh", b"#!/bin/bash\nset -euo pipefail\n")
        assert gate_main("v0.25.0", wheel) == 0

    def test_mismatched_versions_fail(self, tmp_path: Path) -> None:
        good = make_wheel(tmp_path, "a.whl", name="serverfs-mcp", version="0.10.0")
        stale = make_wheel(tmp_path, "b.whl", name="serverfs-windows-native", version="0.9.0")
        assert gate_main("v0.10.0", good, stale) == wheel_release.EXIT_VERSION_MISMATCH

    def test_missing_metadata_fails_closed(self, tmp_path: Path) -> None:
        hollow = tmp_path / "empty.whl"
        with zipfile.ZipFile(hollow, "w") as bundle:
            bundle.writestr("README.txt", "nothing")
        assert gate_main("v0.10.0", hollow) == wheel_release.EXIT_VERSION_MISMATCH

    def test_three_wheel_release_gate(self, tmp_path: Path) -> None:
        """The v0.11 release contract: all three distribution wheels must match the tag."""
        product = make_wheel(
            tmp_path, "serverfs_mcp-0.11.0-py3-none-any.whl", name="serverfs-mcp", version="0.11.0"
        )
        bridge = make_wheel(
            tmp_path,
            "serverfs_agent_bridge-0.11.0-py3-none-any.whl",
            name="serverfs-agent-bridge",
            version="0.11.0",
        )
        native = make_wheel(
            tmp_path,
            "serverfs_windows_native-0.11.0-cp312-abi3-win_amd64.whl",
            name="serverfs-windows-native",
            version="0.11.0",
        )
        assert gate_main("v0.11.0", product, bridge, native) == 0

    def test_one_stale_wheel_fails_the_three_wheel_gate(self, tmp_path: Path) -> None:
        """Non-vacuity for the three-wheel contract: a single stale wheel fails the gate."""
        product = make_wheel(
            tmp_path, "serverfs_mcp-0.11.0-py3-none-any.whl", name="serverfs-mcp", version="0.11.0"
        )
        stale_bridge = make_wheel(
            tmp_path,
            "serverfs_agent_bridge-0.9.0-py3-none-any.whl",
            name="serverfs-agent-bridge",
            version="0.9.0",
        )
        native = make_wheel(
            tmp_path,
            "serverfs_windows_native-0.11.0-cp312-abi3-win_amd64.whl",
            name="serverfs-windows-native",
            version="0.11.0",
        )
        assert (
            gate_main("v0.11.0", product, stale_bridge, native)
            == wheel_release.EXIT_VERSION_MISMATCH
        )


@pytest.mark.parametrize(
    ("platform", "dist", "tag"),
    [
        ("windows", "serverfs_mcp", "py3-none-win_amd64"),
        ("windows", "serverfs_agent_bridge", "py3-none-win_amd64"),
        ("windows", "serverfs_windows_native", "cp312-abi3-win_amd64"),
        ("macos", "serverfs_mcp", "py3-none-macosx_27_0_arm64"),
        ("macos", "serverfs_agent_bridge", "py3-none-macosx_27_0_arm64"),
        ("linux-x86_64", "serverfs_mcp", "py3-none-linux_x86_64"),
        ("linux-aarch64", "serverfs_agent_bridge", "py3-none-linux_aarch64"),
    ],
)
def test_platform_wheel_gate(tmp_path, platform, dist, tag):
    wheel = make_wheel(
        tmp_path, f"{dist}-0.27.0-{tag}.whl", name=dist.replace("_", "-"), version="0.27.0"
    )
    with zipfile.ZipFile(wheel, "a") as bundle:
        bundle.writestr(f"{dist}-0.27.0.dist-info/WHEEL", f"Wheel-Version: 1.0\nTag: {tag}\n")
    assert wheel_release.cmd_version_gate("v0.27.0", [wheel], platform) == 0


@pytest.mark.parametrize(
    ("filename_tag", "metadata_tags"),
    [
        ("py3-none-any", ["py3-none-win_amd64"]),
        ("py3-none-macosx_27_0_arm64", ["py3-none-macosx_27_0_arm64"]),
        ("py3-none-win_amd64", ["py3-none-any"]),
        ("py3-none-win_amd64", ["py3-none-win_amd64", "py3-none-any"]),
        ("py3-none-win_amd64", []),
        ("py3-none-win_amd64", None),
    ],
)
def test_windows_wheel_gate_refuses_wrong_or_ambiguous_platform(tmp_path, filename_tag, metadata_tags):
    wheel = make_wheel(
        tmp_path,
        f"serverfs_mcp-0.27.0-{filename_tag}.whl",
        name="serverfs-mcp",
        version="0.27.0",
    )
    if metadata_tags is not None:
        with zipfile.ZipFile(wheel, "a") as bundle:
            bundle.writestr(
                "serverfs_mcp-0.27.0.dist-info/WHEEL",
                "Wheel-Version: 1.0\n" + "".join(f"Tag: {tag}\n" for tag in metadata_tags),
            )
    assert (
        wheel_release.cmd_version_gate("v0.27.0", [wheel], "windows")
        == wheel_release.EXIT_VERSION_MISMATCH
    )


def test_windows_native_wheel_refused_by_macos_gate(tmp_path):
    wheel = make_wheel(
        tmp_path,
        "serverfs_windows_native-0.27.0-cp312-abi3-win_amd64.whl",
        name="serverfs-windows-native",
        version="0.27.0",
    )
    assert (
        wheel_release.cmd_version_gate("v0.27.0", [wheel], "macos")
        == wheel_release.EXIT_VERSION_MISMATCH
    )


@pytest.mark.parametrize(
    ("platform", "tag", "dist", "member"),
    [
        ("linux-x86_64", "py3-none-linux_x86_64", "serverfs_mcp", "windows_v25/spec.py"),
        ("linux-aarch64", "py3-none-linux_aarch64", "serverfs_mcp", "darwin_backend.py"),
        ("macos", "py3-none-macosx_27_0_arm64", "serverfs_mcp", "linux_backend.py"),
        ("macos", "py3-none-macosx_27_0_arm64", "serverfs_agent_bridge", "windows_security.py"),
        ("windows", "py3-none-win_amd64", "serverfs_mcp", "darwin_service.py"),
        ("windows", "py3-none-win_amd64", "serverfs_mcp", "linux_backend.py"),
        ("windows", "py3-none-win_amd64", "serverfs_mcp", "core_bridge_client_v2.py"),
        ("windows", "py3-none-win_amd64", "serverfs_agent_bridge", "macos_owned_config.py"),
        ("linux-x86_64", "py3-none-linux_x86_64", "serverfs_agent_bridge", "repo_ops_windows.py"),
        ("windows", "py3-none-win_amd64", "serverfs_mcp", "_darwin_service_manager/build.sh"),
    ],
)
def test_platform_wheel_rejects_foreign_members(tmp_path, platform, tag, dist, member):
    wheel = make_wheel(
        tmp_path, f"{dist}-0.27.0-{tag}.whl", name=dist.replace("_", "-"), version="0.27.0"
    )
    with zipfile.ZipFile(wheel, "a") as bundle:
        bundle.writestr(f"{dist}-0.27.0.dist-info/WHEEL", f"Wheel-Version: 1.0\nTag: {tag}\n")
        bundle.writestr(f"{dist}/{member}", "")
    assert (
        wheel_release.cmd_version_gate("v0.27.0", [wheel], platform)
        == wheel_release.EXIT_VERSION_MISMATCH
    )


def test_core_wheel_rejects_embedded_bridge(tmp_path):
    dist = "serverfs_mcp"
    tag = "py3-none-win_amd64"
    wheel = make_wheel(
        tmp_path, f"{dist}-0.27.0-{tag}.whl", name="serverfs-mcp", version="0.27.0"
    )
    with zipfile.ZipFile(wheel, "a") as bundle:
        bundle.writestr(f"{dist}-0.27.0.dist-info/WHEEL", f"Wheel-Version: 1.0\nTag: {tag}\n")
        bundle.writestr("serverfs_agent_bridge/__init__.py", "")
    assert (
        wheel_release.cmd_version_gate("v0.27.0", [wheel], "windows")
        == wheel_release.EXIT_VERSION_MISMATCH
    )


def test_platform_wheel_allows_owned_native_resources(tmp_path):
    dist = "serverfs_mcp"
    tag = "py3-none-macosx_27_0_arm64"
    wheel = make_wheel(
        tmp_path, f"{dist}-0.27.0-{tag}.whl", name="serverfs-mcp", version="0.27.0"
    )
    with zipfile.ZipFile(wheel, "a") as bundle:
        bundle.writestr(f"{dist}-0.27.0.dist-info/WHEEL", f"Wheel-Version: 1.0\nTag: {tag}\n")
        bundle.writestr(f"{dist}/darwin_backend.py", "")
        bundle.writestr(f"{dist}/_darwin_service_manager/build.sh", "#!/bin/sh\n")
    assert wheel_release.cmd_version_gate("v0.27.0", [wheel], "macos") == 0



@pytest.fixture
def release_bundle(tmp_path):
    version = "0.27.0"
    for filename, _platform in wheel_release.expected_release_wheels(version).items():
        dist, _, tag = filename.removesuffix(".whl").split("-", 2)
        wheel = make_wheel(tmp_path, filename, name=dist.replace("_", "-"), version=version)
        with zipfile.ZipFile(wheel, "a") as bundle:
            bundle.writestr(f"{dist}-{version}.dist-info/WHEEL", f"Wheel-Version: 1.0\nTag: {tag}\n")
    with zipfile.ZipFile(tmp_path / f"serverfs-plugin-v{version}.zip", "w") as plugin:
        plugin.writestr("serverfs/plugin.json", '{"name":"serverfs","version":"0.27.0"}')
    return tmp_path


def test_bundle_gate_accepts_all_eight(release_bundle):
    assert len(list(release_bundle.iterdir())) == 8
    assert wheel_release.cmd_bundle_gate("v0.27.0", release_bundle) == 0


@pytest.mark.parametrize("failure", ["missing", "extra", "wrong-tag", "corrupt", "wrong-plugin"])
def test_bundle_gate_refuses_incomplete_or_invalid_assets(release_bundle, failure):
    wheel = release_bundle / "serverfs_mcp-0.27.0-py3-none-linux_x86_64.whl"
    if failure == "missing":
        wheel.unlink()
    elif failure == "extra":
        (release_bundle / "unexpected.whl").touch()
    elif failure == "wrong-tag":
        with zipfile.ZipFile(wheel, "w") as bundle:
            bundle.writestr("serverfs_mcp-0.27.0.dist-info/METADATA", "Name: serverfs-mcp\nVersion: 0.27.0\n")
            bundle.writestr("serverfs_mcp-0.27.0.dist-info/WHEEL", "Tag: py3-none-any\n")
    elif failure == "corrupt":
        wheel.write_bytes(b"not a zip")
    else:
        with zipfile.ZipFile(release_bundle / "serverfs-plugin-v0.27.0.zip", "w") as plugin:
            plugin.writestr("serverfs/plugin.json", '{"name":"serverfs","version":"0.26.0"}')
    assert wheel_release.cmd_bundle_gate("v0.27.0", release_bundle) == wheel_release.EXIT_VERSION_MISMATCH


class TestNotesMatrix:
    def test_human_text_before_block_survives_first_append(self) -> None:
        body = "release v0.10.0\n\nnotes written by a human\n"
        code, result = notes_main(body)
        assert code == 0
        assert result.startswith("release v0.10.0\n\nnotes written by a human\n\n" + START)
        assert result.count(END) == 1

    def test_empty_body_gets_exactly_one_block(self) -> None:
        code, result = notes_main("")
        assert code == 0
        assert result.startswith(START)
        assert result.count(END) == 1

    def test_human_text_after_block_survives_replacement(self) -> None:
        after = "human epilogue line one\nline two\n"
        _code, seeded = notes_main("human prologue\n")
        code2, replaced = notes_main(seeded + "\n" + after)
        assert code2 == 0
        assert replaced.startswith("human prologue")
        assert replaced.endswith("\n" + after)
        assert replaced.count(START) == 1 and replaced.count(END) == 1

    @pytest.mark.parametrize("body", ["", "prose\n"])
    def test_rerun_is_byte_idempotent(self, body: str) -> None:
        _code, once = notes_main(body)
        _code2, twice = notes_main(once)
        assert once == twice

    def test_old_digests_are_replaced(self) -> None:
        _code, old = notes_main("prose\n", product_sha="1" * 64, native_sha="2" * 64)
        code, new = notes_main(old, product_sha="3" * 64, native_sha="4" * 64)
        assert code == 0
        assert "1" * 64 not in new and "2" * 64 not in new
        assert "3" * 64 in new and "4" * 64 in new

    @pytest.mark.parametrize(
        "broken",
        [
            START + "\nblock never closed\n",
            "orphan end " + END + "\n",
            END + "\nhuman notes\n" + START + "\nhuman epilogue\n",
            START + "\nx\n" + END + "\n" + START + "\ny\n" + END,
        ],
        ids=["unclosed", "stray-end", "reversed-pair", "duplicate-pair"],
    )
    def test_marker_conflicts_fail_closed_without_output(self, broken: str) -> None:
        with tempfile.TemporaryDirectory() as scratch:
            body_file = Path(scratch) / "body.md"
            out_file = Path(scratch) / "out.md"
            body_file.write_text(broken, encoding="utf-8")
            argv = [
                "notes-update",
                "--body-file",
                str(body_file),
                "--out-file",
                str(out_file),
                "--product-name",
                BLOCK_ARGS["product_name"],
                "--product-url",
                BLOCK_ARGS["product_url"],
                "--product-sha",
                BLOCK_ARGS["product_sha"],
                "--bridge-name",
                BLOCK_ARGS["bridge_name"],
                "--bridge-url",
                BLOCK_ARGS["bridge_url"],
                "--bridge-sha",
                BLOCK_ARGS["bridge_sha"],
                "--native-name",
                BLOCK_ARGS["native_name"],
                "--native-url",
                BLOCK_ARGS["native_url"],
                "--native-sha",
                BLOCK_ARGS["native_sha"],
            ]
            with redirect_stderr(io.StringIO()):
                code = wheel_release.main(argv)
            assert code == wheel_release.EXIT_MARKER_CONFLICT
            assert not out_file.exists()

    def test_block_content_names_all_three_assets(self) -> None:
        _code, result = notes_main("")
        assert BLOCK_ARGS["product_url"] in result
        assert BLOCK_ARGS["bridge_url"] in result
        assert BLOCK_ARGS["native_url"] in result
        # The frozen boundary: two isolated environments, never one shared graph.
        assert "two isolated environments" in result
        assert ".venv-serverfs" in result and ".venv-bridge" in result
        assert "SERVERFS_BRIDGE_PYTHON" in result
        assert "serverfs bootstrap native-wheel" in result

    def test_missing_bridge_arguments_fail_closed(self, tmp_path: Path) -> None:
        """The v0.11 release-notes contract requires all three assets.

        Omitting the Agent Bridge wheel's identity is a caller error, refused by the argument
        contract before anything is read or written.
        """
        body_file = tmp_path / "body.md"
        out_file = tmp_path / "out.md"
        body_file.write_text("prose\n", encoding="utf-8")
        argv = [
            "notes-update",
            "--body-file",
            str(body_file),
            "--out-file",
            str(out_file),
            "--product-name",
            "serverfs_mcp-0.11.0-py3-none-any.whl",
            "--product-url",
            "https://example.invalid/p.whl",
            "--product-sha",
            "0" * 64,
            "--native-name",
            "serverfs_windows_native-0.11.0-cp312-abi3-win_amd64.whl",
            "--native-url",
            "https://example.invalid/n.whl",
            "--native-sha",
            "1" * 64,
        ]
        with redirect_stderr(io.StringIO()):
            with pytest.raises(SystemExit) as excinfo:
                wheel_release.main(argv)
        assert excinfo.value.code == 2
        assert not out_file.exists()


def test_normalize_release_version_table() -> None:
    normalize = wheel_release.normalize_release_version
    assert normalize("v0.10.0") == "0.10.0"
    assert normalize("V0.10.0+sha") == "0.10.0"
    assert normalize("0.10.0-rc1") == "0.10.0rc1"
    assert normalize("0.10.0.dev0") == "0.10.0dev0"
    assert normalize("0.10.0-dev") == "0.10.0dev0"
    assert normalize(" v0.10.0 ") == "0.10.0"
