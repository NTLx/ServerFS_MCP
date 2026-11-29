"""Public MCP tools that proxy provider-neutral Agent Bridge RPC methods."""

from __future__ import annotations

import re
import time
from typing import Annotated, Any, Literal

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from . import logging as jsonlog
from .agent_client import (
    AgentBridgeClient,
    AgentBridgeClientError,
    AgentBridgeInvalidRequest,
    AgentBridgeRemoteError,
    AgentBridgeUnavailable,
    project_signed_v2_capabilities,
)
from .backends import BackendError, get_backend
from .config import Settings
from .models import AgentQuestionAnswer
from .paths import PathSecurityError, resolve_workdir_path
from .tools import deny_policy_from_workdir, fs_error
from .workdirs import (
    AGENT_MODE_DISABLED,
    AGENT_MODE_REVIEW,
    AGENT_MODE_WORKSPACE_WRITE,
    Workdir,
    WorkdirRegistry,
)

AGENT_READ_ANNOTATIONS = ToolAnnotations(read_only_hint=True, open_world_hint=False)
AGENT_MODEL_READ_ANNOTATIONS = ToolAnnotations(read_only_hint=True, open_world_hint=True)
AGENT_SUBMIT_ANNOTATIONS = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=True,
    idempotent_hint=False,
    open_world_hint=True,
)
AGENT_APPROVAL_ANNOTATIONS = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=True,
    idempotent_hint=True,
    open_world_hint=True,
)
AGENT_QUESTION_ANNOTATIONS = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=True,
)
AGENT_MESSAGE_ANNOTATIONS = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=True,
    idempotent_hint=False,
    open_world_hint=True,
)
AGENT_CANCEL_ANNOTATIONS = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=True,
    idempotent_hint=True,
    open_world_hint=True,
)

RuntimeArg = Annotated[
    str,
    Field(
        min_length=4,
        max_length=32,
        description=(
            "Configured Agent runtime: codex, claude, qoder, or configured acp-<profile-id>"
        ),
    ),
]
AgentProfileArg = Annotated[
    Literal["review", "workspace-write"],
    Field(
        description=(
            "Provider-neutral execution profile; native Codex/Claude/Qoder require workspace-write"
        )
    ),
]


