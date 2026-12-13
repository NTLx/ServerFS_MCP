"""Signed-v2 current policy and physical root authorization across task APIs."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from serverfs_agent_bridge.models import AgentMode
from serverfs_agent_bridge.policy import PolicyRegistry
from test_core_retry_admission import VerifiedFake, signed_fixture
from test_core_retry_store import create
from test_runtime_reliability import make_service, wait_for_status


@pytest.mark.asyncio
async def test_stale_current_policy_rejects_every_authorized_operation(tmp_path: Path):
    service = make_service(tmp_path)
    request, dispatch = signed_fixture(service, tmp_path)
    await service.start()
    try:
        submitted = await dispatch(request(1))
        assert submitted["ok"], submitted
        task_id = submitted["result"]["task_id"]
        await wait_for_status(service, task_id, "succeeded")
        original = service.policies.get("repo")
        service.policies = PolicyRegistry(
            [replace(original, read_only=True, mode=AgentMode.REVIEW)]
        )
        operations = [
            ("bridge.ping", {}),
            ("runtime.list", {}),
            ("task.get", {"task_id": task_id}),
            ("task.list", {"status": "all"}),
            ("task.events", {"task_id": task_id}),
            ("task.result.read", {"task_id": task_id}),
            ("task.cancel", {"task_id": task_id}),
            ("repo.inspect", {"view": "status"}),
            ("task.submit", {}),
        ]
        for nonce, (method, params) in enumerate(operations, 2):
            denied = await dispatch(request(nonce, method=method, **params))
            assert denied["error"]["code"] == "CORE_NOT_AUTHORIZED", (method, denied)
        with service.store._connect() as con:
            assert con.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 1
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_new_task_root_scope_controls_get_events_results_and_list(tmp_path: Path):
    adapter = VerifiedFake()
    adapter.release.set()
    service = make_service(tmp_path, adapter=adapter)
    request, dispatch = signed_fixture(service, tmp_path)
    await service.start()
    try:
        # Historical owner-only row retains original compatibility semantics.
        create(service.store, "agt_historical", identity=None)
        first = await dispatch(request(1))
        second = await dispatch(request(2))
        assert first["ok"] and second["ok"]
        ids = [first["result"]["task_id"], second["result"]["task_id"]]
        for task_id in ids:
            await wait_for_status(service, task_id, "succeeded")
        assert (await dispatch(request(3, method="task.get", task_id=ids[0])))["ok"]
        page = await dispatch(request(4, method="task.list", status="all", limit=1))
        assert page["ok"], page
        cursor = page["result"]["next_cursor"]
        assert cursor
        root = service.policies.get("repo").host_path
        root.rename(root.with_name("repo-replaced"))
        root.mkdir()
        for nonce, method in enumerate(
            ("task.get", "task.events", "task.result.read", "task.cancel"), 5
        ):
            response = await dispatch(request(nonce, method=method, task_id=ids[0]))
            assert response["error"]["code"] == "CORE_TASK_NOT_FOUND", response
        old_page = await dispatch(
            request(9, method="task.list", status="all", limit=1, cursor=cursor)
        )
        assert old_page["error"]["code"] == "INVALID_CURSOR", old_page
        new_page = await dispatch(request(10, method="task.list", status="all"))
        assert new_page["ok"], new_page
        assert [task["task_id"] for task in new_page["result"]["tasks"]] == ["agt_historical"]
        assert (await dispatch(request(11, method="task.get", task_id="agt_historical")))["ok"]
        # The new root may admit new tasks without borrowing the old root's tasks.
        new = await dispatch(request(12))
        assert new["ok"], new
        await wait_for_status(service, new["result"]["task_id"], "succeeded")
        page = await dispatch(request(13, method="task.list", status="all"))
        assert {task["task_id"] for task in page["result"]["tasks"]} == {
            "agt_historical",
            new["result"]["task_id"],
        }
    finally:
        await service.close()
