"""Real installed Windows Bridge rollback; no Scheduler or live provider.

Historical source comes from a controller-verified exact Git archive.
Both versions use private locked environments and the same synthetic
Named Pipe/Job identity and persisted task store. This gate is opt-in.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import tomllib
import zipfile
from dataclasses import replace
from pathlib import Path

import pytest

from serverfs_mcp.agent_client import AgentBridgeRemoteError
from serverfs_mcp.agent_core_grant_client import CoreGrantBridgeClient
from serverfs_mcp.agent_lifecycle import (
    await_graceful_exit,
    bootstrap_frame_bytes,
    bridge_child_environment,
    request_graceful_shutdown,
    spawn_bridge,
)
from serverfs_mcp.windows_job import WindowsJob
from serverfs_mcp.windows_v25.bridge_v2_owner import wait_for_signed_bridge_v2_ready
from test_windows_v25_bridge_v2_real_worker import _test_installation

pytestmark = pytest.mark.skipif(
    sys.platform != "win32" or os.environ.get("SERVERFS_WINDOWS_INSTALLED_ROLLBACK") != "1",
    reason="requires explicit isolated Windows installed rollback opt-in",
)

ROOT = Path(__file__).resolve().parents[1]


def _install(source: Path, destination: Path, *, expected_version: str) -> Path:
    uv = shutil.which("uv")
    assert uv is not None, "uv unavailable"
    assert source.is_dir()
    manifest = tomllib.loads((source / "pyproject.toml").read_text(encoding="utf-8"))
    assert manifest["project"]["name"] == "serverfs-agent-bridge"
    assert manifest["project"]["version"] == expected_version
    destination.mkdir()
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.upper().startswith(("SERVERFS_", "CONTROL_PLANE_", "PYTHON", "UV_PROJECT"))
        and key.upper() not in {"VIRTUAL_ENV", "CONDA_PREFIX", "UV_WORKING_DIR"}
    }
    env["UV_OFFLINE"] = "1"
    env["UV_LINK_MODE"] = "copy"

    def run(*argv: str) -> None:
        result = subprocess.run(
            list(argv),
            cwd=source,
            env=env,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=240,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        assert result.returncode == 0, result.stderr[-3000:]

    wheels = destination / "wheels"
    requirements = destination / "requirements.txt"
    venv = destination / "venv"
    run(uv, "build", "--offline", "--wheel", "--out-dir", str(wheels))
    built = list(wheels.glob(f"serverfs_agent_bridge-{expected_version}-*.whl"))
    assert len(built) == 1
    wheel = built[0]
    with zipfile.ZipFile(wheel) as bundle:
        assert bundle.testzip() is None
    print(f"INSTALLED_ROLLBACK_WHEEL {wheel.name} {hashlib.sha256(wheel.read_bytes()).hexdigest()}")
    run(
        uv,
        "export",
        "--offline",
        "--locked",
        "--no-dev",
        "--no-emit-project",
        "--output-file",
        str(requirements),
    )
    run(uv, "venv", "--offline", "--no-project", "--python", sys._base_executable, str(venv))
    python = venv / "Scripts/python.exe"
    run(uv, "pip", "sync", "--offline", "--python", str(python), str(requirements))
    run(uv, "pip", "install", "--offline", "--no-deps", "--python", str(python), str(wheel))
    run(
        str(python),
        "-I",
        "-B",
        "-c",
        "import serverfs_agent_bridge as b; import sys; from pathlib import Path; "
        "from importlib.metadata import version; "
        "assert Path(b.__file__).resolve().is_relative_to(Path(sys.prefix).resolve()); "
        "assert version('serverfs-agent-bridge') == sys.argv[1]",
        expected_version,
    )
    return python


def test_real_installed_bridge_upgrade_and_rollback_preserves_tasks(tmp_path: Path) -> None:
    source = Path(os.environ["SERVERFS_WINDOWS_BASELINE_BRIDGE_SOURCE"]).resolve(strict=True)
    assert not source.is_relative_to(ROOT)
    candidate_source = ROOT / "agent_bridge"
    candidate_version = tomllib.loads(
        (candidate_source / "pyproject.toml").read_text(encoding="utf-8")
    )["project"]["version"]
    baseline = _install(source, tmp_path / "baseline", expected_version="0.26.0")
    candidate = _install(
        candidate_source, tmp_path / "candidate", expected_version=candidate_version
    )
    owner = tmp_path / "owner"
    owner.mkdir()
    plan, credentials = _test_installation(owner, worker=baseline, fake=True, result_threshold=1024)
    config_bytes = plan.config_path.read_bytes()
    state_identity = plan.state_dir.stat().st_ino
    retained: dict[str, str] = {}
    snapshots: dict[str, str] = {}
    partial_id = "agt_fixture_rollback_partial"
    partial_text = "partial-中文-" * 40
    partial_snapshot = None
    retry_key = f"v2.{int(time.time()) + 600}.{'a' * 32}"

    def selected(worker: Path, marker: str | None) -> None:
        active = replace(plan, bridge_python=worker)
        process = None
        with WindowsJob(active.job_name) as job:
            try:
                process = spawn_bridge(
                    config_path=active.config_path,
                    child_env=bridge_child_environment(None),
                    job=job,
                    argv=[
                        str(worker),
                        "-I",
                        "-B",
                        "-m",
                        "serverfs_agent_bridge.main",
                        "--config",
                        str(active.config_path),
                        "--supervised",
                    ],
                )
                assert process.stdin is not None
                frame = bootstrap_frame_bytes(None, prior_bridge_execution_stopped=True)
                assert process.stdin.write(frame) == len(frame)
                process.stdin.flush()
                asyncio.run(
                    wait_for_signed_bridge_v2_ready(
                        active, process, server_pid_validator=job.contains_pid, timeout=15.0
                    )
                )

                def client(core_id: str) -> CoreGrantBridgeClient:
                    return CoreGrantBridgeClient(
                        Path(active.pipe_name),
                        core_id=core_id,
                        bridge_id=active.bridge_id,
                        key_id="key-" + core_id[-1],
                        secret=credentials[core_id],
                        policy_revisions={"Repo": active.health_policy_digest},
                        server_pid_validator=job.contains_pid,
                        timeout_seconds=3.0,
                    )

                async def exercise() -> None:
                    own = client("core-a")
                    peer = client("core-b")
                    catalog = await own.call("runtime.list", {"workdir": "Repo"})
                    assert [item["name"] for item in catalog["runtimes"]] == ["fake"]

                    async def check_result(task_id: str, expected: str) -> None:
                        params = {"workdir": "Repo", "task_id": task_id}
                        task = await own.call("task.get", params)
                        assert task["status"] == "succeeded"
                        result = task["result"]
                        data = expected.encode("utf-8")
                        assert result["size_bytes"] == len(data)
                        assert result["sha256"] == hashlib.sha256(data).hexdigest()
                        if worker == candidate:
                            assert result["completeness"] == "complete"
                            snapshot = result["snapshot_id"]
                            assert isinstance(snapshot, str) and snapshot
                            assert snapshots.setdefault(task_id, snapshot) == snapshot
                        with pytest.raises(AgentBridgeRemoteError) as denied:
                            await peer.call("task.get", params)
                        assert denied.value.code == "CORE_TASK_NOT_FOUND"
                        if len(data) <= 1024:
                            assert not result["retrievable"]
                            assert task["final_response"] == expected
                            return
                        assert result["storage"] == "spool" and result["retrievable"]
                        with pytest.raises(AgentBridgeRemoteError) as denied:
                            await peer.call("task.result.read", {**params, "max_bytes": 257})
                        assert denied.value.code == "CORE_TASK_NOT_FOUND"
                        offset = 0
                        chunks = []
                        while offset < len(data):
                            args = {**params, "offset_bytes": offset, "max_bytes": 257}
                            if worker == candidate:
                                args["snapshot_id"] = snapshots[task_id]
                            page = await own.call("task.result.read", args)
                            assert page["offset_bytes"] == offset
                            assert offset < page["next_offset_bytes"] <= len(data)
                            if worker == candidate:
                                assert page["snapshot_id"] == snapshots[task_id]
                                assert page["completeness"] == "complete"
                            chunks.append(page["text"])
                            offset = page["next_offset_bytes"]
                            assert page["eof"] == (offset == len(data))
                        assert "".join(chunks) == expected

                    for task_id, expected in retained.items():
                        await check_result(task_id, expected)
                    if partial_snapshot is not None:
                        params = {"workdir": "Repo", "task_id": partial_id}
                        task = await own.call("task.get", params)
                        assert task["status"] == "interrupted"
                        assert task["final_response"] != partial_text
                        result = task["result"]
                        with pytest.raises(AgentBridgeRemoteError) as denied:
                            await peer.call("task.get", params)
                        assert denied.value.code == "CORE_TASK_NOT_FOUND"
                        with pytest.raises(AgentBridgeRemoteError) as denied:
                            await peer.call("task.result.read", {**params, "max_bytes": 4096})
                        assert denied.value.code == "CORE_TASK_NOT_FOUND"
                        if worker == candidate:
                            assert result["completeness"] == "partial" and result["retrievable"]
                            assert result["snapshot_id"] == partial_snapshot
                            assert result["checkpoint_seq"] == 1
                            assert (
                                result["sha256"]
                                == hashlib.sha256(partial_text.encode()).hexdigest()
                            )
                            page = await own.call(
                                "task.result.read",
                                {**params, "max_bytes": 4096, "snapshot_id": partial_snapshot},
                            )
                            assert page["snapshot_id"] == partial_snapshot
                            assert page["completeness"] == "partial"
                            assert page["eof"] and page["text"] == partial_text
                        else:
                            assert not result["retrievable"]
                            with pytest.raises(AgentBridgeRemoteError) as denied:
                                await own.call("task.result.read", {**params, "max_bytes": 4096})
                            assert denied.value.code == "AGENT_RESULT_NOT_RETRIEVABLE"
                    if partial_snapshot is not None and worker == baseline:
                        with pytest.raises(AgentBridgeRemoteError) as denied:
                            await own.call(
                                "task.submit",
                                {
                                    "runtime": "fake",
                                    "workdir": "Repo",
                                    "path": "",
                                    "profile": "workspace-write",
                                    "prompt": "synthetic-keyed-retry",
                                    "idempotency_key": retry_key,
                                },
                            )
                        assert denied.value.code == "CORE_NOT_AUTHORIZED"
                    if marker is not None:
                        submitted = await own.call(
                            "task.submit",
                            {
                                "runtime": "fake",
                                "workdir": "Repo",
                                "path": "",
                                "profile": "workspace-write",
                                "prompt": f"complete:{marker}",
                            },
                        )
                        task_id = submitted["task_id"]
                        for _ in range(100):
                            task = await own.call(
                                "task.get", {"workdir": "Repo", "task_id": task_id}
                            )
                            if task["status"] == "succeeded":
                                await check_result(task_id, marker)
                                retained[task_id] = marker
                                break
                            assert task["status"] not in {"failed", "cancelled", "timed_out"}
                            await asyncio.sleep(0.05)
                        else:
                            pytest.fail("synthetic installed Bridge task did not finish")
                    discovered = await own.call("task.list", {"workdir": "Repo", "status": "all"})
                    expected_ids = set(retained)
                    if partial_snapshot is not None:
                        expected_ids.add(partial_id)
                    assert {task["task_id"] for task in discovered["tasks"]} == expected_ids
                    foreign = await peer.call("task.list", {"workdir": "Repo", "status": "all"})
                    assert foreign == {"tasks": [], "next_cursor": None}

                asyncio.run(exercise())
                request_graceful_shutdown(process)
                assert await_graceful_exit(process, timeout=10)
                assert process.returncode == 0
            finally:
                if process is not None and process.poll() is None:
                    request_graceful_shutdown(process)
                    await_graceful_exit(process, timeout=2)
        assert process is not None and process.poll() is not None
        assert plan.config_path.read_bytes() == config_bytes
        assert plan.state_dir.stat().st_ino == state_identity

    selected(baseline, "baseline-result")
    selected(candidate, "candidate-中文-" * 200)
    # Seed an interrupted checkpoint using the installed candidate store
    # while both test-owned workers are stopped; no live provider is involved.
    seed = """