def register_agent_tools(
    mcp: MCPServer,
    registry: WorkdirRegistry,
    settings: Settings,
    client: AgentBridgeClient,
) -> None:
    """Register the ten v0.9 Agent delegation tools."""

    @mcp.tool(annotations=AGENT_READ_ANNOTATIONS)
    async def list_agent_runtimes() -> dict[str, Any]:
        """List configured Agent runtimes and their current normalized capabilities.

        This is read-only and never starts or installs a provider. Runtimes not
        allowlisted on any ServerFS workdir are omitted.
        """
        t0 = time.monotonic()
        try:
            allowed = _allowed_runtimes(registry)
            if not allowed:
                output = {"runtimes": []}
            else:
                result = await client.call("runtime.list", {})
                runtimes = result.get("runtimes", [])
                if not isinstance(runtimes, list):
                    raise ToolError("AGENT_BRIDGE_PROTOCOL_ERROR: invalid runtime list")
                filtered = [
                    project_signed_v2_capabilities(item, result)
                    for item in runtimes
                    if isinstance(item, dict)
                    and isinstance(item.get("name"), str)
                    and item["name"] in allowed
                ]
                output = {"runtimes": filtered}
        except Exception as exc:
            err = _agent_tool_error(exc)
            _audit_agent(
                "list_agent_runtimes",
                t0,
                success=False,
                error_code=_tool_error_code(err),
            )
            raise err from exc
        _audit_agent(
            "list_agent_runtimes",
            t0,
            success=True,
            returned=len(output["runtimes"]),
        )
        return output

    @mcp.tool(annotations=AGENT_MODEL_READ_ANNOTATIONS)
    async def list_agent_models(
        runtime: RuntimeArg,
        workdir: Annotated[
            str | None,
            Field(default=None, description="Optional workdir for pre-submit model advice"),
        ] = None,
        task_prompt: Annotated[
            str | None,
            Field(
                default=None,
                description=(
                    "Optional exact Agent objective being considered. Provide together with "
                    "workdir to request Jev model advice when enabled."
                ),
            ),
        ] = None,
        path: Annotated[
            str,
            Field(default="", description="Relative starting directory for advisory task context"),
        ] = "",
        profile: AgentProfileArg = "workspace-write",
    ) -> dict[str, Any]:
        """Discover provider-native models and optionally return pre-submit Jev advice.

        Discovery never submits an Agent task. A model recommendation is advisory only;
        the MCP caller decides whether to pass it later as submit_agent_task.model.
        """
        t0 = time.monotonic()
        try:
            if not _valid_runtime_id(runtime):
                raise ToolError("INVALID_REQUEST: malformed Agent runtime identifier")
            if runtime not in _allowed_runtimes(registry):
                raise ToolError(
                    f"AGENT_RUNTIME_NOT_ALLOWED: runtime {runtime!r} is not allowlisted"
                )
            params: dict[str, Any] = {"runtime": runtime}
            advice_mode = (
                workdir is not None
                or task_prompt is not None
                or path != ""
                or profile != "workspace-write"
            )
            if advice_mode:
                if workdir is None or task_prompt is None:
                    raise ToolError(
                        "INVALID_REQUEST: model advice requires workdir and task_prompt"
                    )
                wd = _authorize_submit(registry, workdir, runtime, profile)
                normalized_path = _validate_agent_cwd(wd, path, settings)
                params.update(
                    {
                        "workdir": workdir,
                        "task_prompt": task_prompt,
                        "path": normalized_path,
                        "profile": profile,
                    }
                )
            result = await client.call("runtime.models", params)
        except Exception as exc:
            err = _agent_tool_error(exc)
            _audit_agent(
                "list_agent_models",
                t0,
                success=False,
                runtime=runtime,
                workdir=workdir,
                error_code=_tool_error_code(err),
            )
            raise err from exc
        _audit_agent(
            "list_agent_models",
            t0,
            success=True,
            runtime=runtime,
            workdir=workdir,
            status=result.get("status"),
            model_count=len(result["models"]) if isinstance(result.get("models"), list) else None,
            advice_status=(
                result["model_advice"].get("status")
                if isinstance(result.get("model_advice"), dict)
                else None
            ),
        )
        return result

    @mcp.tool(annotations=AGENT_SUBMIT_ANNOTATIONS)
    async def submit_agent_task(
        runtime: RuntimeArg,
        workdir: Annotated[str, Field(description="Workdir alias where delegation starts")],
        prompt: Annotated[
            str,
            Field(
                description=(
                    "One narrow authorized objective for the delegated Agent. Include only "
                    "the context needed to complete that objective, state the allowed mutation "
                    "scope and stop conditions, and prefer structured project actions over "
                    "unrelated implementation detail."
                )
            ),
        ],
        path: Annotated[
            str, Field(default="", description="Relative starting directory inside the workdir")
        ] = "",
        profile: AgentProfileArg = "workspace-write",
        model: Annotated[
            str | None,
            Field(
                default=None,
                max_length=512,
                description=(
                    "Optional provider-native model identifier for this task only. Omit it to "
                    "preserve the runtime's native default or resumed-session model."
                ),
            ),
        ] = None,
        continue_from_task_id: Annotated[
            str | None,
            Field(
                default=None,
                description=(
                    "Prior terminal ServerFS Agent task to resume, only on supported v1 "
                    "endpoints. Omit on signed-v2 Core endpoints; continuation is not supported."
                ),
            ),
        ] = None,
        correlation_id: Annotated[
            str | None,
            Field(
                default=None,
                description=(
                    "Optional opaque correlation identifier (UTF-8, at most 256 bytes); "
                    "stored as metadata only and never forwarded as provider instructions"
                ),
            ),
        ] = None,
        idempotency_key: Annotated[
            str | None,
            Field(
                default=None,
                description=(
                    "Optional retry key for one logical submission on supported v1 endpoints. "
                    "For signed-v2, use only if the runtime advertises signed_v2_idempotency: "
                    "v2.<expires_unix_seconds>.<32 lowercase hexadecimal characters>."
                ),
            ),
        ] = None,
    ) -> dict[str, Any]:
        """Submit one narrow authorized Agent objective and return a task handle.

        Keep the task atomic: provide only the context required for the objective,
        explicitly bound allowed mutations and stop conditions, and prefer existing
        structured project workflows over embedding unrelated shell/network/security
        implementation detail. This guidance reduces ambiguity and accidental scope
        expansion; it does not weaken or bypass provider safety checks.

        The call never waits for provider completion. Poll get_agent_task or
        read_agent_task_events. On signed-v2 Core endpoints, omit continue_from_task_id.
        Use a retry key only for a runtime advertising signed_v2_idempotency; generate it
        before first submission and reuse it unchanged with identical arguments before
        expiry. Its UTC expiration must be within 24 hours and the Bridge retention limit.
        Never retry via v1 or without the key after an uncertain keyed submission. Use
        list_agent_tasks on the authorized workdir to rediscover an existing task after
        an uncertain submission or client restart. Submit a new atomic task for distinct
        work; native session continuation is available only on supported v1 endpoints.
        """
        t0 = time.monotonic()
        try:
            wd = _authorize_submit(registry, workdir, runtime, profile)
            normalized_path = _validate_agent_cwd(wd, path, settings)
            params: dict[str, Any] = {
                "runtime": runtime,
                "workdir": workdir,
                "path": normalized_path,
                "profile": profile,
                "prompt": prompt,
            }
            if model is not None:
                params["model"] = model
            if continue_from_task_id is not None:
                params["continue_from_task_id"] = continue_from_task_id
            if correlation_id is not None:
                params["correlation_id"] = correlation_id
            if idempotency_key is not None:
                params["idempotency_key"] = idempotency_key
            result = await client.call("task.submit", params)
        except Exception as exc:
            err = _agent_tool_error(exc)
            _audit_agent(
                "submit_agent_task",
                t0,
                success=False,
                workdir=workdir,
                path=path,
                runtime=runtime,
                profile=profile,
                model=model,
                correlation_id=correlation_id,
                idempotency_key=idempotency_key,
                error_code=_tool_error_code(err),
            )
            raise err from exc
        _audit_agent(
            "submit_agent_task",
            t0,
            success=True,
            workdir=workdir,
            path=normalized_path,
            runtime=runtime,
            profile=profile,
            model=model,
            correlation_id=correlation_id,
            idempotency_key=idempotency_key,
            task_id=result.get("task_id"),
            status=result.get("status"),
        )
        return result

    monitor_meta = {}
    if settings.agent_apps_enabled:
        from .agent_apps import TASK_MONITOR_URI

        monitor_meta = {"meta": {"ui": {"resourceUri": TASK_MONITOR_URI}}}

    @mcp.tool(annotations=AGENT_READ_ANNOTATIONS, **monitor_meta)
    async def list_agent_tasks(
        workdir: Annotated[
            str,
            Field(min_length=1, max_length=32, description="Exact configured Agent workdir alias"),
        ],
        status: Annotated[
            Literal["active", "terminal", "all"], Field(description="Task state filter")
        ] = "active",
        limit: Annotated[
            int, Field(ge=1, le=100, strict=True, description="Maximum tasks to return")
        ] = 20,
        cursor: Annotated[
            str | None,
            Field(default=None, max_length=2048, description="Opaque continuation cursor"),
        ] = None,
    ) -> dict[str, Any]:
        """List a bounded page of tasks owned by one explicitly named Agent workdir."""
        selected = registry.get(workdir)
        if (
            selected is None
            or selected.policy.agent_mode == AGENT_MODE_DISABLED
            or not selected.policy.agent_runtimes
        ):
            raise ToolError("INVALID_REQUEST: workdir is not Agent-enabled")
        params: dict[str, Any] = {"workdir": workdir, "status": status, "limit": limit}
        if cursor is not None:
            params["cursor"] = cursor
        return await _simple_agent_call(
            client,
            "list_agent_tasks",
            "task.list",
            params,
            workdir=workdir,
        )

    @mcp.tool(annotations=AGENT_READ_ANNOTATIONS)
    async def get_agent_task(
        task_id: Annotated[str, Field(description="ServerFS Agent task identifier")],
    ) -> dict[str, Any]:
        """Get the normalized state/result or pending interaction for one Agent task."""
        return await _simple_agent_call(
            client,
            "get_agent_task",
            "task.get",
            {"task_id": task_id},
            task_id=task_id,
        )

    @mcp.tool(annotations=AGENT_READ_ANNOTATIONS)
    async def read_agent_task_events(
        task_id: Annotated[str, Field(description="ServerFS Agent task identifier")],
        after_event_id: Annotated[
            int, Field(default=0, ge=0, description="Return events after this cursor")
        ] = 0,
        limit: Annotated[
            int, Field(default=100, ge=1, le=500, description="Maximum normalized events")
        ] = 100,
    ) -> dict[str, Any]:
        """Read cursor-paginated normalized task events; never raw provider stdout/stderr."""
        return await _simple_agent_call(
            client,
            "read_agent_task_events",
            "task.events",
            {"task_id": task_id, "after_event_id": after_event_id, "limit": limit},
            task_id=task_id,
        )

    @mcp.tool(annotations=AGENT_READ_ANNOTATIONS)
    async def read_agent_task_result(
        task_id: Annotated[str, Field(description="ServerFS Agent task identifier")],
        offset_bytes: Annotated[
            int,
            Field(default=0, ge=0, description="UTF-8 result byte offset"),
        ] = 0,
        max_bytes: Annotated[
            int,
            Field(default=65_536, ge=1, le=65_536, description="Maximum UTF-8 bytes to return"),
        ] = 65_536,
        snapshot_id: Annotated[
            str | None,
            Field(
                default=None,
                min_length=1,
                max_length=128,
                description=(
                    "Snapshot ID from get_agent_task or first result page; "
                    "required for subsequent partial pages"
                ),
            ),
        ] = None,
    ) -> dict[str, Any]:
        """Read UTF-8 result bytes; bind subsequent partial pages to their snapshot ID."""
        return await _simple_agent_call(
            client,
            "read_agent_task_result",
            "task.result.read",
            {
                "task_id": task_id,
                "offset_bytes": offset_bytes,
                "max_bytes": max_bytes,
                **({"snapshot_id": snapshot_id} if snapshot_id is not None else {}),
            },
            task_id=task_id,
            offset_bytes=offset_bytes,
            max_bytes=max_bytes,
        )

    async def respond_agent_approval(
        task_id: Annotated[str, Field(description="ServerFS Agent task identifier")],
        request_id: Annotated[str, Field(description="Pending approval request identifier")],
        decision: Annotated[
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
        ] = None,
        option_id: Annotated[
            str | None,
            Field(default=None, description="Exact option_id offered by an ACP approval request"),
        ] = None,
        granted_permission_ids: Annotated[
            list[str] | None,
            Field(
                default=None,
                description="Optional subset of permission IDs from the pending request",
            ),
        ] = None,
    ) -> dict[str, Any]:
        """Resolve a pending approval or revoke a bounded read-only grant; no permanent grants."""
        if decision in ("approve_task_readonly", "revoke_task_readonly") and (
            option_id is not None or granted_permission_ids is not None
        ):
            raise ToolError(
                "INVALID_APPROVAL_DECISION: read-only consent cannot select provider options"
            )
        params: dict[str, Any] = {"task_id": task_id, "request_id": request_id}
        if decision is not None:
            params["decision"] = decision
        if option_id is not None:
            params["option_id"] = option_id
        if granted_permission_ids is not None:
            params["granted_permission_ids"] = granted_permission_ids
        return await _simple_agent_call(
            client,
            "respond_agent_approval",
            "task.approval.respond",
            params,
            task_id=task_id,
            request_id=request_id,
            **({"decision": decision} if decision is not None else {}),
            **({"option_id": option_id} if option_id is not None else {}),
        )

    if settings.agent_elicitation_enabled:
        from .agent_approval_elicitation import register_elicited_approval

        register_elicited_approval(
            mcp,
            get_task=get_agent_task,
            respond=respond_agent_approval,
            annotations=AGENT_APPROVAL_ANNOTATIONS,
        )
    else:
        mcp.tool(annotations=AGENT_APPROVAL_ANNOTATIONS)(respond_agent_approval)

    @mcp.tool(annotations=AGENT_QUESTION_ANNOTATIONS)
    async def answer_agent_question(
        task_id: Annotated[str, Field(description="ServerFS Agent task identifier")],
        request_id: Annotated[str, Field(description="Pending question request identifier")],
        answers: Annotated[
            list[AgentQuestionAnswer],
            Field(min_length=1, description="One answer for every pending question"),
        ],
    ) -> dict[str, Any]:
        """Answer one pending Agent question set.

        Supports option selection, multiple choice and free text as represented
        by the provider-neutral pending request returned by get_agent_task.
        """
        return await _simple_agent_call(
            client,
            "answer_agent_question",
            "task.question.answer",
            {
                "task_id": task_id,
                "request_id": request_id,
                "answers": [answer.model_dump(exclude_none=True) for answer in answers],
            },
            task_id=task_id,
            request_id=request_id,
            answer_count=len(answers),
        )

    @mcp.tool(annotations=AGENT_MESSAGE_ANNOTATIONS)
    async def send_agent_message(
        task_id: Annotated[str, Field(description="Active ServerFS Agent task identifier")],
        message: Annotated[
            str,
            Field(
                description=(
                    "Narrow follow-up for the active task; include only information required "
                    "to steer the current objective without expanding its authorized scope"
                )
            ),
        ],
    ) -> dict[str, Any]:
        """Steer an active task with a narrow follow-up when live_steer is supported.

        Keep steering within the task's existing authorized objective and mutation scope.
        If the requested work is a distinct objective, submit a new atomic task instead.
        For a terminal task, submit a new atomic task. Use continue_from_task_id only on
        supported v1 endpoints, never on signed-v2 Core endpoints. Runtimes such as
        Claude or Qoder may reject live steering even while active.
        """
        return await _simple_agent_call(
            client,
            "send_agent_message",
            "task.message.send",
            {"task_id": task_id, "message": message},
            task_id=task_id,
            message_bytes=len(message.encode("utf-8")),
        )

    @mcp.tool(annotations=AGENT_CANCEL_ANNOTATIONS)
    async def cancel_agent_task(
        task_id: Annotated[str, Field(description="ServerFS Agent task identifier")],
    ) -> dict[str, Any]:
        """Cancel or interrupt an active Agent task; repeated cancellation is safe."""
        return await _simple_agent_call(
            client,
            "cancel_agent_task",
            "task.cancel",
            {"task_id": task_id},
            task_id=task_id,
        )


