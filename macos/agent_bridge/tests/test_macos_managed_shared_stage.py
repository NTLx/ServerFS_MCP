"""Create-only Shared owner staging: no native registration or provider execution."""

from __future__ import annotations

import copy
import json
import stat
import sys

import pytest

from serverfs_agent_bridge import macos_managed_shared_stage as staging
from serverfs_agent_bridge import macos_owned_config
from serverfs_agent_bridge.managed_shared_owner_state import read_shared_owner_state
from test_macos_owned_config import _home

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="native macOS only")


@pytest.fixture
def installation(tmp_path, monkeypatch):
    home = _home(tmp_path.resolve(), "owner")
    home.mkdir(mode=0o700)
    for name in ("state", "locks"):
        (home / name).mkdir(mode=0o700)
    (home / "serverfs.toml").write_text("# private candidate\n")
    (home / "serverfs.toml").chmod(0o600)
    socket = tmp_path.resolve() / "socket-namespace/bridge.sock"
    monkeypatch.setattr(staging, "named_socket_path", lambda _: socket)
    monkeypatch.setattr(macos_owned_config, "named_socket_path", lambda _: socket)
    roots = [tmp_path.resolve() / alias for alias in ("Alpha", "Beta")]
    for root in roots:
        root.mkdir(mode=0o700)
    policy = {
        "runtimes": {
            "claude": {"enabled": True, "claude_bin": "fixture-never-executed", "use_proxy": False}
        },
        "workdirs": [
            {
                "alias": root.name,
                "host_path": str(root),
                "read_only": False,
                "agent_mode": "workspace-write",
                "agent_runtimes": ["claude"],
            }
            for root in roots
        ],
    }
    request = {
        "policy": policy,
        "attachments": [
            {
                "core_id": identifier,
                "aliases": [root.name],
                "methods": ["bridge.ping", "task.get", "task.list"],
            }
            for identifier, root in zip(("alpha", "beta"), roots, strict=True)
        ],
    }
    return home, request, socket


@pytest.mark.parametrize(
    "mutation",
    ["foreign", "duplicate", "missing", "submit", "repo", "missing-ping", "self", "runtime"],
)
def test_shared_stage_rejects_unproven_installation_before_publication(installation, mutation):
    home, request, socket = installation
    row = request["attachments"][0]
    if mutation == "foreign":
        row["aliases"] = ["Foreign"]
    elif mutation == "duplicate":
        request["attachments"][1]["core_id"] = row["core_id"]
    elif mutation == "missing":
        request["attachments"].pop()
    elif mutation in ("submit", "repo"):
        row["methods"].append("task.submit" if mutation == "submit" else "repo.inspect")
    elif mutation == "missing-ping":
        row["methods"].remove("bridge.ping")
    elif mutation == "self":
        row["core_id"] = "owner"
    elif mutation == "runtime":
        request["policy"]["runtimes"]["codex"] = {
            "enabled": True,
            "codex_bin": "fixture-never-executed",
            "use_proxy": False,
        }
    with pytest.raises(ValueError):
        staging.stage(home, "owner", request)
    assert {p.name for p in home.iterdir()} == {"serverfs.toml", "state", "locks"}
    assert not any((home / "state").iterdir())
    assert not socket.parent.exists()


def test_shared_stage_preserves_distinct_bindings_and_inspection_is_read_only(installation):
    home, request, socket = installation
    result = staging.stage(home, "owner", request)
    assert result["cores"] == ["alpha", "beta"]
    assert not socket.parent.exists()
    state = read_shared_owner_state(home, bridge_id="owner")
    assert state.prepared_generation == result["generation"]
    assert len({grant.secret for grant in state.credentials}) == 2
    assert len({grant.key_id for grant in state.credentials}) == 2
    binding = home / "initial-bindings/alpha.json"
    assert stat.S_IMODE(binding.stat().st_mode) == 0o600
    original = binding.read_bytes()
    frozen = {
        p: p.read_bytes()
        for p in (
            home / "bridge.json",
            home / "owner-installation.json",
            home / "attachments.json",
            home / "state/core-grants.json",
            home / "state/activation.json",
        )
    }
    inspection = {"policy": request["policy"]}
    assert staging.inspect(home, "owner", inspection) == result
    with pytest.raises(ValueError):
        staging.stage(home, "owner", request)
    foreign = json.loads(original)
    foreign["core_id"] = "beta"
    binding.write_text(json.dumps(foreign))
    with pytest.raises(ValueError, match="binding differs"):
        staging.inspect(home, "owner", inspection)
    binding.write_bytes(original)
    edited = copy.deepcopy(inspection)
    edited["policy"]["runtimes"]["claude"]["claude_bin"] = "different-fixture-bin"
    with pytest.raises(ValueError, match="policy differs"):
        staging.inspect(home, "owner", edited)
    assert staging.inspect(home, "owner", inspection) == result
    assert all(path.read_bytes() == raw for path, raw in frozen.items())
