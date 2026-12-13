"""Provider-neutral task orchestration for the Agent Bridge."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import sqlite3
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from .adapters.base import AgentAdapter, ReconcileResult, TaskContext
from .approval_scope import (
    TASK_READONLY_DECISIONS,
    outside_workdir_write,
    strip_unverified_readonly_consent,
)
from .diagnostics import DiagnosticOperation, DiagnosticRecorder
from .errors import BridgeError
from .lease_identity import NO_LEGACY_SLOT
from .lease_identity import describe as describe_lease
from .leases import LeaseHandle, LeaseManager
from .manifest import build_manifest
from .models import (
    TERMINAL_STATUSES,
    AgentProfile,
    ApprovalDecision,
    ReconciliationStatus,
    RequestKind,
    RequestStatus,
    TaskRecord,
    TaskStatus,
)
from .observability import BridgeObservationMetrics, normalize_runtime_family
from .policy import PolicyRegistry, redact_host_path
from .preflight import TaskPreflight
from .recovery import ActiveGuardManager
from .repo_ops import RepoCleanupUnproven, RepoOpsRunner
from .result_spool import ResultMetadata, ResultSpool, utf8_prefix
from .store import TaskStore
from .submission_identity import (
    CoreExecutionIdentity,
    CoreRetryKey,
    measure_execution_identity,
    measure_root_identity,
)
from .util import is_expired, new_id, seconds_until, utc_after, utc_before

_PROVIDER_CANCEL_TIMEOUT_SECONDS = 10.0
_MAX_MODEL_ID_BYTES = 512
_CHECKPOINT_PRIVATE_RE = re.compile(
    r"(?i)\b(?:authorization|cookie|api[_-]?key|token|password|passwd|secret|credential|"
    r"private[_-]?key)\b[\"']?\s*[:=]|\bBearer\s+\S|"
    r"--?(?:api[-_]?key|token|password|passwd|secret)\s+|-----BEGIN [^-]*PRIVATE KEY-----"
)
_CHECKPOINT_PATH_RE = re.compile(r"(?<![\w:/\\])(?:/[^\s/]|[A-Za-z]:[\\/]|\\\\)")


@dataclass(frozen=True)
class BridgeLimits:
    max_prompt_bytes: int = 65_536
    max_final_response_bytes: int = 262_144
    max_spooled_result_bytes: int = 8 * 1024 * 1024
    max_result_chunk_bytes: int = 65_536
    result_preview_bytes: int = 65_536
    task_timeout_seconds: int = 7200
    interaction_timeout_seconds: int = 1800
    retention_seconds: int = 168 * 60 * 60
    max_event_bytes: int = 65_536
    max_interaction_bytes: int = 65_536
    max_message_bytes: int = 65_536
    max_events_per_task: int = 10_000
    max_active_tasks: int = 4

    def __post_init__(self) -> None:
        for name in (
            "max_prompt_bytes",
            "max_final_response_bytes",
            "max_spooled_result_bytes",
            "max_result_chunk_bytes",
            "result_preview_bytes",
            "task_timeout_seconds",
            "interaction_timeout_seconds",
            "retention_seconds",
            "max_event_bytes",
            "max_interaction_bytes",
            "max_message_bytes",
            "max_events_per_task",
            "max_active_tasks",
        ):
            if type(getattr(self, name)) is not int or getattr(self, name) < 1:
                raise ValueError(f"{name} must be a positive integer")
        if self.max_spooled_result_bytes < self.max_final_response_bytes:
            raise ValueError("max_spooled_result_bytes must not be smaller than inline limit")
        if self.result_preview_bytes > self.max_final_response_bytes:
            raise ValueError("result_preview_bytes must fit the inline response limit")


def effective_provider_active(
    result: ReconcileResult, *, prior_bridge_execution_stopped: bool
) -> bool | None:
    """Combine the adapter's provider semantics with the supervisor's OS-liveness proof.

    The two are deliberately different kinds of knowledge. Qoder answers ``None`` because its SDK
    does not report whether the old process is still alive, and it must not be made to guess: a
    provider adapter that fabricates OS state would put containment knowledge in the wrong layer and
    would have to be repeated for every runtime. The supervisor knows, because it holds the per-user
    lifecycle lease and it created the SID-scoped named Job Object rather than finding one -- and a
    job object is destroyed once its last handle is closed, which is what delivers kill-on-close to
    every member.

    What ``False`` means here is stated precisely, because the two things are easy to run together:
    an inactive provider is one that **cannot continue running Agent or tool logic**. It is not a
    claim that every related process object has been destroyed. Windows termination is
    asynchronous -- ``TerminateProcess`` stops the threads and cancels pending I/O, and the process
    object signals only afterwards, measured at a fraction of a millisecond later on this host --
    so object and I/O teardown can still be finishing. The recovery guard exists to stop a second
    writer meeting a first one that is still *executing*; it does not need the first one's corpse
    to be buried first.

    Only the *startup* path calls this, and only in one direction: an unknown becomes inactive when
    containment is proven. An adapter that reports the provider as **active** is never overridden,
    and the live reconciliation path keeps its conservative behaviour untouched. Both startup
    callers obey it -- the non-terminal task loop and the stale-guard scan, which sees the
    terminal-task case the first loop cannot reach.
    """
    if result.provider_active is None and prior_bridge_execution_stopped:
        return False
    return result.provider_active


class BridgeService:
    def __init__(
        self,
        *,
        store: TaskStore,
        policies: PolicyRegistry,
        adapters: dict[str, AgentAdapter],
        lease_manager: LeaseManager,
        limits: BridgeLimits | None = None,
        preflight: TaskPreflight | None = None,
        prior_bridge_execution_stopped: bool = False,
        observation_metrics: BridgeObservationMetrics | None = None,
        diagnostic_recorder: DiagnosticRecorder | None = None,
    ):
        self.store = store
        self.policies = policies
        self.adapters = dict(adapters)
        self.lease_manager = lease_manager
        self.observation_metrics = observation_metrics or BridgeObservationMetrics()
        self.diagnostic_recorder = diagnostic_recorder or DiagnosticRecorder()
        self._diagnostic_sequences: dict[str, int] = {}
        self._diagnostic_execution_started: dict[str, float] = {}
        self._diagnostic_wait_started: dict[str, tuple[float, str]] = {}
        self._diagnostic_queued_at: dict[str, float] = {}
        self.limits = limits or BridgeLimits()
        self.preflight = preflight
        #: The supervisor's proof that the previous generation's *execution* has stopped: true only
        #: when a supervisor holds the per-user lifecycle lease and created the named Job Object,
        #: which together mean the object that held the old provider tree is gone and Windows has
        #: delivered termination to its members. Not a claim about process objects being destroyed.
        #: False for an unsupervised launch, deliberately.
        self._prior_bridge_execution_stopped = prior_bridge_execution_stopped
        self.result_spool = ResultSpool(store.state_dir)
        self.repo_ops = RepoOpsRunner()
        self.guard_manager = ActiveGuardManager(
            lease_manager.lock_dir,
            shared_gid=lease_manager.shared_gid,
        )
        self._background: dict[str, asyncio.Task[None]] = {}
        self._leases: dict[str, LeaseHandle] = {}
        # An unproven Repo Ops stop must retain its OS lease until the Bridge exits.
        self._repo_cleanup_leases: list[LeaseHandle] = []
        self._pending_waiters: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._approval_advice_cache: dict[str, dict[str, dict[str, Any]]] = {}
        self._user_cancelled: set[str] = set()
        self._submit_lock = asyncio.Lock()
        self._cancel_lock = asyncio.Lock()
        self._closed = False

    async def start(self) -> int:
        self._gc_retained()
        return await self._reconcile_startup()

    def _diagnostic_call(self, method: str, *args: Any, **kwargs: Any) -> Any:
        try:
            return getattr(self.diagnostic_recorder, method)(*args, **kwargs)
        except Exception:
            return None

    def _observe_metric(self, method: str, *args: Any) -> None:
        try:
            getattr(self.observation_metrics, method)(*args)
        except Exception:
            pass

    def _diagnostic_record(
        self, task_id: str, kind: str, started: float, ended: float, **fields: Any
    ) -> None:
        try:
            sequence = self._diagnostic_sequences.get(task_id, 0)
            operation = DiagnosticOperation(
                kind=kind,
                duration_seconds=max(0.0, ended - started),
                sequence=sequence,
                **fields,
            )
            recorded = self._diagnostic_call("record", task_id, operation)
            if recorded is True:
                self._diagnostic_sequences[task_id] = sequence + 1
        except Exception:
            pass

    def observability_snapshot(self) -> dict[str, Any]:
        return self.observation_metrics.snapshot(self.store, self.adapters.keys())

    def _transition_terminal(self, task_id: str, status: TaskStatus, **kwargs: Any) -> bool:
        current = self.store.get_task(task_id)
        if TaskStatus(current.status) in TERMINAL_STATUSES:
            return False
        boundary = time.perf_counter()
        terminal = self.store.transition_task(task_id, status, **kwargs)
        try:
            self._close_diagnostic_segments(task_id, boundary)
            self._observe_metric("observe_terminal", terminal)
            self._diagnostic_call(
                "seal_task",
                task_id,
                TaskStatus(terminal.status).value,
                completed_at=boundary,
            )
        finally:
            self._clear_diagnostic_bookkeeping(task_id)
        return True

    def _clear_diagnostic_bookkeeping(self, task_id: str) -> None:
        self._diagnostic_sequences.pop(task_id, None)
        self._diagnostic_queued_at.pop(task_id, None)
        self._diagnostic_execution_started.pop(task_id, None)
        self._diagnostic_wait_started.pop(task_id, None)

    def _close_diagnostic_segments(self, task_id: str, boundary: float) -> None:
        execution_started = self._diagnostic_execution_started.pop(task_id, None)
        if execution_started is not None:
            self._diagnostic_record(task_id, "agent.execution", execution_started, boundary)
        waiting = self._diagnostic_wait_started.pop(task_id, None)
        if waiting is not None:
            self._diagnostic_record(
                task_id,
                "agent.waiting_external",
                waiting[0],
                boundary,
                interaction_class=waiting[1],
            )

    def _close_diagnostic_wait(self, task_id: str) -> None:
        waiting = self._diagnostic_wait_started.pop(task_id, None)
        if waiting is not None:
            self._diagnostic_record(
                task_id,
                "agent.waiting_external",
                waiting[0],
                time.perf_counter(),
                interaction_class=waiting[1],
            )

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for task_id in list(self._background):
            try:
                record = self.store.get_task(task_id)
                adapter = self.adapters.get(record.runtime)
                if adapter is not None:
                    await self._request_provider_cancel(adapter, task_id)
            except Exception:
                pass
        tasks = list(self._background.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for task_id in list(self._leases):
            try:
                task = self.store.get_task(task_id)
            except BridgeError:
                self._release_lease(task_id)
                continue
            if TaskStatus(task.status) not in TERMINAL_STATUSES:
                self._transition_terminal(
                    task_id,
                    TaskStatus.INTERRUPTED,
                    error_code="BRIDGE_SHUTDOWN",
                    error_message="bridge stopped while task was active",
                )
                self._try_append_event(
                    task_id, "task.interrupted", {"error_code": "BRIDGE_SHUTDOWN"}
                )
            self._release_lease(task_id)
        for request_id, waiter in list(self._pending_waiters.items()):
            self._pending_waiters.pop(request_id, None)
            if not waiter.done():
                waiter.cancel()
        if self.adapters:
            await asyncio.gather(
                *(adapter.close() for adapter in self.adapters.values()),
                return_exceptions=True,
            )
        if self.preflight is not None:
            await self.preflight.close()

    async def inspect_repo(
        self,
        *,
        workdir: str,
        view: str,
        paths: list[str],
    ) -> dict[str, Any]:
        if self._closed:
            raise BridgeError("BRIDGE_CLOSED", "bridge is closed")
        policy = self.policies.get(workdir)
        return await self.repo_ops.inspect(policy, view=view, paths=paths)

    async def run_repo_action(
        self,
        *,
        workdir: str,
        action: str,
        path: str | None,
        release_tag: str | None = None,
        require_current_core_grant: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        if self._closed:
            raise BridgeError("BRIDGE_CLOSED", "bridge is closed")
        policy = self.policies.get(workdir)
        selected = next((item for item in policy.repo_actions if item.name == action), None)
        if selected is None:
            raise BridgeError("REPO_ACTION_NOT_ALLOWED", "repo action is not allowlisted")
        # Every executable action takes the exclusive writer lease, even when the operator
        # declares it logically read-only. This closes the integrity-check/exec TOCTOU window
        # against concurrent ServerFS or Agent writers and preserves read-only workdir semantics.
        async with self._repo_write_lease(
            policy, require_current_core_grant=require_current_core_grant
        ):
            if release_tag is not None:
                return await self.repo_ops.run_action(
                    policy, action_name=action, path=path, release_tag=release_tag
                )
            return await self.repo_ops.run_action(policy, action_name=action, path=path)

    async def commit_repo_changes(
        self,
        *,
        workdir: str,
        paths: list[str],
        message: str,
        require_current_core_grant: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        if self._closed:
            raise BridgeError("BRIDGE_CLOSED", "bridge is closed")
        policy = self.policies.get(workdir)
        async with self._repo_write_lease(
            policy, require_current_core_grant=require_current_core_grant
        ):
            return await self.repo_ops.commit(policy, paths=paths, message=message)

    async def push_repo(
        self, *, workdir: str, require_current_core_grant: Callable[[], None] | None = None
    ) -> dict[str, Any]:
        if self._closed:
            raise BridgeError("BRIDGE_CLOSED", "bridge is closed")
        policy = self.policies.get(workdir)
        async with self._repo_write_lease(
            policy, require_current_core_grant=require_current_core_grant
        ):
            return await self.repo_ops.push(policy)

    @asynccontextmanager
    async def _repo_write_lease(
        self, policy, *, require_current_core_grant: Callable[[], None] | None = None
    ) -> AsyncIterator[None]:
        if not policy.repo_ops_enabled:
            raise BridgeError("REPO_OPS_DISABLED", "Repo Ops is disabled for this workdir")
        if policy.read_only:
            raise BridgeError(
                "WORKDIR_READ_ONLY",
                "Repo Ops commits, pushes, and named actions require a writable workdir",
            )
        for active_task_id in self._leases:
            try:
                if self.store.get_task(active_task_id).lease_id == policy.lease_id:
                    raise BridgeError("WORKDIR_BUSY", "workdir already has an active writer")
            except BridgeError as exc:
                if exc.code == "WORKDIR_BUSY":
                    raise
                continue
        await self._reconcile_guard(policy.lease_id)
        lease = self.lease_manager.acquire_exclusive(policy.lease_id)
        try:
            # Recovery can await a provider. Recheck signed admission before
            # handing the exclusive lease to an executable Repo Ops action.
            if require_current_core_grant is not None:
                require_current_core_grant()
            yield
        except RepoCleanupUnproven:
            self._repo_cleanup_leases.append(lease)
            raise
        except BaseException:
            lease.release()
            raise
        else:
            lease.release()

    async def list_runtimes(self, *, allowed: frozenset[str] | None = None) -> dict[str, Any]:
        runtimes = []
        for name in sorted(self.adapters):
            if allowed is not None and name not in allowed:
                continue
            try:
                info = await self.adapters[name].probe()
            except Exception:
                info = None
            if info is None:
                runtimes.append({"name": name, "available": False})
            else:
                runtimes.append(info.to_dict())
        return {"runtimes": runtimes}

    async def list_core_runtimes(
        self, *, workdir: str, policy_revision: str, may_submit: bool
    ) -> dict[str, Any]:
        """Private negotiation for an authenticated alias; no new provider is started."""
        policy = self.policies.get(workdir)
        catalog = await self.list_runtimes(allowed=policy.runtimes)
        capabilities = {}
        if may_submit and not self._closed:
            for entry in catalog["runtimes"]:
                name = entry["name"]
                adapter = self.adapters.get(name)
                if (
                    entry.get("available") is not True
                    or adapter is None
                    or adapter.signed_v2_retry_supported is not True
                ):
                    continue
                try:
                    _, cwd = self.policies.authorize(
                        workdir=workdir, runtime=name, profile="workspace-write", relative_cwd=""
                    )
                    digest = await self._observe_provider_context(adapter, cwd=cwd, required=True)
                    identity = self._measure_core_execution(
                        runtime=name,
                        workdir=workdir,
                        profile="workspace-write",
                        path="",
                        adapter=adapter,
                        expected_cwd=cwd,
                        policy_revision=policy_revision,
                        digest=digest,
                    )
                    if identity is not None and adapter.signed_v2_retry_supported is True:
                        capabilities[name] = {"signed_v2_idempotency": True}
                except (BridgeError, OSError, ValueError):
                    continue
        if capabilities:
            # Old Cores project only runtimes[]; they must not advertise an
            # option their local submission path still rejects.
            catalog["signed_v2_capabilities"] = capabilities
        return catalog

    async def list_models(
        self,
        *,
        runtime: str,
        workdir: str | None = None,
        task_prompt: str | None = None,
        path: str = "",
        profile: str = AgentProfile.WORKSPACE_WRITE.value,
    ) -> dict[str, Any]:
        if self._closed:
            raise BridgeError("BRIDGE_CLOSED", "bridge is closed")
        if not isinstance(runtime, str) or not runtime:
            raise BridgeError("INVALID_REQUEST", "runtime must be a non-empty string")
        advice_mode = (
            workdir is not None
            or task_prompt is not None
            or path != ""
            or profile != AgentProfile.WORKSPACE_WRITE.value
        )
        if advice_mode and (
            not isinstance(workdir, str) or not workdir or not isinstance(task_prompt, str)
        ):
            raise BridgeError("INVALID_REQUEST", "model advice requires workdir and task_prompt")
        if not isinstance(path, str):
            raise BridgeError("INVALID_REQUEST", "path must be a string")
        adapter = self.adapters.get(runtime)
        if adapter is None:
            raise BridgeError("AGENT_RUNTIME_UNAVAILABLE", f"runtime is unavailable: {runtime}")
        try:
            info = await adapter.probe()
        except Exception:
            info = None
        if info is None or not info.available:
            result: dict[str, Any] = {
                "runtime": runtime,
                "status": "unavailable",
                "scope": "none",
                "source": runtime,
                "models": [],
                "detail": "runtime is unavailable",
            }
        else:
            try:
                result = await adapter.list_models()
            except Exception:
                result = {
                    "runtime": runtime,
                    "status": "unavailable",
                    "scope": "none",
                    "source": runtime,
                    "models": [],
                    "detail": "model discovery failed",
                }
        if not advice_mode:
            return result

        assert workdir is not None and task_prompt is not None
        try:
            requested_profile = AgentProfile(profile)
        except ValueError as exc:
            raise BridgeError("AGENT_PROFILE_NOT_ALLOWED", "unknown agent profile") from exc
        if (
            runtime in {"codex", "claude", "qoder"}
            and requested_profile is not AgentProfile.WORKSPACE_WRITE
        ):
            raise BridgeError(
                "AGENT_PROFILE_NOT_ALLOWED",
                f"native {runtime} currently requires workspace-write",
            )
        normalized_path = _normalize_submission_path(path)
        self.policies.authorize(
            workdir=workdir,
            runtime=runtime,
            profile=requested_profile,
            relative_cwd=normalized_path,
        )
        if len(task_prompt.encode("utf-8")) > self.limits.max_prompt_bytes:
            raise BridgeError("AGENT_PROMPT_TOO_LARGE", "agent prompt exceeds configured limit")

        if (
            result.get("status") != "ok"
            or not isinstance(result.get("models"), list)
            or not result["models"]
        ):
            result["model_advice"] = {"status": "not_applicable", "automatic": False}
            return result
        if self.preflight is None:
            result["model_advice"] = {"status": "disabled", "automatic": False}
            return result
        try:
            result["model_advice"] = await self.preflight.advise_model(
                runtime=runtime,
                workdir=workdir,
                path=normalized_path,
                profile=requested_profile.value,
                prompt=task_prompt,
                models=result["models"],
            )
        except Exception:
            result["model_advice"] = {"status": "unavailable", "automatic": False}
        return result

    async def _verify_core_continuation(
        self, adapter: AgentAdapter, task: TaskRecord, *, cwd: Path
    ) -> bool:
        try:
            async with asyncio.timeout(_PROVIDER_CANCEL_TIMEOUT_SECONDS):
                return await adapter.verify_native_continuation(task, cwd=cwd) is True
        except Exception:
            return False

    async def _verify_core_quiescence(
        self, adapter: AgentAdapter, task: TaskRecord, context: TaskContext
    ) -> bool:
        try:
            async with asyncio.timeout(_PROVIDER_CANCEL_TIMEOUT_SECONDS):
                return await adapter.verify_native_quiescence(task, context) is True
        except Exception:
            return False

    async def _observe_provider_context(
        self, adapter: AgentAdapter, *, cwd: Path, required: bool
    ) -> str | None:
        try:
            async with asyncio.timeout(10):
                return await adapter.observe_submission_context(
                    cwd=cwd, binding_key=self.store.provider_binding_key(), required=required
                )
        except Exception as exc:
            raise BridgeError(
                "CORE_NOT_AUTHORIZED", "Core provider identity is unavailable"
            ) from exc

    def _measure_core_execution(
        self,
        *,
        runtime: str,
        workdir: str,
        profile: str,
        path: str,
        adapter: AgentAdapter,
        expected_cwd: Path,
        policy_revision: str,
        digest: str | None,
    ) -> CoreExecutionIdentity | None:
        from .core_grants import core_workdir_policy_digest

        policy, cwd = self.policies.authorize(
            workdir=workdir, runtime=runtime, profile=profile, relative_cwd=path
        )
        if (
            cwd != expected_cwd
            or self.adapters.get(runtime) is not adapter
            or core_workdir_policy_digest(policy) != policy_revision
        ):
            raise BridgeError("CORE_NOT_AUTHORIZED", "Core capability is not authorized")
        if digest is None:
            return None
        return measure_execution_identity(
            policy=policy,
            cwd=cwd,
            relative_cwd=path,
            runtime=runtime,
            profile=profile,
            provider_digest=digest,
            policy_revision=policy_revision,
        )

    async def submit_task(
        self,
        *,
        runtime: str,
        workdir: str,
        path: str,
        profile: str,
        prompt: str,
        model: str | None = None,
        continue_from_task_id: str | None = None,
        correlation_id: str | None = None,
        idempotency_key: str | None = None,
        owner_core_id: str | None = None,
        owner_policy_revision: str | None = None,
        require_current_core_grant: Callable[[], None] | None = None,
        require_current_v1_admission: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        if self._closed:
            raise BridgeError("BRIDGE_CLOSED", "bridge is closed")
        if not isinstance(runtime, str) or not runtime:
            raise BridgeError("INVALID_REQUEST", "runtime must be a non-empty string")
        if not isinstance(workdir, str) or not workdir:
            raise BridgeError("INVALID_REQUEST", "workdir must be a non-empty string")
        if not isinstance(prompt, str):
            raise BridgeError("INVALID_REQUEST", "prompt must be a string")
        if not isinstance(path, str):
            raise BridgeError("INVALID_REQUEST", "path must be a string")
        if continue_from_task_id is not None and not isinstance(continue_from_task_id, str):
            raise BridgeError("INVALID_REQUEST", "continue_from_task_id must be a string")
        requested_model = _validate_requested_model(model)
        _validate_correlation_id(correlation_id)
        _validate_idempotency_key(idempotency_key)
        if owner_core_id is not None:
            from .core_grants import _id

            try:
                _id(owner_core_id)
            except ValueError as exc:
                raise BridgeError(
                    "CORE_NOT_AUTHORIZED", "Core capability is not authorized"
                ) from exc
        if owner_policy_revision is not None and owner_core_id is None:
            raise BridgeError("CORE_NOT_AUTHORIZED", "Core capability is not authorized")
        if require_current_core_grant is not None and owner_core_id is None:
            raise BridgeError("CORE_NOT_AUTHORIZED", "Core capability is not authorized")
        if require_current_v1_admission is not None:
            if owner_core_id is not None or require_current_core_grant is not None:
                raise BridgeError("CORE_NOT_AUTHORIZED", "Core capability is not authorized")
            require_current_v1_admission()
        core_retry_key = idempotency_key if owner_core_id is not None else None
        if (
            owner_core_id is not None
            and (continue_from_task_id is not None or core_retry_key is not None)
            and owner_policy_revision is None
        ):
            raise BridgeError("CORE_NOT_AUTHORIZED", "Core capability is not authorized")
        if owner_core_id is None:
            self._gc_retained()
        if len(prompt.encode("utf-8")) > self.limits.max_prompt_bytes:
            raise BridgeError("AGENT_PROMPT_TOO_LARGE", "agent prompt exceeds configured limit")
        try:
            requested_profile = AgentProfile(profile)
        except ValueError as exc:
            raise BridgeError("AGENT_PROFILE_NOT_ALLOWED", "unknown agent profile") from exc
        normalized_path = _normalize_submission_path(path)
        request_fingerprint = _submission_fingerprint(
            runtime=runtime,
            workdir=workdir,
            path=normalized_path,
            profile=requested_profile.value,
            prompt=prompt,
            requested_model=requested_model,
            continue_from_task_id=continue_from_task_id,
            correlation_id=correlation_id,
        )
        if owner_core_id is None and idempotency_key is not None:
            existing = self.store.get_task_by_idempotency_key(idempotency_key)
            if existing is not None:
                return _idempotent_submission_result(existing, request_fingerprint)

        policy, cwd = self.policies.authorize(
            workdir=workdir,
            runtime=runtime,
            profile=requested_profile,
            relative_cwd=normalized_path,
        )

        continue_native_session_id = None
        if owner_core_id is None and continue_from_task_id is not None:
            prior = self.store.get_task(continue_from_task_id)
            if prior.runtime != runtime or prior.workdir_alias != workdir:
                raise BridgeError(
                    "AGENT_SESSION_NOT_RESUMABLE",
                    "continued task must use the same runtime and workdir",
                )
            if (
                prior.profile == AgentProfile.REVIEW.value
                and requested_profile is AgentProfile.WORKSPACE_WRITE
            ):
                raise BridgeError(
                    "AGENT_PROFILE_NOT_ALLOWED",
                    "continuation cannot escalate from review to workspace-write",
                )
            if prior.native_session_id is None:
                raise BridgeError(
                    "AGENT_SESSION_NOT_RESUMABLE",
                    "prior task has no resumable native session",
                )
            continue_native_session_id = prior.native_session_id

        if (
            owner_core_id is None
            and continue_from_task_id is not None
            and TaskStatus(prior.status) not in TERMINAL_STATUSES
        ):
            raise BridgeError(
                "AGENT_SESSION_NOT_RESUMABLE",
                "continuation requires a completed prior task",
            )

        adapter = self.adapters.get(runtime)
        if adapter is None:
            raise BridgeError("AGENT_RUNTIME_UNAVAILABLE", f"runtime is unavailable: {runtime}")
        core_execution = None
        core_resume: TaskRecord | None = None

        observed_digest: str | None = None
        evidence_required = core_retry_key is not None or continue_from_task_id is not None

        def measure_current() -> CoreExecutionIdentity | None:
            if owner_core_id is None or owner_policy_revision is None:
                return None
            return self._measure_core_execution(
                runtime=runtime,
                workdir=workdir,
                profile=requested_profile.value,
                path=normalized_path,
                adapter=adapter,
                expected_cwd=cwd,
                policy_revision=owner_policy_revision,
                digest=observed_digest,
            )

        def require_current() -> None:
            # RPC-only process-local authorization, never a request parameter.
            if require_current_core_grant is not None:
                require_current_core_grant()
            if require_current_v1_admission is not None:
                require_current_v1_admission()

        async def refresh_identity() -> CoreExecutionIdentity | None:
            nonlocal observed_digest
            if owner_core_id is not None and owner_policy_revision is not None:
                observed_digest = await self._observe_provider_context(
                    adapter, cwd=cwd, required=evidence_required
                )
            require_current()
            return measure_current()

        def revalidate() -> None:
            require_current()
            if owner_core_id is not None and measure_current() != core_execution:
                raise BridgeError("CORE_NOT_AUTHORIZED", "Core execution identity changed")

        async def refresh_and_revalidate() -> None:
            if await refresh_identity() != core_execution:
                raise BridgeError("CORE_NOT_AUTHORIZED", "Core execution identity changed")

        def lookup_retry() -> dict[str, Any] | None:
            if core_retry_key is None:
                return None
            if core_execution is None or owner_core_id is None:
                raise BridgeError("CORE_NOT_AUTHORIZED", "Core provider identity is unavailable")
            existing = self.store.get_core_retry(
                core_id=owner_core_id,
                workdir_alias=workdir,
                identity=core_execution,
                key=core_retry_key,
                request_fingerprint=request_fingerprint,
            )
            if existing is None:
                return None
            result = _idempotent_submission_result(existing, request_fingerprint)
            result["idempotency_key"] = core_retry_key
            return result

        if owner_core_id is not None:
            core_execution = await refresh_identity()
            if continue_from_task_id is not None and core_execution is None:
                self.store.require_core_execution(
                    continue_from_task_id,
                    core_id=owner_core_id,
                    workdir_alias=workdir,
                    root_digest=measure_root_identity(policy.host_path),
                )
                raise BridgeError(
                    "AGENT_SESSION_NOT_RESUMABLE", "native session provenance is unavailable"
                )
            existing_retry = lookup_retry()
            if existing_retry is not None:
                return existing_retry
            if core_retry_key is not None:
                retry_now = self.store.observe_core_retry_time()
                CoreRetryKey.parse(core_retry_key, now=retry_now).validate_new(
                    now=retry_now, retention_seconds=self.limits.retention_seconds
                )
            # Retry lookup precedes predecessor eligibility: a retained matching
            # continuation claim must survive later changes to its old head.
            if continue_from_task_id is not None:
                core_resume = self.store.get_core_continuation(
                    continue_from_task_id,
                    core_id=owner_core_id,
                    workdir_alias=workdir,
                    identity=core_execution,
                )
                continue_native_session_id = core_resume.native_session_id
            self._gc_retained()
        try:
            runtime_info = await adapter.probe()
        except Exception:
            runtime_info = None
        if runtime_info is None:
            raise BridgeError("AGENT_RUNTIME_UNAVAILABLE", f"runtime is unavailable: {runtime}")
        if requested_model is not None and not runtime_info.model_override:
            raise BridgeError(
                "AGENT_MODEL_OVERRIDE_UNSUPPORTED",
                "runtime does not support model override",
            )

        preflight_result: dict[str, Any] | None = None
        routing_advice: dict[str, Any] | None = None
        if self.preflight is not None:
            try:
                preflight_result = await self.preflight.evaluate(
                    runtime=runtime,
                    workdir=workdir,
                    path=normalized_path,
                    profile=requested_profile.value,
                    prompt=prompt,
                    is_continuation=continue_from_task_id is not None,
                )
            except Exception:
                preflight_result = {"status": "unavailable"}
            routing_advice = _routing_advice_from_preflight(
                preflight_result,
                requested_runtime=runtime,
            )

        deadline_at = utc_after(self.limits.task_timeout_seconds)
        advisor_manifest = {
            "enabled": self.preflight is not None,
            "preflight_status": (
                preflight_result.get("status") if isinstance(preflight_result, dict) else "disabled"
            ),
        }
        _, manifest_json, manifest_sha256 = build_manifest(
            runtime_info=runtime_info,
            policy=policy,
            relative_cwd=normalized_path,
            profile=requested_profile.value,
            requested_model=requested_model,
            limits=asdict(self.limits),
            advisor=advisor_manifest,
            continue_from_task_id=continue_from_task_id,
            correlation_id=correlation_id,
            idempotency_key=idempotency_key,
            deadline_at=deadline_at,
        )

        async with self._submit_lock:
            await refresh_and_revalidate()
            existing_retry = lookup_retry()
            if existing_retry is not None:
                return existing_retry
            if owner_core_id is None and idempotency_key is not None:
                existing = self.store.get_task_by_idempotency_key(idempotency_key)
                if existing is not None:
                    return _idempotent_submission_result(existing, request_fingerprint)

            if core_resume is not None:
                if core_resume.task_id in self._background:
                    raise BridgeError(
                        "AGENT_SESSION_NOT_RESUMABLE", "native session is still active"
                    )
                proven = await self._verify_core_continuation(adapter, core_resume, cwd=cwd)
                require_current()
                if proven is not True or not self.store.mark_core_session_quiescent(core_resume):
                    raise BridgeError(
                        "AGENT_SESSION_NOT_RESUMABLE", "native session stop is unproven"
                    )
                await refresh_and_revalidate()

            staging = self._diagnostic_call("stage_submission")

            lease: LeaseHandle | None = None
            lease_observation: tuple[float, float, str] | None = None
            guard_created = False
            if requested_profile is AgentProfile.WORKSPACE_WRITE:
                locally_leased = False
                for active_task_id in self._leases:
                    try:
                        if self.store.get_task(active_task_id).lease_id == policy.lease_id:
                            locally_leased = True
                            break
                    except BridgeError:
                        continue
                if not locally_leased:
                    await self._reconcile_guard(policy.lease_id)
                started = time.perf_counter()
                try:
                    lease = self.lease_manager.acquire_exclusive(policy.lease_id)
                except BridgeError as exc:
                    outcome = "busy" if exc.code == "WORKDIR_BUSY" else "failure"
                    lease_ended = time.perf_counter()
                    elapsed = lease_ended - started
                    self._observe_metric("observe_lease", outcome, elapsed)
                    lease_observation = (started, lease_ended, outcome)
                    raise
                except Exception:
                    lease_ended = time.perf_counter()
                    elapsed = lease_ended - started
                    self._observe_metric("observe_lease", "failure", elapsed)
                    lease_observation = (started, lease_ended, "failure")
                    raise
                lease_ended = time.perf_counter()
                elapsed = lease_ended - started
                self._observe_metric("observe_lease", "acquired", elapsed)
                lease_observation = (started, lease_ended, "acquired")

            task_id = new_id("agt")
            try:
                revalidate()
                task = self.store.create_task(
                    task_id=task_id,
                    runtime=runtime,
                    workdir_alias=workdir,
                    workdir_slot=policy.slot if policy.slot is not None else NO_LEGACY_SLOT,
                    relative_cwd=normalized_path,
                    profile=requested_profile.value,
                    requested_model=requested_model,
                    deadline_at=deadline_at,
                    continue_from_task_id=continue_from_task_id,
                    correlation_id=correlation_id,
                    idempotency_key=idempotency_key if owner_core_id is None else None,
                    request_fingerprint=request_fingerprint,
                    manifest_json=manifest_json,
                    manifest_sha256=manifest_sha256,
                    max_active_tasks=self.limits.max_active_tasks,
                    owner_core_id=owner_core_id,
                    core_execution=core_execution,
                    core_retry_key=core_retry_key,
                    retry_retention_seconds=(
                        self.limits.retention_seconds if core_retry_key is not None else None
                    ),
                    core_resume=core_resume,
                )
                self._diagnostic_queued_at[task_id] = time.perf_counter()
                admitted = self._diagnostic_call(
                    "admit_task",
                    task_id,
                    normalize_runtime_family(runtime),
                    staging=staging,
                )
                if admitted and lease_observation is not None:
                    self._diagnostic_record(
                        task_id,
                        "agent.lease_acquire",
                        *lease_observation[:2],
                        outcome=lease_observation[2],
                    )
                if lease is not None:
                    self.guard_manager.create(
                        lease_id=policy.lease_id,
                        task_id=task_id,
                        runtime=runtime,
                        workdir_alias=workdir,
                        correlation_id=correlation_id,
                    )
                    guard_created = True
                    self._leases[task_id] = lease
                if preflight_result is not None:
                    self._try_append_event(task_id, "task.preflight", preflight_result)
                if routing_advice is not None:
                    self._try_append_event(task_id, "task.routing_advice", routing_advice)
                background = asyncio.create_task(
                    self._run_task(
                        task_id=task_id,
                        adapter=adapter,
                        cwd=cwd,
                        prompt=prompt,
                        requested_model=requested_model,
                        continue_native_session_id=continue_native_session_id,
                        core_execution=core_execution,
                        owner_policy_revision=owner_policy_revision,
                        core_resume=core_resume,
                    ),
                    name=f"serverfs-agent-{task_id}",
                )
            except Exception as exc:
                self._leases.pop(task_id, None)
                if guard_created:
                    self.guard_manager.remove(lease_id=policy.lease_id, task_id=task_id)
                if lease is not None:
                    lease.release()
                if "task" in locals():
                    self._transition_terminal(
                        task_id,
                        TaskStatus.INTERRUPTED,
                        error_code="BRIDGE_SCHEDULING_FAILED",
                        error_message="bridge could not schedule the task",
                    )
                elif (
                    core_retry_key is not None
                    and isinstance(exc, BridgeError)
                    and exc.code == "AGENT_IDEMPOTENCY_CONFLICT"
                ):
                    await refresh_and_revalidate()
                    existing_retry = lookup_retry()
                    if existing_retry is not None:
                        return existing_retry
                raise
            self._background[task_id] = background
            background.add_done_callback(
                lambda completed: self._background_done(task_id, completed)
            )
            result: dict[str, Any] = {
                "task_id": task.task_id,
                "status": task.status,
                "correlation_id": correlation_id,
                "idempotency_key": idempotency_key,
            }
            if preflight_result is not None:
                result["preflight"] = preflight_result
            if routing_advice is not None:
                result["routing_advice"] = routing_advice
            return result

    def _background_done(self, task_id: str, task: asyncio.Task[None]) -> None:
        self._background.pop(task_id, None)
        if not task.cancelled():
            task.exception()

    async def _request_provider_cancel(self, adapter: AgentAdapter, task_id: str) -> bool:
        try:
            async with asyncio.timeout(_PROVIDER_CANCEL_TIMEOUT_SECONDS):
                await adapter.cancel(task_id)
        except TimeoutError:
            return False
        except Exception:
            return False
        return True

    def _release_lease(self, task_id: str, *, clear_guard: bool = True) -> None:
        lease = self._leases.pop(task_id, None)
        if lease is None:
            return
        if clear_guard:
            try:
                task = self.store.get_task(task_id)
                if task.profile == AgentProfile.WORKSPACE_WRITE.value:
                    try:
                        self.guard_manager.remove(lease_id=task.lease_id, task_id=task_id)
                    except BridgeError:
                        pass
            except BridgeError:
                pass
        lease.release()

    async def _record_native_ids(
        self,
        task_id: str,
        native_session_id: str | None,
        native_turn_id: str | None,
    ) -> None:
        task = self.store.set_native_ids(
            task_id,
            native_session_id=native_session_id,
            native_turn_id=native_turn_id,
        )
        if task.profile == AgentProfile.WORKSPACE_WRITE.value:
            self.guard_manager.update_native_ids(
                lease_id=task.lease_id,
                task_id=task_id,
                native_session_id=native_session_id,
                native_turn_id=native_turn_id,
            )

    def _gc_retained(self) -> int:
        cutoff = utc_before(self.limits.retention_seconds)
        deleted = 0
        for task in self.store.list_terminal_before(cutoff):
            try:
                guard = self.guard_manager.read(task.lease_id)
            except BridgeError:
                continue
            if guard is not None and guard.payload.get("task_id") == task.task_id:
                continue
            # A final spool may have been published before a failed or
            # interrupted terminal transaction. It belongs to this expired
            # task even when the retained result is inline or partial.
            try:
                self.result_spool.delete(task.task_id)
            except BridgeError:
                continue
            deleted += self.store.delete_tasks([task.task_id])
        return deleted

    async def _probe_reconciliation(self, task_id: str) -> ReconcileResult:
        task = self.store.get_task(task_id)
        self._try_append_event(
            task_id,
            "runtime.reconcile_started",
            {"runtime": task.runtime},
        )
        adapter = self.adapters.get(task.runtime)
        if adapter is None:
            result = ReconcileResult(
                status=ReconciliationStatus.UNKNOWN,
                provider_active=None,
                detail="runtime is unavailable during reconciliation",
            )
        else:
            try:
                result = await adapter.reconcile_task(task)
            except Exception:
                result = ReconcileResult(
                    status=ReconciliationStatus.UNKNOWN,
                    provider_active=None,
                    detail="runtime reconciliation failed",
                )
        self._try_append_event(
            task_id,
            "runtime.reconcile_finished",
            {
                "runtime": task.runtime,
                "status": result.status.value,
                "provider_active": result.provider_active,
            },
        )
        return result

    async def _reconcile_guard(
        self,
        lease_id: str,
        *,
        prior_bridge_execution_stopped: bool = False,
        diagnostic_restarted: bool = False,
    ) -> ReconcileResult | None:
        """Decide whether one workdir's recovery guard may be cleared.

        ``prior_bridge_execution_stopped`` is the supervisor's containment proof, and only the
        startup scan supplies it. A live submission has no such proof -- nothing has demonstrated
        that any earlier provider tree has stopped -- so its call keeps the conservative default
        and an unknown stays unknown. That asymmetry is the point: the proof closes a crash
        window, it does not relax the rule.
        """
        guard = self.guard_manager.read(lease_id)
        if guard is None:
            return None
        label = describe_lease(lease_id)
        task_id = guard.payload.get("task_id")
        if not isinstance(task_id, str):
            self._observe_metric("observe_recovery", "guard", "failure", "invalid_configuration")
            raise BridgeError(
                "WORKDIR_RECOVERY_REQUIRED",
                f"{label} has invalid recovery state",
            )
        try:
            task = self.store.get_task(task_id)
        except BridgeError as exc:
            self._observe_metric("observe_recovery", "guard", "failure", "invalid_configuration")
            raise BridgeError(
                "WORKDIR_RECOVERY_REQUIRED",
                f"{label} has orphaned recovery state",
            ) from exc
        diagnostic_started = time.perf_counter()
        result = await self._probe_reconciliation(task_id)
        active = effective_provider_active(
            result, prior_bridge_execution_stopped=prior_bridge_execution_stopped
        )
        if diagnostic_restarted:
            self._diagnostic_call(
                "admit_task",
                task.task_id,
                normalize_runtime_family(task.runtime),
                restarted=True,
            )
        diagnostic_ended = time.perf_counter()
        recovery_outcome = "success" if active is False else "unknown"
        recovery_reason = (
            "ok" if active is False else "recovery_guard" if active is True else "stop_unproven"
        )
        self._diagnostic_record(
            task.task_id,
            "agent.recovery",
            diagnostic_started,
            diagnostic_ended,
            outcome=recovery_outcome,
            reason_code=recovery_reason,
        )
        self._try_append_event(
            task_id,
            "task.reconciled",
            {
                "status": result.status.value,
                "provider_active": active,
            },
        )
        if active is False:
            self._observe_metric("observe_recovery", "guard", recovery_outcome, recovery_reason)
            current = self.store.get_task(task_id)
            if TaskStatus(current.status) not in TERMINAL_STATUSES:
                error_code = "AGENT_PROVIDER_INACTIVE"
                self._transition_terminal(
                    current.task_id,
                    TaskStatus.INTERRUPTED,
                    error_code=error_code,
                    error_message="provider is no longer active during recovery",
                )
                self._try_append_event(
                    current.task_id,
                    "task.interrupted",
                    {"error_code": error_code},
                )
            self.guard_manager.remove(lease_id=lease_id, task_id=task.task_id)
            if diagnostic_restarted and TaskStatus(current.status) in TERMINAL_STATUSES:
                self._diagnostic_call(
                    "seal_task",
                    task.task_id,
                    TaskStatus(current.status).value,
                    completed_at=diagnostic_ended,
                )
            return result
        self._observe_metric(
            "observe_recovery",
            "guard",
            recovery_outcome,
            recovery_reason,
        )
        if diagnostic_restarted and TaskStatus(task.status) in TERMINAL_STATUSES:
            self._diagnostic_call(
                "seal_task",
                task.task_id,
                TaskStatus(task.status).value,
                completed_at=diagnostic_ended,
            )
        raise BridgeError(
            "WORKDIR_RECOVERY_REQUIRED",
            f"{label} still has unresolved provider state",
        )

    async def _reconcile_startup(self) -> int:
        reconciled = 0
        handled: set[str] = set()
        for task in self.store.list_nonterminal_tasks():
            handled.add(task.task_id)
            recovery_started = time.perf_counter()
            result = await self._probe_reconciliation(task.task_id)
            recovery_ended = time.perf_counter()
            self._diagnostic_call(
                "admit_task",
                task.task_id,
                normalize_runtime_family(task.runtime),
                restarted=True,
            )
            timed_out = is_expired(task.deadline_at)
            if result.status is ReconciliationStatus.REATTACHED and not timed_out:
                self._diagnostic_record(
                    task.task_id,
                    "agent.recovery",
                    recovery_started,
                    recovery_ended,
                    outcome="success",
                    reason_code="ok",
                )
                self._observe_metric("observe_recovery", "resume", "success", "ok")
                self._try_append_event(
                    task.task_id,
                    "task.reconciled",
                    {"status": result.status.value, "provider_active": True},
                )
                continue

            error_code = "AGENT_TASK_TIMED_OUT" if timed_out else "BRIDGE_RESTARTED"
            error_message = (
                "agent task exceeded its execution deadline during bridge restart"
                if timed_out
                else "bridge restarted while task was active"
            )
            # The adapter's answer alone leaves Qoder's provider state unknown; the supervisor's
            # containment proof is what turns that unknown into "gone". This is the only path that
            # may combine them, and it never overrides an adapter that said the provider is active.
            active = effective_provider_active(
                result, prior_bridge_execution_stopped=self._prior_bridge_execution_stopped
            )
            recovery_outcome = "success" if active is False else "unknown"
            recovery_reason = (
                "ok" if active is False else "recovery_guard" if active is True else "stop_unproven"
            )
            self._diagnostic_record(
                task.task_id,
                "agent.recovery",
                recovery_started,
                recovery_ended,
                outcome=recovery_outcome,
                reason_code=recovery_reason,
            )
            self._transition_terminal(
                task.task_id,
                TaskStatus.INTERRUPTED,
                error_code=error_code,
                error_message=error_message,
            )
            self._observe_metric(
                "observe_recovery",
                "interrupt",
                recovery_outcome,
                recovery_reason,
            )
            self._try_append_event(
                task.task_id,
                "task.reconciled",
                {
                    "status": result.status.value,
                    "provider_active": active,
                    "error_code": error_code,
                },
            )
            if task.profile == AgentProfile.WORKSPACE_WRITE.value and active is False:
                try:
                    self.guard_manager.remove(lease_id=task.lease_id, task_id=task.task_id)
                except BridgeError:
                    pass
            reconciled += 1

        # A guard whose task is already terminal is invisible to the loop above, which only walks
        # non-terminal tasks. That state is reachable: the task transitions to a terminal status
        # before the service's own `finally` unlinks the guard, so a crash in that window leaves a
        # completed task with a guard still standing. The containment proof applies here for exactly
        # the same reason it applies above, and only here.
        for guard in self.guard_manager.list():
            task_id = guard.payload.get("task_id")
            if not isinstance(task_id, str) or task_id in handled:
                continue
            try:
                await self._reconcile_guard(
                    guard.lease_id,
                    prior_bridge_execution_stopped=self._prior_bridge_execution_stopped,
                    diagnostic_restarted=True,
                )
            except BridgeError:
                pass
        return reconciled

    def get_task(self, task_id: str) -> dict[str, Any]:
        if not isinstance(task_id, str) or not task_id:
            raise BridgeError("INVALID_REQUEST", "task_id must be a non-empty string")
        task = self.store.get_task(task_id)
        result = task.to_dict()
        result.pop("native_session_id", None)
        result.pop("native_turn_id", None)
        result.pop("request_fingerprint", None)
        storage = result.pop("result_storage", "inline")
        size_bytes = result.pop("result_size_bytes", None)
        result_sha256 = result.pop("result_sha256", None)
        result["final_response_truncated"] = storage == "spool"
        result["result"] = {
            "storage": storage,
            "size_bytes": size_bytes,
            "sha256": result_sha256,
            "retrievable": storage == "spool",
            "completeness": "none",
            "snapshot_id": None,
        }
        final_id = _final_snapshot_id(task.task_id, size_bytes, result_sha256)
        if task.status == TaskStatus.SUCCEEDED.value and final_id is not None:
            result["result"].update(completeness="complete", snapshot_id=final_id)
        elif task.status != TaskStatus.SUCCEEDED.value:
            checkpoint = self.store.get_result_checkpoint(
                task_id, max_bytes=self.limits.max_spooled_result_bytes
            )
            if checkpoint is not None:
                result["result"] = {
                    "storage": "inline",
                    "size_bytes": checkpoint.size_bytes,
                    "sha256": checkpoint.sha256,
                    "retrievable": True,
                    "completeness": "partial",
                    "snapshot_id": checkpoint.snapshot_id,
                    "checkpoint_seq": checkpoint.checkpoint_seq,
                    "checkpoint_at": checkpoint.checkpoint_at,
                    "checkpoint_truncated": checkpoint.truncated,
                }
        pending_id = result.get("pending_request_id")
        if pending_id:
            pending = self.store.get_request(pending_id).to_dict()
            if pending["kind"] == RequestKind.APPROVAL.value:
                pending["payload"] = strip_unverified_readonly_consent(pending["payload"])
            result["pending_request"] = pending
        return result

    def _current_core_root(self, workdir: str) -> str:
        """A missing/unmeasurable root cannot match any new identity-bound task.

        Historical owner-only tasks retain their original compatibility semantics.
        """
        try:
            return measure_root_identity(self.policies.get(workdir).host_path)
        except BridgeError:
            return "unavailable"

    def require_current_core_task_owner(
        self, task_id: str, *, core_id: str, workdir_alias: str
    ) -> None:
        self.store.require_core_task_owner(
            task_id,
            core_id=core_id,
            workdir_alias=workdir_alias,
            root_digest=self._current_core_root(workdir_alias),
        )

    def list_tasks(
        self,
        *,
        workdir: str,
        core_id: str,
        status: str = "active",
        limit: int = 20,
        cursor: str | None = None,
        policy_revision: str,
        grant_key_id: str = "",
    ) -> dict[str, Any]:
        """List tasks only for an explicitly Agent-enabled signed Core scope."""
        policy = self.policies.get(workdir)
        if policy.mode.value == "disabled" or not policy.runtimes:
            raise BridgeError("CORE_NOT_AUTHORIZED", "Core capability is not authorized")
        page = self.store.list_core_tasks(
            core_id=core_id,
            workdir_alias=workdir,
            status=status,
            limit=limit,
            policy_revision=policy_revision,
            grant_key_id=grant_key_id,
            cursor=cursor,
            root_digest=self._current_core_root(workdir),
        )
        return page

    def diagnostics_snapshot(self) -> dict[str, Any]:
        """Return the process-local diagnostic recorder's bounded public projection."""
        return self.diagnostic_recorder.snapshot()

    def diagnostics_task(self, task_id: str) -> dict[str, Any]:
        """Project one durable task's diagnostics without exposing its stored task record."""
        if not isinstance(task_id, str) or not task_id:
            raise BridgeError("INVALID_REQUEST", "task_id must be a non-empty bounded string")
        try:
            task_id_bytes = len(task_id.encode("utf-8"))
        except UnicodeEncodeError as exc:
            raise BridgeError("INVALID_REQUEST", "task_id must be valid UTF-8") from exc
        if task_id_bytes > 256:
            raise BridgeError("INVALID_REQUEST", "task_id must be a non-empty bounded string")
        try:
            self.store.get_task(task_id)
        except BridgeError as exc:
            if exc.code == "AGENT_TASK_NOT_FOUND":
                return self.diagnostic_recorder.task_projection(task_id, durable_exists=False)
            raise
        return self.diagnostic_recorder.task_projection(task_id, durable_exists=True)

    def read_result(
        self,
        task_id: str,
        *,
        offset_bytes: int = 0,
        max_bytes: int = 65_536,
        snapshot_id: str | None = None,
    ) -> dict[str, object]:
        _require_identifier(task_id, "task_id")
        if snapshot_id is not None:
            _require_identifier(snapshot_id, "snapshot_id")
        task = self.store.get_task(task_id)
        if type(max_bytes) is not int or not 1 <= max_bytes <= self.limits.max_result_chunk_bytes:
            raise BridgeError(
                "INVALID_RESULT_LIMIT",
                f"max_bytes must be between 1 and {self.limits.max_result_chunk_bytes}",
            )
        if task.status != TaskStatus.SUCCEEDED.value:
            checkpoint = self.store.get_result_checkpoint(
                task_id, max_bytes=self.limits.max_spooled_result_bytes
            )
            if checkpoint is not None:
                chunk = checkpoint.read_chunk(
                    offset_bytes=offset_bytes, max_bytes=max_bytes, snapshot_id=snapshot_id
                )
                chunk["correlation_id"] = task.correlation_id
                return chunk
        final_id = (
            _final_snapshot_id(task_id, task.result_size_bytes, task.result_sha256)
            if task.status == TaskStatus.SUCCEEDED.value
            else None
        )
        if snapshot_id is not None and snapshot_id != final_id:
            raise BridgeError("AGENT_RESULT_SNAPSHOT_STALE", "result snapshot changed")
        if task.result_storage != "spool" or final_id is None:
            raise BridgeError(
                "AGENT_RESULT_NOT_RETRIEVABLE",
                "task result is not stored in the result spool",
            )
        if not 0 <= task.result_size_bytes <= self.limits.max_spooled_result_bytes:
            raise BridgeError("AGENT_RESULT_STORAGE_ERROR", "result spool exceeds configured limit")
        chunk = self.result_spool.read_chunk(
            task_id,
            offset_bytes=offset_bytes,
            max_bytes=max_bytes,
            expected_metadata=ResultMetadata(task.result_size_bytes, task.result_sha256),
        )
        chunk.update(
            correlation_id=task.correlation_id,
            snapshot_id=final_id,
            completeness="complete",
        )
        return chunk

    def read_events(
        self, task_id: str, *, after_event_id: int = 0, limit: int = 100
    ) -> dict[str, Any]:
        if (
            not isinstance(after_event_id, int)
            or isinstance(after_event_id, bool)
            or after_event_id < 0
        ):
            raise BridgeError("INVALID_LIMIT", "event cursor must be a non-negative integer")
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1 or limit > 500:
            raise BridgeError("INVALID_LIMIT", "event limit must be between 1 and 500")
        task = self.store.get_task(task_id)
        events = self.store.list_events(task_id, after_event_id=after_event_id, limit=limit)
        next_cursor = events[-1].event_id if events else after_event_id
        return {
            "correlation_id": task.correlation_id,
            "events": [event.to_dict() for event in events],
            "next_after_event_id": next_cursor,
        }

    async def _interrupt_for_interaction_timeout(self, task_id: str, request: Any) -> bool:
        current = self.store.get_task(task_id)
        if (
            TaskStatus(current.status)
            not in (TaskStatus.WAITING_FOR_APPROVAL, TaskStatus.WAITING_FOR_QUESTION)
            or current.pending_request_id != request.request_id
        ):
            return False
        self._transition_terminal(
            task_id,
            TaskStatus.INTERRUPTED,
            error_code="AGENT_INTERACTION_TIMED_OUT",
            error_message="agent interaction exceeded its response deadline",
        )
        self._try_append_event(
            task_id,
            "interaction.expired",
            {"request_id": request.request_id, "kind": request.kind},
        )
        self._try_append_event(
            task_id,
            "task.interrupted",
            {"error_code": "AGENT_INTERACTION_TIMED_OUT"},
        )
        waiter = self._pending_waiters.pop(request.request_id, None)
        if waiter is not None and not waiter.done():
            waiter.set_exception(
                BridgeError(
                    "AGENT_INTERACTION_TIMED_OUT",
                    "agent interaction exceeded its response deadline",
                )
            )
        adapter = self.adapters.get(current.runtime)
        if adapter is not None:
            await self._request_provider_cancel(adapter, task_id)
        background = self._background.get(task_id)
        if background is not None and not background.done():
            background.cancel()
        return True

    async def _expire_request_if_needed(self, task_id: str, request: Any) -> bool:
        if not is_expired(request.expires_at):
            return False
        return await self._interrupt_for_interaction_timeout(task_id, request)

    async def respond_approval(
        self,
        *,
        task_id: str,
        request_id: str,
        decision: str | None = None,
        option_id: str | None = None,
        granted_permission_ids: list[str] | None = None,
        require_current_core_grant: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        _require_identifier(task_id, "task_id")
        _require_identifier(request_id, "request_id")
        if isinstance(decision, str) and decision in TASK_READONLY_DECISIONS:
            # No current native adapter has an accepted confined-read path.
            # A reserved decision must never resolve an ordinary approval or
            # be forwarded as an unbounded provider permission update.
            self.store.get_task(task_id)
            self.store.get_request_for_task(task_id, request_id)
            if option_id is not None or granted_permission_ids is not None:
                raise BridgeError(
                    "INVALID_APPROVAL_DECISION", "read-only consent cannot select provider options"
                )
            if decision == "revoke_task_readonly":
                raise BridgeError("REQUEST_NOT_FOUND", "read-only consent grant is not available")
            raise BridgeError(
                "INVALID_APPROVAL_DECISION", "bounded read-only consent is not offered"
            )
        request = self.store.get_request_for_task(task_id, request_id)
        if request.status != RequestStatus.PENDING.value:
            code = (
                "REQUEST_ALREADY_RESOLVED"
                if request.status == RequestStatus.RESOLVED.value
                else "REQUEST_STALE"
            )
            raise BridgeError(code, "approval request is no longer pending")
        task = self.store.get_task(task_id)
        if task.pending_request_id != request_id:
            raise BridgeError("REQUEST_STALE", "approval request is no longer active")
        if require_current_core_grant is not None:
            require_current_core_grant()
        if await self._expire_request_if_needed(task_id, request):
            raise BridgeError("REQUEST_STALE", "approval request expired")
        if request.kind != RequestKind.APPROVAL.value:
            raise BridgeError("INVALID_APPROVAL_DECISION", "request is not an approval")
        if request.payload.get("scope_status") == "outside_workdir_write_blocked":
            if decision not in {"deny", "cancel_task"} or option_id is not None:
                raise BridgeError(
                    "PERMISSION_OUTSIDE_POLICY",
                    "outside-workdir write cannot be approved remotely",
                )
        if decision is not None and not isinstance(decision, str):
            raise BridgeError("INVALID_APPROVAL_DECISION", "decision must be a string")
        if option_id is not None and not isinstance(option_id, str):
            raise BridgeError("INVALID_APPROVAL_DECISION", "option_id must be a string")

        options = request.payload.get("response_options")
        is_acp_options = isinstance(options, list)
        if is_acp_options:
            if granted_permission_ids is not None:
                raise BridgeError("INVALID_APPROVAL_DECISION", "permission ids are native-only")
            if (option_id is None) == (decision is None):
                raise BridgeError("INVALID_APPROVAL_DECISION", "select exactly one approval option")
            if option_id is not None:
                offered = {item.get("option_id") for item in options if isinstance(item, dict)}
                if option_id not in offered:
                    raise BridgeError(
                        "PERMISSION_OUTSIDE_POLICY", "permission option was not offered"
                    )
                resolution = {"option_id": option_id}
                normalized = None
            else:
                if decision != ApprovalDecision.CANCEL_TASK.value:
                    raise BridgeError("INVALID_APPROVAL_DECISION", "unsupported approval decision")
                resolution = {"decision": ApprovalDecision.CANCEL_TASK.value}
                normalized = ApprovalDecision.CANCEL_TASK
        else:
            if option_id is not None:
                raise BridgeError("INVALID_APPROVAL_DECISION", "option_id is ACP-only")
            if decision is None:
                raise BridgeError("INVALID_APPROVAL_DECISION", "decision is required")
            try:
                normalized = ApprovalDecision(decision)
            except ValueError as exc:
                raise BridgeError(
                    "INVALID_APPROVAL_DECISION", "unsupported approval decision"
                ) from exc

            public_payload = strip_unverified_readonly_consent(request.payload)
            available = set(public_payload.get("available_decisions", []))
            if available and normalized.value not in available:
                raise BridgeError(
                    "INVALID_APPROVAL_DECISION",
                    "approval decision was not offered by the runtime",
                )

        if granted_permission_ids is not None and (
            not isinstance(granted_permission_ids, list)
            or any(not isinstance(item, str) for item in granted_permission_ids)
        ):
            raise BridgeError("INVALID_APPROVAL_DECISION", "granted_permission_ids must be strings")
        granted = list(granted_permission_ids or [])
        requested_ids = {
            item["permission_id"]
            for item in request.payload.get("requested_permissions", [])
            if isinstance(item, dict) and isinstance(item.get("permission_id"), str)
        }
        if any(item not in requested_ids for item in granted):
            raise BridgeError(
                "PERMISSION_OUTSIDE_POLICY",
                "granted permission was not part of the pending request",
            )

        if not is_acp_options:
            resolution = {"decision": normalized.value, "granted_permission_ids": granted}
        self._ensure_interaction_size(resolution)
        if require_current_core_grant is not None:
            require_current_core_grant()
        self.store.resolve_request(request_id, resolution)
        self._close_diagnostic_wait(task_id)
        waiter = self._pending_waiters.pop(request_id, None)
        if waiter is not None and not waiter.done():
            waiter.set_result(resolution)
        event_payload = (
            {"option_id": option_id} if option_id is not None else {"decision": decision}
        )
        self._try_append_event(task_id, "approval.resolved", event_payload)
        if normalized is ApprovalDecision.CANCEL_TASK:
            await self.cancel_task(task_id, require_current_core_grant=require_current_core_grant)
        return {
            "task_id": task_id,
            "request_id": request_id,
            "resolved": True,
            "correlation_id": task.correlation_id,
        }

    async def answer_question(
        self,
        *,
        task_id: str,
        request_id: str,
        answers: list[dict[str, Any]],
        require_current_core_grant: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        _require_identifier(task_id, "task_id")
        _require_identifier(request_id, "request_id")
        request = self.store.get_request_for_task(task_id, request_id)
        if request.status != RequestStatus.PENDING.value:
            code = (
                "REQUEST_ALREADY_RESOLVED"
                if request.status == RequestStatus.RESOLVED.value
                else "REQUEST_STALE"
            )
            raise BridgeError(code, "question request is no longer pending")
        task = self.store.get_task(task_id)
        if task.pending_request_id != request_id:
            raise BridgeError("REQUEST_STALE", "question request is no longer active")
        if require_current_core_grant is not None:
            require_current_core_grant()
        if await self._expire_request_if_needed(task_id, request):
            raise BridgeError("REQUEST_STALE", "question request expired")
        if request.kind != RequestKind.QUESTION.value:
            raise BridgeError("INVALID_QUESTION_ANSWER", "request is not a question")

        if not isinstance(answers, list):
            raise BridgeError("INVALID_QUESTION_ANSWER", "answers must be an array")
        normalized = _validate_answers(request.payload, answers)
        resolution = {"answers": normalized}
        self._ensure_interaction_size(resolution)
        if require_current_core_grant is not None:
            require_current_core_grant()
        self.store.resolve_request(request_id, resolution)
        self._close_diagnostic_wait(task_id)
        waiter = self._pending_waiters.pop(request_id, None)
        if waiter is not None and not waiter.done():
            waiter.set_result(resolution)
        self._try_append_event(task_id, "question.answered", {"question_count": len(normalized)})
        return {
            "task_id": task_id,
            "request_id": request_id,
            "resolved": True,
            "correlation_id": task.correlation_id,
        }

    async def send_message(
        self,
        *,
        task_id: str,
        message: str,
        require_current_core_grant: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        _require_identifier(task_id, "task_id")
        if not isinstance(message, str):
            raise BridgeError("INVALID_REQUEST", "message must be a string")
        if len(message.encode("utf-8")) > self.limits.max_message_bytes:
            raise BridgeError("AGENT_MESSAGE_TOO_LARGE", "agent message exceeds configured limit")
        task = self.store.get_task(task_id)
        if TaskStatus(task.status) in TERMINAL_STATUSES:
            raise BridgeError(
                "AGENT_TASK_TERMINAL",
                "task is terminal; submit a continuation instead",
            )
        if TaskStatus(task.status) is TaskStatus.QUEUED:
            raise BridgeError("AGENT_TASK_NOT_ACTIVE", "task has not started yet")
        adapter = self.adapters.get(task.runtime)
        if adapter is None:
            raise BridgeError("AGENT_RUNTIME_UNAVAILABLE", "runtime is unavailable")
        if require_current_core_grant is None:
            await adapter.send_message(task_id, message)
        else:

            def require_active_grant() -> None:
                require_current_core_grant()
                current = self.store.get_task(task_id)
                if (
                    TaskStatus(current.status) in TERMINAL_STATUSES
                    or TaskStatus(current.status) is TaskStatus.QUEUED
                    or current.runtime != task.runtime
                    or self.adapters.get(current.runtime) is not adapter
                ):
                    raise BridgeError("AGENT_TASK_NOT_ACTIVE", "task is no longer steerable")

            require_active_grant()
            await adapter.send_message_authorized(
                task_id, message, require_current_grant=require_active_grant
            )
        self._try_append_event(
            task_id,
            "user.message",
            {"bytes": len(message.encode("utf-8"))},
        )
        return {
            "task_id": task_id,
            "accepted": True,
            "correlation_id": task.correlation_id,
        }

    async def cancel_task(
        self, task_id: str, *, require_current_core_grant: Callable[[], None] | None = None
    ) -> dict[str, Any]:
        _require_identifier(task_id, "task_id")
        async with self._cancel_lock:
            # A signed request may have waited for another cancellation. Check
            # admission again before returning retained state or committing cancellation.
            if require_current_core_grant is not None:
                require_current_core_grant()
            task = self.store.get_task(task_id)
            status = TaskStatus(task.status)
            if status in TERMINAL_STATUSES:
                self._gc_retained()
                return {
                    "task_id": task_id,
                    "status": task.status,
                    "correlation_id": task.correlation_id,
                }

            first_cancel = task_id not in self._user_cancelled
            self._user_cancelled.add(task_id)
            pending_request_id = task.pending_request_id
            self._transition_terminal(task_id, TaskStatus.CANCELLED)
            self._try_append_event(task_id, "task.cancelled", {})
            if pending_request_id is not None:
                waiter = self._pending_waiters.pop(pending_request_id, None)
                if waiter is not None and not waiter.done():
                    waiter.cancel()

            adapter = self.adapters.get(task.runtime)
            if first_cancel and adapter is not None:
                await self._request_provider_cancel(adapter, task_id)

            background = self._background.get(task_id)
            if background is not None and not background.done():
                background.cancel()
                if status is TaskStatus.QUEUED:
                    self._release_lease(task_id)
            else:
                self._release_lease(task_id)
            self._gc_retained()
            return {
                "task_id": task_id,
                "status": TaskStatus.CANCELLED.value,
                "correlation_id": task.correlation_id,
            }

    async def _run_task(
        self,
        *,
        task_id: str,
        adapter: AgentAdapter,
        cwd: Path,
        prompt: str,
        requested_model: str | None,
        continue_native_session_id: str | None,
        core_execution: CoreExecutionIdentity | None = None,
        owner_policy_revision: str | None = None,
        core_resume: TaskRecord | None = None,
    ) -> None:
        task = self.store.get_task(task_id)
        provider_task: asyncio.Task[Any] | None = None
        clear_guard = True
        try:
            run_started = time.perf_counter()
            self.store.transition_task(task_id, TaskStatus.STARTING)
            self._append_event(task_id, "task.started", {"runtime": task.runtime})

            self.store.transition_task(task_id, TaskStatus.RUNNING)
            queue_started = self._diagnostic_queued_at.pop(task_id, None)
            if queue_started is not None:
                self._diagnostic_record(task_id, "agent.queue_wait", queue_started, run_started)

            def verify_execution_context(observed: str | None) -> None:
                if owner_policy_revision is None:
                    raise BridgeError("CORE_NOT_AUTHORIZED", "Core capability is not authorized")
                measured = self._measure_core_execution(
                    runtime=task.runtime,
                    workdir=task.workdir_alias,
                    profile=task.profile,
                    path=task.relative_cwd,
                    adapter=adapter,
                    expected_cwd=cwd,
                    policy_revision=owner_policy_revision,
                    digest=observed,
                )
                if measured != core_execution:
                    raise BridgeError("CORE_NOT_AUTHORIZED", "Core execution identity changed")

            async def reobserve_execution() -> None:
                observed = await self._observe_provider_context(
                    adapter, cwd=cwd, required=core_execution is not None
                )
                verify_execution_context(observed)

            context = TaskContext(
                core_binding_key=self.store.provider_binding_key()
                if core_execution is not None
                else None,
                verify_core_context=verify_execution_context
                if core_execution is not None
                else None,
                task_id=task_id,
                workdir=task.workdir_alias,
                workdir_root=self.policies.get(task.workdir_alias).host_path,
                cwd=cwd,
                profile=task.profile,
                prompt=prompt,
                requested_model=requested_model,
                continue_native_session_id=continue_native_session_id,
                emit_event=lambda event_type, payload: self._emit_event(
                    task_id, event_type, payload
                ),
                request_approval=lambda payload: self._wait_for_request(
                    task_id,
                    kind=RequestKind.APPROVAL,
                    payload=payload,
                    waiting_status=TaskStatus.WAITING_FOR_APPROVAL,
                    task_prompt=prompt,
                ),
                ask_question=lambda payload: self._wait_for_request(
                    task_id,
                    kind=RequestKind.QUESTION,
                    payload=payload,
                    waiting_status=TaskStatus.WAITING_FOR_QUESTION,
                ),
                abandon_interaction=lambda: self._abandon_interaction(task_id),
                publish_checkpoint=lambda text: self._publish_checkpoint(task_id, text),
                record_native_ids=lambda session_id, turn_id: self._record_native_ids(
                    task_id,
                    session_id,
                    turn_id,
                ),
            )

            async def dispatch_provider() -> Any:
                if owner_policy_revision is not None:
                    await reobserve_execution()
                if core_resume is not None:
                    proven = await self._verify_core_continuation(adapter, core_resume, cwd=cwd)
                    if proven is not True:
                        raise BridgeError(
                            "AGENT_SESSION_NOT_RESUMABLE", "native session stop is unproven"
                        )
                    await reobserve_execution()
                if continue_native_session_id is None:
                    return await adapter.run_task(context)
                return await adapter.continue_task(context)

            run = dispatch_provider()
            clear_guard = False
            provider_task = asyncio.create_task(
                run,
                name=f"serverfs-provider-{task_id}",
            )
            execution_boundary = time.perf_counter()
            self._diagnostic_record(
                task_id,
                "agent.runtime_start",
                run_started,
                execution_boundary,
                outcome="started",
                runtime_family=normalize_runtime_family(task.runtime),
            )
            self._diagnostic_execution_started[task_id] = execution_boundary
            remaining = seconds_until(task.deadline_at) if task.deadline_at else 0.0
            if remaining <= 0:
                done: set[asyncio.Task[Any]] = set()
            else:
                done, _ = await asyncio.wait({provider_task}, timeout=remaining)
            if not done:
                await self._request_provider_cancel(adapter, task_id)
                provider_task.cancel()
                await asyncio.gather(provider_task, return_exceptions=True)
                raise TimeoutError
            result = provider_task.result()
            provider_completed_at = time.perf_counter()
            execution_started = self._diagnostic_execution_started.pop(task_id, None)
            if execution_started is not None:
                self._diagnostic_record(
                    task_id, "agent.execution", execution_started, provider_completed_at
                )
            finalization_started = provider_completed_at
            clear_guard = True
            await self._record_native_ids(
                task_id,
                result.native_session_id,
                result.native_turn_id,
            )
            if not isinstance(result.final_response, str):
                raise BridgeError(
                    "AGENT_PROVIDER_ERROR", "agent runtime returned an invalid result"
                )
            if task_id in self._user_cancelled:
                current = self.store.get_task(task_id)
                if TaskStatus(current.status) not in TERMINAL_STATUSES:
                    self._diagnostic_record(
                        task_id, "agent.finalization", finalization_started, time.perf_counter()
                    )
                    self._transition_terminal(task_id, TaskStatus.CANCELLED)
                    self._try_append_event(task_id, "task.cancelled", {})
            elif self._closed:
                self._transition_terminal(
                    task_id,
                    TaskStatus.INTERRUPTED,
                    error_code="BRIDGE_SHUTDOWN",
                    error_message="bridge stopped while task was active",
                )
                self._try_append_event(
                    task_id, "task.interrupted", {"error_code": "BRIDGE_SHUTDOWN"}
                )
            else:
                final_response = self._redact_text(task.workdir_alias, result.final_response)
                encoded = final_response.encode("utf-8")
                if len(encoded) > self.limits.max_spooled_result_bytes:
                    raise BridgeError(
                        "AGENT_RESULT_TOO_LARGE",
                        "final agent response exceeds configured spool limit",
                    )
                digest = hashlib.sha256(encoded).hexdigest()
                if len(encoded) <= self.limits.max_final_response_bytes:
                    self._diagnostic_record(
                        task_id, "agent.finalization", finalization_started, time.perf_counter()
                    )
                    self._transition_terminal(
                        task_id,
                        TaskStatus.SUCCEEDED,
                        final_response=final_response,
                        result_storage="inline",
                        result_size_bytes=len(encoded),
                        result_sha256=digest,
                    )
                    self._try_append_event(
                        task_id,
                        "task.completed",
                        {"result_storage": "inline", "result_size_bytes": len(encoded)},
                    )
                else:
                    metadata = self.result_spool.write(task_id, final_response)
                    preview = utf8_prefix(final_response, self.limits.result_preview_bytes)
                    self._diagnostic_record(
                        task_id, "agent.finalization", finalization_started, time.perf_counter()
                    )
                    self._transition_terminal(
                        task_id,
                        TaskStatus.SUCCEEDED,
                        final_response=preview,
                        result_storage="spool",
                        result_size_bytes=metadata.size_bytes,
                        result_sha256=metadata.sha256,
                    )
                    self._try_append_event(
                        task_id,
                        "task.result_spooled",
                        {
                            "size_bytes": metadata.size_bytes,
                            "sha256": metadata.sha256,
                        },
                    )
                    self._try_append_event(
                        task_id,
                        "task.completed",
                        {
                            "result_storage": "spool",
                            "result_size_bytes": metadata.size_bytes,
                        },
                    )
        except TimeoutError:
            current = self.store.get_task(task_id)
            if TaskStatus(current.status) not in TERMINAL_STATUSES:
                self.store.stale_task_request(task_id)
                self._transition_terminal(
                    task_id,
                    TaskStatus.INTERRUPTED,
                    error_code="AGENT_TASK_TIMED_OUT",
                    error_message="agent task exceeded its execution deadline",
                )
                self._try_append_event(
                    task_id,
                    "task.interrupted",
                    {"error_code": "AGENT_TASK_TIMED_OUT"},
                )
        except asyncio.CancelledError:
            if provider_task is not None:
                if not provider_task.done():
                    await self._request_provider_cancel(adapter, task_id)
                    provider_task.cancel()
                # Always consume the provider Task result. It may already have
                # completed with an exception before this parent was cancelled.
                await asyncio.gather(provider_task, return_exceptions=True)
            # An adapter coroutine being done is not proof that an out-of-process
            # provider turn has stopped. Keep clear_guard false here and let the
            # provider-aware reconciliation in finally decide whether the
            # persistent recovery guard may be removed.
            current = self.store.get_task(task_id)
            if TaskStatus(current.status) not in TERMINAL_STATUSES:
                if task_id in self._user_cancelled:
                    self._transition_terminal(task_id, TaskStatus.CANCELLED)
                    self._try_append_event(task_id, "task.cancelled", {})
                else:
                    self._transition_terminal(
                        task_id,
                        TaskStatus.INTERRUPTED,
                        error_code="BRIDGE_SHUTDOWN",
                        error_message="bridge stopped while task was active",
                    )
                    self._try_append_event(
                        task_id,
                        "task.interrupted",
                        {"error_code": "BRIDGE_SHUTDOWN"},
                    )
        except BridgeError as exc:
            current = self.store.get_task(task_id)
            if TaskStatus(current.status) in (
                TaskStatus.WAITING_FOR_APPROVAL,
                TaskStatus.WAITING_FOR_QUESTION,
            ):
                self._transition_terminal(
                    task_id,
                    TaskStatus.INTERRUPTED,
                    error_code=exc.code,
                    error_message=self._redact_text(task.workdir_alias, exc.message),
                )
                self._try_append_event(task_id, "task.interrupted", {"error_code": exc.code})
            elif TaskStatus(current.status) not in TERMINAL_STATUSES:
                self._transition_terminal(
                    task_id,
                    TaskStatus.FAILED,
                    error_code=exc.code,
                    error_message=self._redact_text(task.workdir_alias, exc.message),
                )
                self._try_append_event(task_id, "task.failed", {"error_code": exc.code})
        except Exception:
            current = self.store.get_task(task_id)
            if TaskStatus(current.status) in (
                TaskStatus.WAITING_FOR_APPROVAL,
                TaskStatus.WAITING_FOR_QUESTION,
            ):
                self._transition_terminal(
                    task_id,
                    TaskStatus.INTERRUPTED,
                    error_code="AGENT_PROVIDER_ERROR",
                    error_message="agent runtime failed while waiting for input",
                )
                self._try_append_event(
                    task_id, "task.interrupted", {"error_code": "AGENT_PROVIDER_ERROR"}
                )
            elif TaskStatus(current.status) not in TERMINAL_STATUSES:
                self._transition_terminal(
                    task_id,
                    TaskStatus.FAILED,
                    error_code="AGENT_PROVIDER_ERROR",
                    error_message="agent runtime failed",
                )
                self._try_append_event(
                    task_id, "task.failed", {"error_code": "AGENT_PROVIDER_ERROR"}
                )
        finally:
            self._diagnostic_execution_started.pop(task_id, None)
            self._diagnostic_wait_started.pop(task_id, None)
            self._user_cancelled.discard(task_id)
            self._approval_advice_cache.pop(task_id, None)
            if not clear_guard and task.profile == AgentProfile.WORKSPACE_WRITE.value:
                try:
                    reconciliation = await self._probe_reconciliation(task_id)
                except Exception:
                    reconciliation = None
                if reconciliation is not None and reconciliation.provider_active is False:
                    clear_guard = True
                if reconciliation is None or reconciliation.detail in {
                    "runtime is unavailable during reconciliation",
                    "runtime reconciliation failed",
                }:
                    self._observe_metric("observe_recovery", "guard", "failure", "probe_failed")
                elif reconciliation.provider_active is False:
                    self._observe_metric("observe_recovery", "guard", "success", "ok")
                else:
                    reason = (
                        "recovery_guard"
                        if reconciliation.provider_active is True
                        else "stop_unproven"
                    )
                    self._observe_metric("observe_recovery", "guard", "unknown", reason)
            if core_execution is not None and owner_policy_revision is not None:
                try:
                    current = self.store.get_task(task_id)
                    if (
                        current.native_session_id
                        and TaskStatus(current.status) in TERMINAL_STATUSES
                        and await self._verify_core_quiescence(adapter, current, context)
                    ):
                        await reobserve_execution()
                        self.store.mark_core_session_quiescent(current)
                except Exception:
                    # Proof failure retains the durable head. Never infer stop
                    # from completion, cancellation, or loss of the connection.
                    pass
            self._release_lease(task_id, clear_guard=clear_guard)
            self._gc_retained()
            for request_id, waiter in list(self._pending_waiters.items()):
                if not waiter.done():
                    try:
                        req = self.store.get_request(request_id)
                    except BridgeError:
                        continue
                    if req.task_id == task_id:
                        waiter.cancel()
                        self._pending_waiters.pop(request_id, None)

    async def _publish_checkpoint(self, task_id: str, text: str) -> None:
        """Accept a complete adapter-classified text snapshot, never stream fragments."""
        if not isinstance(text, str) or not text:
            return
        task = self.store.get_task(task_id)
        redacted = self._redact_text(task.workdir_alias, text)
        # Whole-message result redaction handles the configured root. Conservatively
        # withhold checkpoint candidates containing obvious credential material,
        # other absolute path tokens, or known opaque provider IDs. This is not a
        # general-purpose secret scanner or a substitute for provider confinement.
        if _CHECKPOINT_PRIVATE_RE.search(redacted):
            return
        without_root = redacted.replace("<workdir>/", "").replace("<workdir>\\", "")
        if _CHECKPOINT_PATH_RE.search(without_root):
            return
        if any(
            value and value in redacted for value in (task.native_session_id, task.native_turn_id)
        ):
            return
        try:
            previous = self.store.get_result_checkpoint(
                task_id, max_bytes=self.limits.max_spooled_result_bytes
            )
            checkpoint = self.store.save_result_checkpoint(
                task_id, redacted, max_bytes=self.limits.max_spooled_result_bytes
            )
        except (BridgeError, OSError, sqlite3.Error):
            # Do not destroy the last committed checkpoint or leak storage errors
            # into the provider turn. Normal finalization remains independent.
            try:
                self._try_append_event(
                    task_id,
                    "task.result_checkpoint_failed",
                    {"error_code": "AGENT_RESULT_STORAGE_ERROR"},
                )
            except (OSError, sqlite3.Error):
                pass
            return
        if checkpoint is not None and (
            previous is None or checkpoint.snapshot_id != previous.snapshot_id
        ):
            try:
                self._try_append_event(
                    task_id,
                    "task.result_checkpoint",
                    {
                        "snapshot_id": checkpoint.snapshot_id,
                        "checkpoint_seq": checkpoint.checkpoint_seq,
                        "checkpoint_at": checkpoint.checkpoint_at,
                        "size_bytes": checkpoint.size_bytes,
                        "sha256": checkpoint.sha256,
                        "checkpoint_truncated": checkpoint.truncated,
                    },
                )
            except (OSError, sqlite3.Error):
                pass

    async def _emit_event(self, task_id: str, event_type: str, payload: dict[str, Any]) -> None:
        self._append_event(task_id, event_type, payload)

    def _try_append_event(self, task_id: str, event_type: str, payload: dict[str, Any]) -> None:
        try:
            self._append_event(task_id, event_type, payload)
        except BridgeError:
            pass

    def _append_event(self, task_id: str, event_type: str, payload: dict[str, Any]) -> None:
        redacted_payload = self._redact_value(task_id, payload)
        encoded = json.dumps(redacted_payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
        if len(encoded) > self.limits.max_event_bytes and event_type == "agent.message":
            redacted_payload, encoded = self._bounded_agent_message_event(redacted_payload)
        if len(encoded) > self.limits.max_event_bytes:
            raise BridgeError("AGENT_EVENT_TOO_LARGE", "agent event exceeds configured limit")
        self.store.append_event(
            task_id,
            event_type,
            redacted_payload,
            max_events_per_task=self.limits.max_events_per_task,
        )

    def _bounded_agent_message_event(self, payload: dict[str, Any]) -> tuple[dict[str, Any], bytes]:
        """Bound only large agent prose events; never alter the provider's final result.

        Approval/question/tool payloads keep their hard size validation. Agent prose is evidence,
        not the result transport, so a provider TextBlock larger than the event limit is represented
        by a UTF-8-safe preview plus exact metadata instead of failing an otherwise valid task.
        """
        text = payload.get("text")
        if not isinstance(text, str):
            encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
            return payload, encoded
        text_bytes = text.encode("utf-8")
        metadata = dict(payload)
        metadata.update(
            {
                "truncated": True,
                "size_bytes": len(text_bytes),
                "sha256": hashlib.sha256(text_bytes).hexdigest(),
            }
        )
        preview_limit = min(len(text_bytes), max(1, self.limits.max_event_bytes // 2))
        while True:
            metadata["text"] = utf8_prefix(text, preview_limit)
            encoded = json.dumps(metadata, ensure_ascii=False, allow_nan=False).encode("utf-8")
            if len(encoded) <= self.limits.max_event_bytes:
                return metadata, encoded
            if preview_limit <= 1:
                raise BridgeError("AGENT_EVENT_TOO_LARGE", "agent event exceeds configured limit")
            preview_limit = max(1, preview_limit // 2)

    def _ensure_interaction_size(self, payload: dict[str, Any]) -> None:
        try:
            encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise BridgeError(
                "AGENT_PROVIDER_ERROR", "approval or question payload is not JSON"
            ) from exc
        if len(encoded) > self.limits.max_interaction_bytes:
            raise BridgeError(
                "AGENT_INTERACTION_TOO_LARGE",
                "approval or question payload exceeds configured limit",
            )

    def _redact_text(self, workdir_alias: str, value: str) -> str:
        root = self.policies.get(workdir_alias).host_path
        if Path(value).is_absolute():
            relative = redact_host_path(root, value)
            # A bare workdir-relative path reads as an unrelated token in agent
            # prose, so this channel keeps the `<workdir>/...` display form that
            # _redact_embedded_workdir also produces.
            if relative == "<outside-workdir>" or relative == ".":
                return relative
            return f"<workdir>/{relative}"
        return _redact_embedded_workdir(root, value)

    def _redact_value(self, task_id: str, value: Any) -> Any:
        task = self.store.get_task(task_id)
        root = self.policies.get(task.workdir_alias).host_path
        return self._redact_value_for_root(root, value)

    def _redact_value_for_root(self, root: Path, value: Any) -> Any:
        private_keys = {"native_session_id", "native_turn_id", "thread_id", "turn_id"}
        if isinstance(value, str):
            if Path(value).is_absolute():
                return redact_host_path(root, value)
            return _redact_embedded_workdir(root, value)
        if isinstance(value, Path):
            return redact_host_path(root, value)
        if isinstance(value, dict):
            path_keys = {
                "path",
                "cwd",
                "relative_cwd",
                "host_path",
                "file_path",
                "grantRoot",
            }
            path_list_keys = {"read", "write", "readableRoots", "writableRoots"}
            redacted: dict[str, Any] = {}
            for key, item in value.items():
                if key in private_keys:
                    continue
                if key in path_keys and isinstance(item, (str, Path)):
                    redacted[key] = redact_host_path(root, item)
                    continue
                if key in path_list_keys and isinstance(item, list):
                    redacted[key] = [
                        redact_host_path(root, child)
                        if isinstance(child, (str, Path))
                        else self._redact_value_for_root(root, child)
                        for child in item
                    ]
                    continue
                redacted[key] = self._redact_value_for_root(root, item)
            return redacted
        if isinstance(value, list):
            return [self._redact_value_for_root(root, item) for item in value]
        if isinstance(value, tuple):
            return [self._redact_value_for_root(root, item) for item in value]
        return value

    async def _abandon_interaction(self, task_id: str) -> None:
        request_id = self.store.abandon_pending_request(task_id)
        if request_id is None:
            return
        waiter = self._pending_waiters.pop(request_id, None)
        if waiter is not None and not waiter.done():
            waiter.cancel()
        self._try_append_event(
            task_id,
            "interaction.stale",
            {"request_id": request_id},
        )

    async def _wait_for_request(
        self,
        task_id: str,
        *,
        kind: RequestKind,
        payload: dict[str, Any],
        waiting_status: TaskStatus,
        task_prompt: str | None = None,
    ) -> dict[str, Any]:
        request_id = new_id("req")
        normalized_payload = self._redact_value(task_id, payload)
        if not isinstance(normalized_payload, dict):
            raise BridgeError("AGENT_PROVIDER_ERROR", "provider request payload is invalid")
        if kind is RequestKind.APPROVAL:
            normalized_payload = strip_unverified_readonly_consent(normalized_payload)
            task = self.store.get_task(task_id)
            if outside_workdir_write(
                payload,
                self.policies.get(task.workdir_alias).host_path,
                task.relative_cwd,
            ):
                # Preserve the user-visible denial path, but never offer an
                # authorization that the redacted public view cannot identify.
                normalized_payload["scope_status"] = "outside_workdir_write_blocked"
                offered = normalized_payload.get("available_decisions")
                if isinstance(offered, list):
                    normalized_payload["available_decisions"] = [
                        item for item in offered if item in ("deny", "cancel_task")
                    ]
        self._ensure_interaction_size(normalized_payload)
        if kind is RequestKind.APPROVAL and self.preflight is not None:
            # Key advisory cache by the original provider request, not its public
            # redacted projection: distinct outside-root targets may look identical.
            # This key is task-local/in-memory; the public payload stays redacted.
            cache_key = _approval_advice_fingerprint(payload)
            task_cache = self._approval_advice_cache.setdefault(task_id, {})
            cached_advice = task_cache.get(cache_key)
            if cached_advice is not None:
                approval_advice = dict(cached_advice)
                approval_advice["cached"] = True
            else:
                task = self.store.get_task(task_id)
                try:
                    approval_advice = await self.preflight.advise_approval(
                        runtime=task.runtime,
                        workdir=task.workdir_alias,
                        path=task.relative_cwd,
                        profile=task.profile,
                        prompt=task_prompt or "",
                        approval=dict(normalized_payload),
                    )
                except Exception:
                    approval_advice = {"status": "unavailable", "automatic": False}
                approval_advice["cached"] = False
                if approval_advice.get("status") == "completed":
                    task_cache[cache_key] = dict(approval_advice)
            normalized_payload["approval_advice"] = approval_advice
            self._try_append_event(task_id, "approval.advice", approval_advice)

        self._ensure_interaction_size(normalized_payload)
        task = self.store.get_task(task_id)
        interaction_deadline = utc_after(self.limits.interaction_timeout_seconds)
        interaction_deadline_is_authoritative = task.deadline_at is None or seconds_until(
            interaction_deadline
        ) < seconds_until(task.deadline_at)
        expires_at = (
            interaction_deadline if interaction_deadline_is_authoritative else task.deadline_at
        )
        # Retain original resource identity only as a private keyed digest.
        # Public pending requests and task events remain redacted.
        audit_fingerprint = (
            self.store.private_approval_fingerprint(task_id, payload)
            if kind is RequestKind.APPROVAL
            else None
        )
        self.store.create_pending_request(
            task_id=task_id,
            request_id=request_id,
            kind=kind.value,
            payload=normalized_payload,
            waiting_status=waiting_status,
            expires_at=expires_at,
            private_fingerprint=audit_fingerprint,
        )
        execution_started = self._diagnostic_execution_started.pop(task_id, None)
        boundary = time.perf_counter()
        if execution_started is not None:
            self._diagnostic_record(task_id, "agent.execution", execution_started, boundary)
        self._diagnostic_wait_started[task_id] = (
            boundary,
            "approval" if kind is RequestKind.APPROVAL else "question",
        )
        self._append_event(
            task_id,
            f"{kind.value}.requested",
            {"request_id": request_id, "expires_at": expires_at},
        )
        loop = asyncio.get_running_loop()
        waiter: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending_waiters[request_id] = waiter
        request = self.store.get_request(request_id)
        if request.status == "resolved":
            waiter.set_result(request.resolution or {})
        elif request.status == "stale":
            if is_expired(request.expires_at):
                waiter.set_exception(
                    BridgeError(
                        "AGENT_INTERACTION_EXPIRED",
                        "approval or question expired at the task deadline",
                    )
                )
            else:
                waiter.cancel()
        try:
            if not interaction_deadline_is_authoritative:
                answer = await waiter
                self._start_diagnostic_execution(task_id)
                return answer
            timeout_seconds = max(0.0, seconds_until(expires_at))
            try:
                async with asyncio.timeout(timeout_seconds):
                    answer = await waiter
                    self._start_diagnostic_execution(task_id)
                    return answer
            except TimeoutError as exc:
                await self._interrupt_for_interaction_timeout(
                    task_id,
                    self.store.get_request(request_id),
                )
                raise BridgeError(
                    "AGENT_INTERACTION_TIMED_OUT",
                    "agent interaction exceeded its response deadline",
                ) from exc
        finally:
            self._pending_waiters.pop(request_id, None)

    def _start_diagnostic_execution(self, task_id: str) -> None:
        try:
            current = self.store.get_task(task_id)
        except BridgeError:
            return
        if TaskStatus(current.status) is TaskStatus.RUNNING:
            self._diagnostic_execution_started[task_id] = time.perf_counter()


def _normalize_submission_path(path: str) -> str:
    if "\x00" in path:
        raise BridgeError("INVALID_WORKDIR_PATH", "relative cwd contains NUL")
    pure = PurePosixPath(path or ".")
    if pure.is_absolute():
        raise BridgeError("INVALID_WORKDIR_PATH", "relative cwd must not be absolute")
    if any(part == ".." for part in pure.parts):
        raise BridgeError("INVALID_WORKDIR_PATH", "relative cwd must not contain '..'")
    parts = [part for part in pure.parts if part not in ("", ".")]
    return PurePosixPath(*parts).as_posix() if parts else ""


def _submission_fingerprint(
    *,
    runtime: str,
    workdir: str,
    path: str,
    profile: str,
    prompt: str,
    requested_model: str | None,
    continue_from_task_id: str | None,
    correlation_id: str | None,
) -> str:
    payload = {
        "runtime": runtime,
        "workdir": workdir,
        "path": path,
        "profile": profile,
        "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
        "requested_model": requested_model,
        "continue_from_task_id": continue_from_task_id,
        "correlation_id": correlation_id,
    }
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _validate_requested_model(value: str | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise BridgeError("INVALID_REQUEST", "model must be a non-empty string")
    if value != value.strip():
        raise BridgeError("INVALID_REQUEST", "model must not contain surrounding whitespace")
    if len(value.encode("utf-8")) > _MAX_MODEL_ID_BYTES:
        raise BridgeError("INVALID_REQUEST", "model exceeds configured identifier limit")
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise BridgeError("INVALID_REQUEST", "model contains control characters")
    return value


def _idempotent_submission_result(task: Any, request_fingerprint: str) -> dict[str, Any]:
    if task.request_fingerprint != request_fingerprint:
        raise BridgeError(
            "AGENT_IDEMPOTENCY_CONFLICT",
            "idempotency key was already used for a different submission",
        )
    return {
        "task_id": task.task_id,
        "status": task.status,
        "correlation_id": task.correlation_id,
        "idempotency_key": task.idempotency_key,
    }


def _approval_advice_fingerprint(payload: dict[str, Any]) -> str:
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _routing_advice_from_preflight(
    preflight: dict[str, Any],
    *,
    requested_runtime: str,
) -> dict[str, Any]:
    status = preflight.get("status")
    if status != "completed":
        return {"status": status or "unavailable"}

    answers = preflight.get("answers")
    if not isinstance(answers, dict):
        return {"status": "unavailable"}
    recommendation = answers.get("route_recommendation")
    if not isinstance(recommendation, dict):
        return {"status": "unavailable"}

    choice = recommendation.get("choice")
    if not isinstance(choice, str):
        return {"status": "unavailable"}

    return {
        "status": "completed",
        "model": preflight.get("model"),
        "requested_runtime": requested_runtime,
        "recommendation": recommendation,
        "matches_requested_runtime": choice == requested_runtime,
        "automatic": False,
    }


def _final_snapshot_id(task_id: str, size: int | None, digest: str | None) -> str | None:
    """Stable opaque identity for retained final results, including existing rows."""
    if type(size) is not int or size < 0 or not isinstance(digest, str):
        return None
    if re.fullmatch(r"[0-9a-f]{64}", digest) is None:
        return None
    identity = hashlib.sha256(f"final:{task_id}:{size}:{digest}".encode()).hexdigest()
    return "res_final_" + identity


def _redact_embedded_workdir(root: Path, value: str) -> str:
    root_text = str(root)
    start = 0
    chunks: list[str] = []
    while True:
        index = value.find(root_text, start)
        if index < 0:
            chunks.append(value[start:])
            return "".join(chunks)

        before = value[index - 1] if index > 0 else ""
        end = index + len(root_text)
        after = value[end] if end < len(value) else ""
        before_ok = not before or before.isspace() or before in "'\"([{<,:="
        after_ok = not after or after == "/" or after.isspace() or after in "'\")]}>,:;"

        if before_ok and after_ok:
            chunks.append(value[start:index])
            chunks.append("<workdir>")
            start = end
            continue

        if before_ok and after and not after.isspace():
            # The token starts like the configured workdir but isn't that
            # directory or one of its descendants (for example repo2 next to
            # repo). Treat the whole absolute path token as outside rather
            # than leaking the host root prefix in free text.
            token_end = _embedded_path_token_end(value, end)
            chunks.append(value[start:index])
            chunks.append("<outside-workdir>")
            start = token_end
            continue

        chunks.append(value[start:end])
        start = end


def _embedded_path_token_end(value: str, start: int) -> int:
    terminators = set(" \t\r\n'\"()[]{}<>,;")
    end = start
    while end < len(value) and value[end] not in terminators:
        end += 1
    # Sentence punctuation abutting a path is ordinary prose, not part of the
    # token, so keep it outside the redaction marker.
    while end > start and value[end - 1] in ".!?:":
        end -= 1
    return end


def _validate_answers(
    payload: dict[str, Any], answers: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    questions = payload.get("questions")
    if not isinstance(questions, list):
        raise BridgeError("INVALID_QUESTION_ANSWER", "pending question payload is invalid")

    by_id: dict[str, dict[str, Any]] = {}
    for question in questions:
        if isinstance(question, dict) and isinstance(question.get("question_id"), str):
            by_id[question["question_id"]] = question

    seen: set[str] = set()
    normalized: list[dict[str, Any]] = []
    for answer in answers:
        if not isinstance(answer, dict):
            raise BridgeError("INVALID_QUESTION_ANSWER", "answers must be objects")
        if set(answer) - {"question_id", "selected_option_ids", "text"}:
            raise BridgeError("INVALID_QUESTION_ANSWER", "answer fields are not supported")
        question_id = answer.get("question_id")
        if not isinstance(question_id, str) or question_id not in by_id or question_id in seen:
            raise BridgeError("INVALID_QUESTION_ANSWER", "unknown or duplicate question_id")
        seen.add(question_id)
        question = by_id[question_id]

        selected = answer.get("selected_option_ids", [])
        text = answer.get("text")
        if not isinstance(selected, list) or any(not isinstance(item, str) for item in selected):
            raise BridgeError("INVALID_QUESTION_ANSWER", "selected_option_ids must be strings")
        if len(selected) != len(set(selected)):
            raise BridgeError("INVALID_QUESTION_ANSWER", "answer selected a duplicate option")
        option_ids = {
            option["option_id"]
            for option in question.get("options", [])
            if isinstance(option, dict) and isinstance(option.get("option_id"), str)
        }
        if any(item not in option_ids for item in selected):
            raise BridgeError("INVALID_QUESTION_ANSWER", "answer selected an unknown option")
        if not question.get("multi_select", False) and len(selected) > 1:
            raise BridgeError("INVALID_QUESTION_ANSWER", "question allows only one option")
        if text is not None and not isinstance(text, str):
            raise BridgeError("INVALID_QUESTION_ANSWER", "free-text answer must be a string")
        if text is not None and not question.get("allow_free_text", False):
            raise BridgeError("INVALID_QUESTION_ANSWER", "question does not allow free text")
        if not selected and not text:
            raise BridgeError(
                "INVALID_QUESTION_ANSWER", "answer must select an option or provide text"
            )
        normalized.append(
            {
                "question_id": question_id,
                "selected_option_ids": selected,
                **({"text": text} if text is not None else {}),
            }
        )

    if set(by_id) != seen:
        raise BridgeError("INVALID_QUESTION_ANSWER", "every question requires an answer")
    return normalized


def _validate_idempotency_key(value: str | None) -> None:
    if value is None:
        return
    if not isinstance(value, str) or not value:
        raise BridgeError("INVALID_REQUEST", "idempotency_key must be a non-empty string")
    if len(value.encode("utf-8")) > 256:
        raise BridgeError("INVALID_REQUEST", "idempotency_key exceeds 256 UTF-8 bytes")
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise BridgeError(
            "INVALID_REQUEST",
            "idempotency_key contains an ASCII control character",
        )


def _validate_correlation_id(value: str | None) -> None:
    if value is None:
        return
    if not isinstance(value, str):
        raise BridgeError("INVALID_REQUEST", "correlation_id must be a string")
    if len(value.encode("utf-8")) > 256:
        raise BridgeError("INVALID_REQUEST", "correlation_id exceeds 256 UTF-8 bytes")
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise BridgeError("INVALID_REQUEST", "correlation_id contains an ASCII control character")


def _require_identifier(value: Any, name: str) -> None:
    if not isinstance(value, str) or not value:
        raise BridgeError("INVALID_REQUEST", f"{name} must be a non-empty string")