async def _simple_agent_call(
    client: AgentBridgeClient,
    tool: str,
    method: str,
    params: dict[str, Any],
    **audit_fields: object,
) -> dict[str, Any]:
    t0 = time.monotonic()
    try:
        result = await client.call(method, params)
    except Exception as exc:
        err = _agent_tool_error(exc)
        _audit_agent(
            tool,
            t0,
            success=False,
            error_code=_tool_error_code(err),
            **audit_fields,
        )
        raise err from exc
    correlation_id = result.get("correlation_id")
    if isinstance(correlation_id, str):
        audit_fields.setdefault("correlation_id", correlation_id)
    _audit_agent(tool, t0, success=True, **audit_fields)
    return result


def _authorize_submit(
    registry: WorkdirRegistry,
    workdir: str,
    runtime: str,
    profile: str,
) -> Workdir:
    if not _valid_runtime_id(runtime):
        raise ToolError("INVALID_REQUEST: malformed Agent runtime identifier")
    wd = registry.get(workdir)
    if wd is None:
        raise ToolError(f"WORKDIR_NOT_FOUND: {workdir!r} is not a configured workdir")
    if wd.agent_mode == AGENT_MODE_DISABLED:
        raise ToolError(f"AGENT_DISABLED: Agent delegation is disabled for {workdir}")
    if runtime not in wd.agent_runtimes:
        raise ToolError(
            f"AGENT_RUNTIME_NOT_ALLOWED: runtime {runtime!r} is not allowed for {workdir}"
        )

    rank = {
        AGENT_MODE_REVIEW: 1,
        AGENT_MODE_WORKSPACE_WRITE: 2,
    }
    if profile not in rank or rank[profile] > rank.get(wd.agent_mode, 0):
        raise ToolError(
            f"AGENT_PROFILE_NOT_ALLOWED: profile {profile!r} is not allowed for {workdir}"
        )
    if runtime in {"codex", "claude", "qoder"} and profile != AGENT_MODE_WORKSPACE_WRITE:
        raise ToolError(
            f"AGENT_PROFILE_NOT_ALLOWED: native {runtime} currently requires workspace-write"
        )
    return wd


