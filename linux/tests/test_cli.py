"""Tests for native CLI argument wiring and fail-closed behavior.

Focus: argument wiring, unsupported-platform refusal, config errors and
stdout/stderr discipline — doctor diagnostics never enter protocol stdout.
"""

from __future__ import annotations

import io
import json
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import pytest

from serverfs_mcp.cli import main

CONFIG = """\
[[workdirs]]
alias = "projects"
path = "/srv/projects"
read_only = false

[[workdirs]]
alias = "documents"
path = "/srv/documents"
"""


@pytest.fixture()
def config_path(tmp_path: Path) -> Path:
    config = tmp_path / "serverfs.toml"
    config.write_text(CONFIG, encoding="utf-8")
    return config


def _set_diagnostics_test_endpoint(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("SERVERFS_AGENT_BRIDGE_SOCKET", str(tmp_path / "bridge.sock"))


class TestServe:
    def test_serve_refuses_on_non_windows(self, config_path: Path, monkeypatch) -> None:
        err = io.StringIO()
        with redirect_stderr(err):
            code = main(["serve", "--config", str(config_path)])
        assert code == 2
        assert "supported only on Windows" in err.getvalue()


class TestDoctor:
    @staticmethod
    def _config(tmp_path: Path) -> Path:
        ro = tmp_path / "ro"
        ro.mkdir()
        rw = tmp_path / "rw"
        rw.mkdir()
        config = tmp_path / "serverfs.toml"
        config.write_text(
            f'[[workdirs]]\nalias = "ro"\npath = "{ro.as_posix()}"\n'
            f'read_only = true\n\n[[workdirs]]\nalias = "rw"\n'
            f'path = "{rw.as_posix()}"\nread_only = false\n',
            encoding="utf-8",
        )
        return config

    def test_doctor_reports_full_probe_surface(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setenv("SERVERFS_DATA_HOME", str(tmp_path / "data"))
        config = self._config(tmp_path)
        err = io.StringIO()
        out = io.StringIO()
        # stdout stays protocol-reserved: doctor must not print there
        with redirect_stderr(err), redirect_stdout(out):
            code = main(["doctor", "--config", str(config)])
        report = err.getvalue()
        assert out.getvalue() == ""
        assert code == 0, report
        assert "config: OK" in report
        assert "workdir: ro (read-only)" in report
        assert "workdir: rw (read-write)" in report
        assert "root: OK" in report
        assert "read: OK" in report
        assert "not evaluated (read-only workdir)" in report
        assert "add-file capability present" in report
        assert "tunnel-client" in report
        assert "proxy: disabled" in report
        assert "summary: 0 FAIL" in report

    def test_doctor_reports_invalid_config(self, tmp_path: Path) -> None:
        bad = tmp_path / "bad.toml"
        bad.write_text("not [ valid toml", encoding="utf-8")
        err = io.StringIO()
        with redirect_stderr(err):
            code = main(["doctor", "--config", str(bad)])
        assert code == 2
        assert "config: FAIL" in err.getvalue()

    def test_doctor_fails_on_missing_root(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setenv("SERVERFS_DATA_HOME", str(tmp_path / "data"))
        config = tmp_path / "serverfs.toml"
        config.write_text(
            f'[[workdirs]]\nalias = "gone"\npath = "{(tmp_path / "missing").as_posix()}"\n',
            encoding="utf-8",
        )
        err = io.StringIO()
        with redirect_stderr(err):
            code = main(["doctor", "--config", str(config)])
        assert code == 1
        assert "root: FAIL" in err.getvalue()
        assert "does not exist" in err.getvalue()


def test_native_wheel_bootstrap_refuses_before_download() -> None:
    err = io.StringIO()
    with redirect_stderr(err):
        code = main(
            [
                "bootstrap",
                "native-wheel",
                "--url",
                "https://example.invalid/test.whl",
                "--sha256",
                "0" * 64,
            ]
        )
    assert code == 2
    assert "Windows-only" in err.getvalue()


class TestParser:
    def test_version_flag(self) -> None:
        with pytest.raises(SystemExit) as excinfo:
            main(["--version"])
        assert excinfo.value.code == 0

    def test_requires_command(self) -> None:
        with pytest.raises(SystemExit) as excinfo:
            main([])
        assert excinfo.value.code != 0


class TestInstance:
    @pytest.mark.parametrize("operation", ["config-path", "validate", "restart", "status"])
    def test_instance_command_dispatches_to_managed_operator(self, monkeypatch, operation):
        captured = {}

        def fake_main(argv):
            captured["argv"] = argv
            return 5

        monkeypatch.setattr("serverfs_mcp.instance_operator.main", fake_main)
        assert main(["instance", operation, "--instance", "fixture"]) == 5
        assert captured["argv"] == [operation, "--instance", "fixture", "--json"]

    @pytest.mark.parametrize("operation", ["validate", "restart", "status"])
    def test_instance_explicit_json_dispatch(self, monkeypatch, operation):
        calls = []
        monkeypatch.setattr(
            "serverfs_mcp.instance_operator.main", lambda argv: calls.append(argv) or 0
        )
        assert main(["instance", operation, "--instance", "fixture", "--json"]) == 0
        assert calls == [[operation, "--instance", "fixture", "--json"]]

    def test_instance_command_requires_instance_id(self):
        with pytest.raises(SystemExit):
            main(["instance", "restart"])

    @pytest.mark.parametrize("selectors", [[], ["--image-id", "image", "--bridge-release", "new"]])
    def test_upgrade_requires_exactly_one_selector(self, selectors):
        with pytest.raises(SystemExit) as error:
            main(["instance", "upgrade", "--instance", "fixture", *selectors])
        assert error.value.code == 2

    @pytest.mark.parametrize("selector", ["--image-id", "--bridge-release"])
    def test_upgrade_dispatches_only_selected_component(self, monkeypatch, capsys, selector):
        calls = []

        def image_upgrade(instance, image):
            calls.append(("image", instance, image))
            return {"configuration_state": "applied"}

        class Owned:
            def __init__(self, instance):
                self.instance = instance

            def upgrade_owned(self, release):
                calls.append(("bridge", self.instance, release))
                return {"configuration_state": "applied"}

        monkeypatch.setattr("serverfs_mcp.linux_managed_upgrade.upgrade_core", image_upgrade)
        monkeypatch.setattr("serverfs_mcp.instance_operator.LinuxOperator", Owned)
        assert main(["instance", "upgrade", "--instance", "fixture", selector, "new"]) == 0
        component = "image" if selector == "--image-id" else "bridge"
        assert calls == [(component, "fixture", "new")]
        assert json.loads(capsys.readouterr().out) == {"configuration_state": "applied"}


class TestOwner:
    @pytest.mark.parametrize("operation", ["validate", "restart", "status"])
    def test_owner_explicit_json_dispatch(self, monkeypatch, operation):
        calls = []
        monkeypatch.setattr(
            "serverfs_mcp.linux_shared_owner_operator.main", lambda argv: calls.append(argv) or 0
        )
        assert main(["owner", operation, "--bridge-id", "fixture", "--json"]) == 0
        assert calls == [[operation, "--bridge-id", "fixture", "--json"]]

    def test_owner_restart_requires_bridge_id(self):
        with pytest.raises(SystemExit):
            main(["owner", "restart"])

    def test_owner_upgrade_requires_explicit_release(self):
        with pytest.raises(SystemExit) as error:
            main(["owner", "upgrade", "--bridge-id", "fixture"])
        assert error.value.code == 2

    def test_owner_upgrade_dispatches_exact_release(self, monkeypatch):
        calls = []
        monkeypatch.setattr(
            "serverfs_mcp.linux_shared_owner_operator.main", lambda argv: calls.append(argv) or 0
        )
        assert main(["owner", "upgrade", "--bridge-id", "fixture", "--release", "new"]) == 0
        assert calls == [["upgrade", "--bridge-id", "fixture", "--json", "--release", "new"]]


class TestDiagnostics:
    def test_snapshot_json_is_stdout_only_and_unavailable_is_explicit(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        from serverfs_mcp.agent_client import AgentBridgeUnavailable

        class Client:
            def __init__(self, *_args, **_kwargs):
                pass

            async def call(self, method, params):
                assert method == "diagnostics.snapshot"
                assert params == {}
                raise AgentBridgeUnavailable("offline")

        _set_diagnostics_test_endpoint(monkeypatch, tmp_path)
        monkeypatch.setattr("serverfs_mcp.agent_client.AgentBridgeClient", Client)
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(["diagnostics", "snapshot", "--format", "json"])
        assert code == 1
        assert out.getvalue() == '{"catalog_version":1,"disposition":"bridge_unavailable"}\n'
        assert err.getvalue() == ""

    def test_task_human_rendering_uses_returned_json_only(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        expected = {"catalog_version": 1, "disposition": "not_retained", "reason": "evicted"}

        class Client:
            def __init__(self, *_args, **_kwargs):
                pass

            async def call(self, method, params):
                assert method == "diagnostics.task"
                assert params == {"task_id": "agt_local"}
                return expected

        _set_diagnostics_test_endpoint(monkeypatch, tmp_path)
        monkeypatch.setattr("serverfs_mcp.agent_client.AgentBridgeClient", Client)
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(["diagnostics", "task", "agt_local"])
        assert code == 0
        assert out.getvalue().splitlines() == [
            "catalog_version: 1",
            'disposition: "not_retained"',
            'reason: "evicted"',
        ]
        assert err.getvalue() == ""

    def test_available_human_output_preserves_completeness_and_negative_unaccounted(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        projection = {
            "catalog_version": 1,
            "disposition": "available",
            "task_id": "agt_local",
            "completeness": "restarted_truncated_prefix",
            "rollups": {"unaccounted_seconds": -0.25},
        }

        class Client:
            def __init__(self, *_args, **_kwargs):
                pass

            async def call(self, _method, _params):
                return projection

        _set_diagnostics_test_endpoint(monkeypatch, tmp_path)
        monkeypatch.setattr("serverfs_mcp.agent_client.AgentBridgeClient", Client)
        out = io.StringIO()
        with redirect_stdout(out):
            assert main(["diagnostics", "task", "agt_local"]) == 0
        rendered = out.getvalue()
        assert 'completeness: "restarted_truncated_prefix"' in rendered
        assert "rollups.unaccounted_seconds: -0.25" in rendered

    def test_requires_config(self) -> None:
        with pytest.raises(SystemExit) as excinfo:
            main(["serve"])
        assert excinfo.value.code != 0
