"""Launchd primitive tests; no previous-generation recovery claim is made."""

from __future__ import annotations

import ast
import io
from pathlib import Path
from unittest.mock import Mock

from serverfs_mcp import darwin_owned_bridge_supervisor as supervisor

ROOT = Path(__file__).resolve().parents[1]
BRIDGE_SOURCE = ROOT / "agent_bridge" / "src" / "serverfs_agent_bridge"


def test_supervisor_preserves_process_group_and_refuses_prior_execution_recovery(monkeypatch):
    identity = object()
    child = Mock(returncode=0)
    child.stdin = io.BytesIO()
    child.poll.return_value = 0
    spawn = Mock(return_value=child)
    activation = Mock()
    bootstrap = Mock(return_value=b"bootstrap")

    monkeypatch.setattr(supervisor.sys, "platform", "darwin")
    monkeypatch.setattr(supervisor, "verified_bridge_command", lambda _: ("bridge",))
    monkeypatch.setattr(supervisor, "managed_owner_gate", lambda _: activation)
    monkeypatch.setattr(supervisor, "bridge_child_environment", lambda _: {})
    monkeypatch.setattr(supervisor, "bootstrap_frame_bytes", bootstrap)
    monkeypatch.setattr(supervisor.subprocess, "Popen", spawn)
    monkeypatch.setattr(supervisor.signal, "signal", Mock())
    monkeypatch.setattr(supervisor, "_graceful_stop", Mock())

    assert supervisor.supervise(identity) == 1
    activation.assert_called_once_with()
    bootstrap.assert_called_once_with(None, prior_bridge_execution_stopped=False)
    assert child.stdin.getvalue() == b"bootstrap"
    spawn.assert_called_once_with(
        ("bridge",),
        stdin=supervisor.subprocess.PIPE,
        stdout=None,
        stderr=None,
        env={},
        close_fds=True,
    )


def test_source_audit_tracks_explicit_new_session_creation_paths():
    detached: set[str] = set()
    for path in BRIDGE_SOURCE.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            creates_session = any(
                keyword.arg in {"start_new_session", "process_group"}
                and isinstance(keyword.value, ast.Constant)
                and keyword.value.value not in (False, None)
                for keyword in node.keywords
            )
            calls_session_api = isinstance(node.func, ast.Attribute) and node.func.attr in {
                "setsid",
                "setpgid",
            }
            if creates_session or calls_session_api:
                detached.add(path.relative_to(BRIDGE_SOURCE).as_posix())

    assert detached == {
        "adapters/acp_process.py",
        "repo_ops.py",
    }