def _valid_runtime_id(runtime: str) -> bool:
    return (
        runtime in {"codex", "claude", "qoder"}
        or re.fullmatch(r"acp-[a-z][a-z0-9_-]{0,27}", runtime) is not None
    )


def _validate_agent_cwd(wd: Workdir, path: str, settings: Settings) -> str:
    """Validate one Agent starting directory through the filesystem backend.

    `relative_cwd` is a ServerFS virtual path with "/" separators on every
    platform; the platform kernel only ever sees an already-validated
    ``ResolvedPath``. The directory pre-open contract is the same one
    find/search use, so PATH_NOT_FOUND / NOT_A_DIRECTORY / BACKEND_* codes
    are identical across both channels and both platforms.
    """
    try:
        resolved = resolve_workdir_path(
            wd,
            path,
            allow_hidden=wd.policy.allow_hidden,
            deny_policy=deny_policy_from_workdir(wd),
        )
        session = get_backend().open_session(resolved.workdir)
        session.validate_directory(resolved)
    except PathSecurityError as exc:
        raise ToolError(f"{exc.code}: {wd.alias}:{path} — {exc.message}") from exc
    except BackendError as exc:
        raise ToolError(f"{exc.code}: {wd.alias}:{path} — {exc.message}") from exc
    except OSError as exc:
        raise fs_error(exc, wd.alias, path) from exc
    return resolved.rel_path


