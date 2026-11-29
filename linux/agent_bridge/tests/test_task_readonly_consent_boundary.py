"""Reserved task read-only consent must not become native provider permission."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from serverfs_agent_bridge.adapters.base import AdapterResult
from serverfs_agent_bridge.adapters.fake import FakeAdapter
from serverfs_agent_bridge.errors import BridgeError
from test_runtime_reliability import make_service, wait_for_status

RESERVED = ["approve_task_readonly", "revoke_task_readonly"]


class UnverifiedAdapter(FakeAdapter):
    def __init__(self, category):
        super().__init__()
        self.category = category
        self.resolutions = []

    async def run_task(self, context):
        payload = {
            "category": self.category,
            "title": "Unverified provider assertion",
            "available_decisions": [
                "approve_once",
                "approve_session",
                *RESERVED,
                "deny",
                "cancel_task",
            ],
            "readonly_scope": {
                "workdir": "repo",
                "operation_classes": ["file.read"],
                "max_uses": 100,
                "expires_at": context.task_id,
            },
            "readonly_grant": {"private_token": "must-not-be-projected"},
        }
        if self.category == "reserved_only":
            payload["available_decisions"] = RESERVED
        elif self.category == "file_change":
            payload["tool_input"] = {"file_path": str(context.cwd.parent / "outside.txt")}
        elif self.category == "command":
            payload["command_display"] = "synthetic command"
        elif self.category == "provider_permission":
            payload["requested_permissions"] = [
                {"permission_id": "fs", "details": {"read": [str(context.cwd)]}}
            ]
        elif self.category == "acp":
            payload["response_options"] = [{"option_id": "opaque-allow", "kind": "allow_once"}]
        self.resolutions.append(await context.request_approval(payload))
        return AdapterResult(final_response="fixture complete")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "category", ["read", "command", "file_change", "provider_permission", "acp", "reserved_only"]
)
async def test_provider_cannot_assert_reusable_readonly_consent(tmp_path: Path, category):
    adapter = UnverifiedAdapter(category)
    service = make_service(tmp_path, adapter=adapter)
    await service.start()
    try:
        submit = await service.submit_task(
            runtime="fake", workdir="repo", path="", profile="review", prompt="fixture"
        )
        task_id = submit["task_id"]
        waiting = await wait_for_status(service, task_id, "waiting_for_approval")
        request_id = waiting["pending_request"]["request_id"]
        payload = waiting["pending_request"]["payload"]
        assert "readonly_grant" not in waiting and "readonly_grant" not in payload
        assert "readonly_scope" not in payload
        assert not any(choice in payload["available_decisions"] for choice in RESERVED)
        stored = service.store.get_request(request_id)
        assert stored.payload == payload
        # Even a historical/corrupt pending row that explicitly offers these
        # reserved decisions must not create authority or surface grant metadata.
        old_payload = {
            **payload,
            "readonly_scope": {"max_uses": 100},
            "readonly_grant": {"private_token": "must-not-be-projected"},
            "available_decisions": [*payload["available_decisions"], *RESERVED],
        }
        if category == "reserved_only":
            assert payload["available_decisions"] == ["deny", "cancel_task"]
            old_payload["available_decisions"] = RESERVED
        with service.store._connect() as con:
            con.execute(
                "UPDATE pending_requests SET payload_json=? WHERE request_id=?",
                (json.dumps(old_payload), request_id),
            )
        assert service.get_task(task_id)["pending_request"]["payload"] == payload
        for decision, expected in [
            ("approve_task_readonly", "INVALID_APPROVAL_DECISION"),
            ("revoke_task_readonly", "REQUEST_NOT_FOUND"),
        ]:
            with pytest.raises(BridgeError) as refused:
                await service.respond_approval(
                    task_id=task_id, request_id=request_id, decision=decision
                )
            assert refused.value.code == expected
            for extras in (
                {"option_id": "opaque-allow"},
                {"granted_permission_ids": []},
                {"granted_permission_ids": ["fs"]},
            ):
                with pytest.raises(BridgeError) as mixed:
                    await service.respond_approval(
                        task_id=task_id, request_id=request_id, decision=decision, **extras
                    )
                assert mixed.value.code == "INVALID_APPROVAL_DECISION"
        assert not adapter.resolutions
        assert service.store.get_request(request_id).status == "pending"
        assert service.get_task(task_id)["status"] == "waiting_for_approval"
        with service.store._connect() as con:
            audit = con.execute(
                "SELECT outcome FROM approval_audit WHERE request_id=?", (request_id,)
            ).fetchone()
        assert audit is not None and audit["outcome"] is None
        # Ordinary behavior is unchanged, including provider-owned ACP options.
        if category == "acp":
            choices = {"option_id": "opaque-allow"}
        elif category in ("file_change", "reserved_only"):
            if category == "reserved_only":
                with pytest.raises(BridgeError) as refused:
                    await service.respond_approval(
                        task_id=task_id, request_id=request_id, decision="approve_once"
                    )
                assert refused.value.code == "INVALID_APPROVAL_DECISION"
            choices = {"decision": "deny"}
        else:
            choices = {"decision": "approve_once"}
        await service.respond_approval(task_id=task_id, request_id=request_id, **choices)
        finished = await wait_for_status(service, task_id, "succeeded")
        assert "readonly_grant" not in finished
        assert len(adapter.resolutions) == 1
        if category == "acp":
            assert adapter.resolutions[0] == choices
        else:
            assert adapter.resolutions[0]["decision"] == choices["decision"]
        with pytest.raises(BridgeError) as missing:
            await service.respond_approval(
                task_id=task_id, request_id=request_id, decision="revoke_task_readonly"
            )
        assert missing.value.code == "REQUEST_NOT_FOUND"
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_unknown_readonly_grant_is_not_idempotent_success(tmp_path: Path):
    service = make_service(tmp_path)
    await service.start()
    try:
        task = await service.submit_task(
            runtime="fake", workdir="repo", path="", profile="review", prompt="complete:ok"
        )
        task_id = task["task_id"]
        await wait_for_status(service, task_id, "succeeded")
        with pytest.raises(BridgeError) as missing:
            await service.respond_approval(
                task_id=task_id, request_id="req_unknown", decision="revoke_task_readonly"
            )
        assert missing.value.code == "REQUEST_NOT_FOUND"
        assert "readonly_grant" not in service.get_task(task_id)
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_signed_reserved_decision_is_scoped_and_never_resolves(tmp_path: Path):
    import time

    from serverfs_agent_bridge.core_grants import (
        CoreGrant,
        CoreGrantVerifier,
        core_workdir_policy_digest,
        sign_core_request,
    )
    from serverfs_agent_bridge.protocol import BridgeProtocolServer

    adapter = UnverifiedAdapter("read")
    service = make_service(tmp_path, adapter=adapter)
    revision = core_workdir_policy_digest(service.policies.get("repo"))
    secret = b"R" * 32
    methods = frozenset({"task.submit", "task.get", "task.approval.respond"})
    grants = tuple(
        CoreGrant(core, "key-a", secret, (("repo", revision),), methods)
        for core in ("alpha", "beta")
    )
    verifier = CoreGrantVerifier("bridge-test", grants, nonce_claim=service.store.claim_core_nonce)
    server = BridgeProtocolServer(
        service=service,
        socket_path=tmp_path / "unused.sock",
        v2_only=True,
        core_grant_verifier=verifier,
    )

    async def dispatch(nonce, core, method, **params):
        unsigned = {
            "protocol_version": 2,
            "bridge_id": "bridge-test",
            "core_id": core,
            "key_id": "key-a",
            "request_id": f"req-{nonce}",
            "method": method,
            "params": {"workdir": "repo", **params},
            "policy_revision": revision,
            "issued_at": int(time.time()),
            "nonce": f"{nonce:032x}",
        }
        req = {**unsigned, "signature": sign_core_request(unsigned, secret)}
        return await server._dispatch_raw(json.dumps(req).encode() + b"\n")

    await service.start()
    try:
        first = await dispatch(
            1, "alpha", "task.submit", runtime="fake", profile="review", path="", prompt="fixture"
        )
        assert first["ok"], first
        task_id = first["result"]["task_id"]
        task = await wait_for_status(service, task_id, "waiting_for_approval")
        request_id = task["pending_request"]["request_id"]
        common = {"task_id": task_id, "request_id": request_id}
        denied = await dispatch(
            2, "beta", "task.approval.respond", decision="approve_task_readonly", **common
        )
        assert denied["error"]["code"] == "CORE_TASK_NOT_FOUND"
        own = await dispatch(
            3, "alpha", "task.approval.respond", decision="approve_task_readonly", **common
        )
        assert own["error"]["code"] == "INVALID_APPROVAL_DECISION"
        revoke = await dispatch(
            4, "alpha", "task.approval.respond", decision="revoke_task_readonly", **common
        )
        assert revoke["error"]["code"] == "REQUEST_NOT_FOUND"
        assert not adapter.resolutions
        assert service.get_task(task_id)["status"] == "waiting_for_approval"
        resolved = await dispatch(
            5, "alpha", "task.approval.respond", decision="approve_once", **common
        )
        assert resolved["ok"], resolved
        await wait_for_status(service, task_id, "succeeded")
        assert len(adapter.resolutions) == 1
    finally:
        await service.close()