import json, sys
from pathlib import Path
from serverfs_agent_bridge.models import TaskStatus
from serverfs_agent_bridge.store import TaskStore
from serverfs_agent_bridge.submission_identity import CoreExecutionIdentity, measure_root_identity
from serverfs_agent_bridge.errors import BridgeError
p = json.load(sys.stdin)
store = TaskStore(Path(p["state"]))
identity = CoreExecutionIdentity(measure_root_identity(Path(p["root"])), "c" * 64)
lookup = dict(core_id="core-a", workdir_alias="Repo",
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
store.create_task(task_id=p["task_id"], runtime="fake", workdir_alias="Repo",
    workdir_slot=1, relative_cwd="", profile="workspace-write", continue_from_task_id=None,
    owner_core_id="core-a", core_execution=identity, core_retry_key=p["retry_key"],
    retry_retention_seconds=600, request_fingerprint="d" * 64)
store.transition_task(p["task_id"], TaskStatus.STARTING)
store.transition_task(p["task_id"], TaskStatus.RUNNING)
checkpoint = store.save_result_checkpoint(p["task_id"], p["text"], max_bytes=4096)
assert checkpoint is not None and checkpoint.checkpoint_seq == 1
store.transition_task(p["task_id"], TaskStatus.INTERRUPTED)
print(checkpoint.snapshot_id)
"""
    seed_payload = {
        "state": str(plan.state_dir),
        "task_id": partial_id,
        "text": partial_text,
        "root": str(owner / "fixture-write"),
        "retry_key": retry_key,
    }
    seeded = subprocess.run(
        [str(candidate), "-I", "-B", "-c", seed],
        input=json.dumps(seed_payload),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
        check=False,
        env=bridge_child_environment(None),
    )
    assert seeded.returncode == 0, "installed checkpoint fixture failed"
    partial_snapshot = seeded.stdout.strip()
    assert partial_snapshot
    selected(baseline, "rollback-result")
    selected(candidate, None)
    assert len(retained) == len(snapshots) == 3
    verified = subprocess.run(
        [str(candidate), "-I", "-B", "-c", seed],
        input=json.dumps({**seed_payload, "verify": True}),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
        check=False,
        env=bridge_child_environment(None),
    )
    assert verified.returncode == 0, "retained scoped retry claim verification failed"
    assert verified.stdout.strip() == "RETAINED_RETRY_CLAIM_VERIFIED"
