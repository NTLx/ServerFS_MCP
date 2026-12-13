"""Provider-neutral adapter contract."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..errors import BridgeError
from ..models import ReconciliationStatus, RuntimeInfo, TaskRecord

EmitEvent = Callable[[str, dict[str, Any]], Awaitable[None]]
RequestApproval = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]
AskQuestion = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]
AbandonInteraction = Callable[[], Awaitable[None]]
RecordNativeIds = Callable[[str | None, str | None], Awaitable[None]]


@dataclass(frozen=True)
class TaskContext:
    task_id: str
    workdir: str
    workdir_root: Path
    cwd: Path
    profile: str
    prompt: str
    requested_model: str | None
    continue_native_session_id: str | None
    emit_event: EmitEvent
    request_approval: RequestApproval
    ask_question: AskQuestion
    abandon_interaction: AbandonInteraction
    record_native_ids: RecordNativeIds
    # Optional for legacy/test adapters; only complete user-visible prose, never raw deltas.
    publish_checkpoint: Callable[[str], Awaitable[None]] | None = None
    # Private signed-v2 evidence only; never included in events or task output.
    core_binding_key: bytes | None = field(default=None, repr=False)
    verify_core_context: Callable[[str | None], None] | None = field(default=None, repr=False)


@dataclass(frozen=True)
class AdapterResult:
    final_response: str
    native_session_id: str | None = None
    native_turn_id: str | None = None


@dataclass(frozen=True)
class ReconcileResult:
    status: ReconciliationStatus
    provider_active: bool | None
    detail: str


class AgentAdapter(ABC):
    @property
    @abstractmethod
    def name(self) -> str:
        raise NotImplementedError

    @abstractmethod
    async def probe(self) -> RuntimeInfo:
        raise NotImplementedError

    def verified_submission_context_digest(self) -> str | None:
        """Return a verified current provider configuration/account identity.

        Default is unsupported. A name, model catalog or native session ID
        alone must never be treated as verified execution provenance.
        """
        return None

    @property
    def signed_v2_retry_supported(self) -> bool:
        """This adapter/topology has an accepted keyed execution path."""
        return False

    async def observe_submission_context(
        self, *, cwd: Path, binding_key: bytes, required: bool
    ) -> str | None:
        """Bounded admission-time observation; unsupported adapters return None."""
        return self.verified_submission_context_digest()

    async def verify_native_continuation(self, task: TaskRecord, *, cwd: Path) -> bool:
        """Prove exact session compatibility and quiescence, without resuming it.

        Only explicit provider evidence is sufficient. Generic reconciliation,
        successful task completion, or a native session ID is not proof.
        The caller must separately enforce durable session-head ownership.
        """
        return False

    async def verify_native_quiescence(self, task: TaskRecord, context: TaskContext) -> bool:
        """Prove a terminal head is safe to collect, not necessarily to resume."""
        return await self.verify_native_continuation(task, cwd=context.cwd)

    async def list_models(self) -> dict[str, Any]:
        """Return a normalized model catalog without starting inference."""
        return {
            "runtime": self.name,
            "status": "unsupported",
            "scope": "none",
            "source": self.name,
            "models": [],
        }

    @abstractmethod
    async def run_task(self, context: TaskContext) -> AdapterResult:
        raise NotImplementedError

    async def continue_task(self, context: TaskContext) -> AdapterResult:
        """Run a new turn against the native session in the task context."""
        return await self.run_task(context)

    async def get_state(self, task_id: str) -> str | None:
        raise NotImplementedError

    async def respond_approval(
        self, task_id: str, request_id: str, resolution: dict[str, Any]
    ) -> None:
        raise NotImplementedError

    async def answer_question(
        self, task_id: str, request_id: str, resolution: dict[str, Any]
    ) -> None:
        raise NotImplementedError

    async def reconcile(self) -> None:
        return None

    async def reconcile_task(self, task: TaskRecord) -> ReconcileResult:
        return ReconcileResult(
            status=ReconciliationStatus.UNKNOWN,
            provider_active=None,
            detail="runtime does not expose task reconciliation",
        )

    async def send_message(self, task_id: str, message: str) -> None:
        raise NotImplementedError

    async def send_message_authorized(
        self, task_id: str, message: str, *, require_current_grant: Callable[[], None]
    ) -> None:
        """A signed steer must revalidate at the adapter's actual send boundary."""
        raise BridgeError("AGENT_PROVIDER_ERROR", "runtime does not support authorized live steer")

    async def cancel(self, task_id: str) -> None:
        raise NotImplementedError

    async def close(self) -> None:
        return None