def _allowed_runtimes(registry: WorkdirRegistry) -> set[str]:
    allowed: set[str] = set()
    for wd in registry.all_workdirs():
        allowed.update(wd.agent_runtimes)
    return allowed


def _agent_tool_error(exc: Exception) -> ToolError:
    if isinstance(exc, ToolError):
        return exc
    if isinstance(exc, AgentBridgeRemoteError):
        return ToolError(f"{exc.code}: {exc.message}")
    if isinstance(exc, AgentBridgeUnavailable):
        return ToolError("AGENT_BRIDGE_UNAVAILABLE: Agent Bridge is unavailable")
    if isinstance(exc, AgentBridgeInvalidRequest):
        return ToolError(f"INVALID_REQUEST: {exc}")
    if isinstance(exc, AgentBridgeClientError):
        return ToolError("AGENT_BRIDGE_PROTOCOL_ERROR: Agent Bridge protocol failure")
    return ToolError("AGENT_BRIDGE_ERROR: Agent Bridge request failed")


def _audit_agent(
    tool: str,
    t0: float,
    *,
    success: bool,
    error_code: str | None = None,
    **fields: object,
) -> None:
    record: dict[str, object] = {
        "schema_version": 1,
        "tool": tool,
        "duration_ms": round((time.monotonic() - t0) * 1000, 1),
        "success": success,
    }
    if error_code is not None:
        record["error_code"] = error_code
    record.update(fields)
    jsonlog.info("tool_call", **record)
    from .otel_metrics import observe_tool

    observe_tool(tool, record["duration_ms"], success)


def _tool_error_code(exc: ToolError) -> str:
    return str(exc).split(":", 1)[0].strip()
