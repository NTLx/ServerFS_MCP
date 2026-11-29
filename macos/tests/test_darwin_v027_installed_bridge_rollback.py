"""Four-generation installed Bridge rollback on private Darwin Unix IPC."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import secrets
import subprocess
import sys
import tempfile
import time
import tomllib
from contextlib import ExitStack
from pathlib import Path

import pytest

from serverfs_mcp.core_bridge_client_v2 import CoreBridgeClientV2, CoreBridgeRemoteError
from test_darwin_v0250_installed_wheel_three_process_macos import (
    _private_json,
    _start_wheel_process,
    _stop,
    _wheel_provenance,
)
from test_darwin_v0250_shared_owner_process_macos import _wait_owner

_BRIDGE_SRC = Path(__file__).resolve().parents[1] / "agent_bridge" / "src"
if str(_BRIDGE_SRC) not in sys.path:
    sys.path.insert(0, str(_BRIDGE_SRC))

from serverfs_agent_bridge.config import BridgeConfig  # noqa: E402
from serverfs_agent_bridge.core_grants import core_workdir_policy_digest  # noqa: E402
from serverfs_agent_bridge.core_grants_private import provision_private_core_grants  # noqa: E402
from serverfs_agent_bridge.store import TaskStore  # noqa: E402

pytestmark = pytest.mark.skipif(
    sys.platform != "darwin" or os.environ.get("SERVERFS_V27_MACOS_ROLLBACK_TEST") != "1",
    reason="requires explicitly selected disposable installed Bridge environments",
)

# Seed only with the installed candidate interpreter, while all owners are stopped.
# This models durable storage migration, not actual provider identity or replay.
_SEED = """
import json, sys
from pathlib import Path
from serverfs_agent_bridge.models import TaskStatus
from serverfs_agent_bridge.store import TaskStore
from serverfs_agent_bridge.submission_identity import CoreExecutionIdentity, measure_root_identity
from serverfs_agent_bridge.errors import BridgeError

p = json.load(sys.stdin)
store = TaskStore(Path(p["state"]))
identity = CoreExecutionIdentity(measure_root_identity(Path(p["root"])), "c" * 64)
lookup = dict(core_id=p["core_id"], workdir_alias=p["alias"],
    identity=identity, key=p["retry_key"], request_fingerprint="d" * 64)
if p.get("verify"):
    task = store.get_core_retry(**lookup)
    assert task is not None and task.task_id == p["task_id"] and task.status == "interrupted"
    assert store.get_core_retry(**{**lookup, "core_id": "foreign-core"}) is None
    other_root = CoreExecutionIdentity("f" * 64, "c" * 64)
    assert store.get_core_retry(**{**lookup, "identity": other_root}) is None
    try:
        store.get_core_retry(**{**lookup, "request_fingerprint": "e" * 64})
    except BridgeError as exc:
        assert exc.code == "AGENT_IDEMPOTENCY_CONFLICT"
    else:
        raise AssertionError("retry fingerprint conflict not rejected")
    with store._connect() as con:
        assert con.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 4
    print("RETAINED_RETRY_CLAIM_VERIFIED")
    sys.exit(0)
store.create_task(task_id=p["task_id"], runtime="fake", workdir_alias=p["alias"],
    workdir_slot=1, relative_cwd="", profile="review", continue_from_task_id=None,
    owner_core_id=p["core_id"], core_execution=identity, core_retry_key=p["retry_key"],
    retry_retention_seconds=600, request_fingerprint="d" * 64)
