"""Shared Owner guard inventory covers every configured lease alias."""

from contextlib import contextmanager
from types import SimpleNamespace

import test_linux_v0250_provision  # noqa: F401 - add the Core source tree to the test path
from serverfs_agent_bridge import (
    linux_managed_owner_process,
    linux_managed_owner_update,
    linux_managed_shared_update,
    managed_owner_gate,
)


def test_shared_guard_inventory_includes_agent_disabled_workdirs(monkeypatch, tmp_path):
    generation = "a" * 32
    state = SimpleNamespace(prepared_generation=generation)
    policies = {
        "docs": SimpleNamespace(mode="workspace-write", repo_ops_enabled=False),
        "idle": SimpleNamespace(mode="disabled", repo_ops_enabled=False),
    }
    config = SimpleNamespace(
        state_dir=tmp_path / "state",
        socket_path=tmp_path / "bridge.sock",
        policies=SimpleNamespace(_by_alias=policies),
    )
    captured = (state, {"bridge_id": "owner"}, config, {}, {})
    running = SimpleNamespace(
        invocation="b" * 32,
        main_pid=123,
        cgroup_identity=(1, 2),
    )
    service_actions = []

    monkeypatch.setattr(
        linux_managed_shared_update,
        "_capture_installed_shared",
        lambda *args, **kwargs: captured,
    )
    monkeypatch.setattr(
        linux_managed_shared_update,
        "discover_shared_attachments",
        lambda *args, **kwargs: (),
    )

    @contextmanager
    def directory(_path):
        yield object()

    @contextmanager
    def running_owner(bridge_id):
        assert bridge_id == "owner"
        yield running

    monkeypatch.setattr(linux_managed_shared_update, "_directory", directory)
    monkeypatch.setattr(
        managed_owner_gate,
        "_read",
        lambda _parent: ("applied", managed_owner_gate.generation_revision(generation), None),
    )
    monkeypatch.setattr(
        managed_owner_gate,
        "owner_admission",
        lambda *args, **kwargs: lambda: True,
    )
    monkeypatch.setattr(
        linux_managed_owner_process,
        "capture_running_owner",
        running_owner,
    )
    monkeypatch.setattr(
        linux_managed_owner_update,
        "_service_action",
        lambda _bridge_id, action: service_actions.append(action),
    )

    result = linux_managed_shared_update.inspect_shared_guard_inventory("owner")

    assert result == {
        "generation": generation,
        "invocation": running.invocation,
        "aliases": ["docs", "idle"],
    }
    assert service_actions == [None, None]


def test_shared_guard_inventory_rejects_owner_scope_drift(monkeypatch, tmp_path):
    generation = "c" * 32
    state = SimpleNamespace(prepared_generation=generation)

    def make_config(aliases):
        policies = {
            alias: SimpleNamespace(mode="disabled", repo_ops_enabled=False)
            for alias in aliases
        }
        return SimpleNamespace(
            state_dir=tmp_path / "state",
            socket_path=tmp_path / "bridge.sock",
            policies=SimpleNamespace(_by_alias=policies),
        )

    original = make_config(("docs", "idle"))
    changed = make_config(("docs", "renamed"))
    captures = 0
    service_actions = []

    def capture_installed(*args, **kwargs):
        nonlocal captures
        captures += 1
        config = original if captures == 1 else changed
        return state, {"bridge_id": "owner"}, config, {}, {}

    monkeypatch.setattr(
        linux_managed_shared_update,
        "_capture_installed_shared",
        capture_installed,
    )
    monkeypatch.setattr(
        linux_managed_shared_update,
        "discover_shared_attachments",
        lambda *args, **kwargs: (),
    )

    @contextmanager
    def directory(_path):
        yield object()

    @contextmanager
    def running_owner(bridge_id):
        assert bridge_id == "owner"
        yield SimpleNamespace(
            invocation="d" * 32,
            main_pid=456,
            cgroup_identity=(3, 4),
        )

    monkeypatch.setattr(linux_managed_shared_update, "_directory", directory)
    monkeypatch.setattr(
        managed_owner_gate,
        "_read",
        lambda _parent: ("applied", managed_owner_gate.generation_revision(generation), None),
    )
    monkeypatch.setattr(
        managed_owner_gate,
        "owner_admission",
        lambda *args, **kwargs: lambda: True,
    )
    monkeypatch.setattr(
        linux_managed_owner_process,
        "capture_running_owner",
        running_owner,
    )
    monkeypatch.setattr(
        linux_managed_owner_update,
        "_service_action",
        lambda _bridge_id, action: service_actions.append(action),
    )

    try:
        linux_managed_shared_update.inspect_shared_guard_inventory("owner")
    except ValueError as exc:
        assert str(exc) == "Shared owner changed during guard inventory"
    else:
        raise AssertionError("changed Shared Owner scope must fail closed")

    assert captures == 2
    assert service_actions == [None, None]
