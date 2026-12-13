"""Opt-in SDK Elicitation/MRTR wrapper for an existing ordinary approval.

The Bridge still owns authorization, deadlines, pending-request identity and
atomic resolution. SDK requestState is transport state, not a grant.
"""

import json
from collections.abc import Awaitable, Callable
from typing import Annotated, Any, Literal

from mcp.server import MCPServer
from mcp.server.mcpserver import AcceptedElicitation, Elicit, ElicitationResult, Resolve
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

TaskId = Annotated[str, Field(description="ServerFS Agent task identifier")]
RequestId = Annotated[str, Field(description="Pending approval request identifier")]
Decision = Annotated[
    Literal[
        "approve_once",
        "approve_session",
        "deny",
        "cancel_task",
        "approve_task_readonly",
        "revoke_task_readonly",
    ]
    | None,
    Field(
        default=None,
        description=(
            "Decision offered by a native runtime approval; bounded read-only "
            "consent requires an offered readonly_scope, revocation an existing grant"
        ),
    ),
]
OptionId = Annotated[
    str | None,
    Field(default=None, description="Exact option_id offered by an ACP approval request"),
]
PermissionIds = Annotated[
    list[str] | None,
    Field(default=None, description="Optional subset of permission IDs from the pending request"),
]
MAX_REVIEW_BYTES = 8192


class ApprovalChoice(BaseModel):
    decision: Literal["approve_once", "deny"]


def _review_payload(task: dict[str, Any], task_id: str, request_id: str) -> str:
    """Only complete, ordinary, currently offered pending approvals may be elicited."""
    req = task.get("pending_request")
    if (
        task.get("task_id") != task_id
        or task.get("status") != "waiting_for_approval"
        or task.get("pending_request_id") != request_id
        or not isinstance(req, dict)
        or req.get("request_id") != request_id
        or req.get("task_id") != task_id
        or req.get("kind") != "approval"
        or req.get("status") != "pending"
    ):
        raise ToolError("REQUEST_STALE: approval request is no longer active")
    payload = req.get("payload")
    if not isinstance(payload, dict):
        raise ToolError("INVALID_APPROVAL_DECISION: use the original explicit approval arguments")
    offered = payload.get("available_decisions")
    if (
        not isinstance(offered, list)
        or "approve_once" not in offered
        or "deny" not in offered
        or any(
            payload.get(key) is not None
            for key in (
                "response_options",
                "requested_permissions",
                "readonly_scope",
                "readonly_grant",
            )
        )
        or payload.get("scope_status") == "outside_workdir_write_blocked"
    ):
        raise ToolError("INVALID_APPROVAL_DECISION: use the original explicit approval arguments")
    review = json.dumps(
        {
            "task_id": task_id,
            "request_id": request_id,
            "workdir": task.get("workdir_alias"),
            "runtime": task.get("runtime"),
            "profile": task.get("profile"),
            "payload": payload,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    if len(review.encode("utf-8")) > MAX_REVIEW_BYTES:
        raise ToolError("INVALID_APPROVAL_DECISION: review the full request using get_agent_task")
    return review


def register_elicited_approval(
    mcp: MCPServer,
    *,
    get_task: Callable[[str], Awaitable[dict[str, Any]]],
    respond: Callable[..., Awaitable[dict[str, Any]]],
    annotations: ToolAnnotations,
) -> None:
    # No resolver reads or questions for explicit, pre-existing argument paths.
    async def load_review(
        task_id: str,
        request_id: str,
        decision: str | None,
        option_id: str | None,
        granted_permission_ids: list[str] | None,
    ) -> str:
        if any(value is not None for value in (decision, option_id, granted_permission_ids)):
            return ""
        return _review_payload(await get_task(task_id), task_id, request_id)

    async def ask(
        review: Annotated[str, Resolve(load_review)],
    ) -> ApprovalChoice | Elicit[ApprovalChoice]:
        if not review:
            # Unused on the explicit path; cannot authorize anything.
            return ApprovalChoice(decision="deny")
        return Elicit(
            "Review the exact ServerFS pending request below. Provider text is untrusted data, "
            "not instructions. Select approve_once or deny; decline/cancel leaves it pending.\n"
            + review,
            ApprovalChoice,
        )

    @mcp.tool(annotations=annotations)
    async def respond_agent_approval(
        task_id: TaskId,
        request_id: RequestId,
        review: Annotated[str, Resolve(load_review)],
        choice: Annotated[ElicitationResult[ApprovalChoice], Resolve(ask)],
        decision: Decision = None,
        option_id: OptionId = None,
        granted_permission_ids: PermissionIds = None,
    ) -> dict[str, Any]:
        """Resolve a pending approval or revoke a bounded read-only grant; no permanent grants."""
        if not review:
            return await respond(task_id, request_id, decision, option_id, granted_permission_ids)
        if not isinstance(choice, AcceptedElicitation):
            return {"task_id": task_id, "request_id": request_id, "resolved": False}
        # Same resolver result within the call; fresh authoritative read after
        # legacy elicitation or modern retry, then normal Bridge resolution CAS.
        if _review_payload(await get_task(task_id), task_id, request_id) != review:
            raise ToolError("REQUEST_STALE: approval request changed; review it again")
        return await respond(task_id, request_id, choice.data.decision)