store.transition_task(p["task_id"], TaskStatus.STARTING)
store.transition_task(p["task_id"], TaskStatus.RUNNING)
checkpoint = store.save_result_checkpoint(p["task_id"], p["text"], max_bytes=4096)
assert checkpoint is not None and checkpoint.checkpoint_seq == 1
store.transition_task(p["task_id"], TaskStatus.INTERRUPTED)
print(checkpoint.snapshot_id)
"""


def test_installed_four_generation_bridge_rollback() -> None:
    historical = Path(os.environ["SERVERFS_V27_MACOS_HISTORICAL_PYTHON"])
    candidate = Path(os.environ["SERVERFS_V27_MACOS_CANDIDATE_PYTHON"])
    assert historical != candidate
    with tempfile.TemporaryDirectory(prefix="sf27-rb-", dir="/tmp") as temporary:
        root = Path(temporary).resolve()
        root.chmod(0o700)
        home = root / "home"
        home.mkdir(mode=0o700)
        workspace = root / "workspace"
        workspace.mkdir(mode=0o700)
        candidate_version = tomllib.loads(
            (_BRIDGE_SRC.parent / "pyproject.toml").read_text(encoding="utf-8")
        )["project"]["version"]
        for python, expected_version in ((historical, "0.26.0"), (candidate, candidate_version)):
            assert (
                _wheel_provenance(
                    python, "serverfs_agent_bridge.main", "serverfs-agent-bridge", root
                )
                == expected_version
            )

        socket_path = root / "b.sock"
        state = root / "state"
        config = root / "bridge.json"
        bridge_id = "rollback-owner"
        _private_json(
            config,
            {
                "socket_path": str(socket_path),
                "protocol_mode": "v2",
                "bridge_id": bridge_id,
                "state_dir": str(state),
                "lock_dir": str(root / "locks"),
                "allowed_peer_uid": os.getuid(),
                "enable_fake_runtime": True,
                "limits": {"result_spool_threshold_bytes": 1024},
                "workdirs": [
                    {
                        "slot": 1,
                        "alias": "Workspace",
                        "host_path": str(workspace),
                        "read_only": False,
                        "agent_mode": "workspace-write",
                        "agent_runtimes": ["fake"],
                    }
                ],
            },
        )
        policy = BridgeConfig.load(config).policies
        revision = core_workdir_policy_digest(policy.get("Workspace"))
        keys = (secrets.token_bytes(32), secrets.token_bytes(32))
        methods = ["bridge.ping", "task.submit", "task.get", "task.result.read"]
        ids = ("rollback-a", "rollback-b")
        provision_private_core_grants(
            store=TaskStore(state),
            bridge_id=bridge_id,
            policies=policy,
            document={
                "schema_version": 1,
                "bridge_id": bridge_id,
                "grants": [
                    {
                        "core_id": core,
                        "key_id": f"key-{core}",
                        "secret_hex": key.hex(),
                        "methods": methods,
                        "workdirs": [{"alias": "Workspace", "policy_sha256": revision}],
                    }
                    for core, key in zip(ids, keys, strict=True)
                ],
            },
        )
        owner, peer = [
            CoreBridgeClientV2(
                socket_path,
                bridge_id=bridge_id,
                core_id=core,
                key_id=f"key-{core}",
                secret=key,
                workdir_alias="Workspace",
                policy_revision=revision,
                timeout_seconds=4,
            )
            for core, key in zip(ids, keys, strict=True)
        ]
        config_bytes = config.read_bytes()
        state_identity = (state.stat().st_dev, state.stat().st_ino)
        grants = state / "core-grants.json"
        grant_bytes = grants.read_bytes()
        retained: dict[str, str] = {}
        snapshots: dict[str, str] = {}
        partial_id = "agt_fixture_rollback_partial"
        partial_text = "partial-中文-" * 40
        partial_snapshot = None
        retry_key = f"v2.{int(time.time()) + 600}.{'a' * 32}"

        async def check_result(task_id: str, expected: str, *, modern: bool) -> None:
            task = await owner.call("task.get", {"task_id": task_id})
            assert task["status"] == "succeeded"
            result = task["result"]
            data = expected.encode()
            assert result["size_bytes"] == len(data)
            assert result["sha256"] == hashlib.sha256(data).hexdigest()
            with pytest.raises(CoreBridgeRemoteError) as denied:
                await peer.call("task.get", {"task_id": task_id})
            assert denied.value.code == "CORE_TASK_NOT_FOUND"
            if modern:
                assert result["completeness"] == "complete"
                snapshot = result["snapshot_id"]
                assert isinstance(snapshot, str) and snapshot
                assert snapshots.setdefault(task_id, snapshot) == snapshot
            if len(data) <= 1024:
                assert not result["retrievable"] and task["final_response"] == expected
                return
            assert result["storage"] == "spool" and result["retrievable"]
            offset = 0
            chunks = []
            while offset < len(data):
                args = {"task_id": task_id, "offset_bytes": offset, "max_bytes": 257}
                if modern:
                    args["snapshot_id"] = snapshots[task_id]
                page = await owner.call("task.result.read", args)
                assert page["offset_bytes"] == offset
                assert offset < page["next_offset_bytes"] <= len(data)
                if modern:
                    assert page["snapshot_id"] == snapshots[task_id]
                    assert page["completeness"] == "complete"
                chunks.append(page["text"])
                offset = page["next_offset_bytes"]
                assert page["eof"] == (offset == len(data))
            assert "".join(chunks) == expected

        async def check_partial(*, modern: bool) -> None:
            task = await owner.call("task.get", {"task_id": partial_id})
            assert task["status"] == "interrupted"
            assert task["final_response"] != partial_text
            result = task["result"]
            with pytest.raises(CoreBridgeRemoteError) as foreign:
                await peer.call("task.result.read", {"task_id": partial_id, "max_bytes": 4096})
            assert foreign.value.code == "CORE_TASK_NOT_FOUND"
            if not modern:
                assert not result["retrievable"]
                with pytest.raises(CoreBridgeRemoteError) as denied:
                    await owner.call("task.result.read", {"task_id": partial_id, "max_bytes": 4096})
                assert denied.value.code == "AGENT_RESULT_NOT_RETRIEVABLE"
                with pytest.raises(CoreBridgeRemoteError) as denied:
                    await owner.call(
                        "task.submit",
                        {
                            "runtime": "fake",
                            "path": ".",
                            "profile": "review",
                            "prompt": "synthetic-keyed-retry",
                            "idempotency_key": retry_key,
                        },
                    )
                assert denied.value.code == "CORE_NOT_AUTHORIZED"
                return
            assert result["completeness"] == "partial" and result["retrievable"]
            assert result["snapshot_id"] == partial_snapshot
            assert result["checkpoint_seq"] == 1
            assert result["sha256"] == hashlib.sha256(partial_text.encode()).hexdigest()
            page = await owner.call(
                "task.result.read",
                {"task_id": partial_id, "max_bytes": 4096, "snapshot_id": partial_snapshot},
            )
            assert page["snapshot_id"] == partial_snapshot
            assert page["completeness"] == "partial"
            assert page["eof"] and page["text"] == partial_text

        def generation(label: str, python: Path, marker: str | None) -> None:
            modern = python == candidate
            log = root / f"{label}.stderr"
            with ExitStack() as stack:
                process = _start_wheel_process(
                    stack,
                    python=python,
                    module="serverfs_agent_bridge.main",
                    args=["--config", str(config)],
                    cwd=root,
                    home=home,
                    env_extra={},
                    log=log,
                )

                async def exercise() -> None:
                    await _wait_owner(process, log, owner)
                    for task_id, expected in retained.items():
                        await check_result(task_id, expected, modern=modern)
                    if partial_snapshot is not None:
                        await check_partial(modern=modern)
                    if marker is None:
                        return
                    submitted = await owner.call(
                        "task.submit",
                        {
                            "runtime": "fake",
                            "path": ".",
                            "profile": "review",
                            "prompt": f"complete:{marker}",
                        },
                    )
                    task_id = submitted["task_id"]
                    for _ in range(100):
                        task = await owner.call("task.get", {"task_id": task_id})
                        if task["status"] == "succeeded":
                            await check_result(task_id, marker, modern=modern)
                            retained[task_id] = marker
                            return
                        assert task["status"] not in {"failed", "cancelled", "timed_out"}
                        await asyncio.sleep(0.05)
                    pytest.fail("installed Bridge task did not succeed")

                try:
                    asyncio.run(exercise())
                finally:
                    _stop(process)
                assert process.returncode == 0
            assert not socket_path.exists()
            assert (state.stat().st_dev, state.stat().st_ino) == state_identity
            assert config.read_bytes() == config_bytes and grants.read_bytes() == grant_bytes

        generation("historical", historical, "historical-result")
        generation("candidate", candidate, "candidate-中文-" * 200)
        payload = {
            "state": str(state),
            "task_id": partial_id,
            "alias": "Workspace",
            "core_id": ids[0],
            "text": partial_text,
            "root": str(workspace),
            "retry_key": retry_key,
        }

        def seed(*, verify: bool) -> str:
            result = subprocess.run(
                [str(candidate), "-I", "-B", "-c", _SEED],
                input=json.dumps({**payload, "verify": verify}),
                cwd=root,
                env={"HOME": str(home), "PATH": os.defpath},
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=20,
                check=False,
            )
            assert result.returncode == 0, "installed candidate storage fixture failed"
            return result.stdout.strip()

        partial_snapshot = seed(verify=False)
        assert partial_snapshot
        generation("rollback", historical, "rollback-result")
        generation("reupgrade", candidate, None)
        assert len(retained) == len(snapshots) == 3
        assert seed(verify=True) == "RETAINED_RETRY_CLAIM_VERIFIED"
        print("MACOS_FOUR_GENERATION_ROLLBACK_PASS", flush=True)
