"""Read-only proof of an existing Windows managed Owned attachment."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import sys
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, field
from pathlib import Path

from .config import BridgeConfig
from .core_grants_private import _parse_grants
from .errors import ManagedTaskStateBlocked
from .managed_owner_gate import _directory, generation_revision, owner_admission
from .managed_owner_gate import _read as _read_gate
from .managed_owner_state import (
    OwnerState,
    _read,
    prepare_owner_state,
    publish_prepared_ledger,
    read_owner_state,
    require_blocked_owner,
    verify_prepared_grants,
)
from .managed_reconciliation import ReconciliationPlan, ScopeEntry, plan_transition
from .store import TaskStore


def policy_matches(document: dict, request: dict) -> bool:
    """Compare the exact Windows private provisioner's TOML-owned projection."""
    if not isinstance(request, dict) or not set(request) <= {
        "workdirs",
        "runtimes",
        "limits",
        "acp_profiles",
    }:
        return False
    runtimes = request.get("runtimes", {})
    if not isinstance(runtimes, dict) or not set(runtimes) <= {"codex", "claude", "qoder"}:
        return False
    try:
        actual = sorted(document["workdirs"], key=lambda item: item["alias"])
        expected = sorted(request["workdirs"], key=lambda item: item["alias"])
        return (
            bool(actual)
            and actual == expected
            and document.get("lease_key") == "alias"
            and document.get("enable_fake_runtime") is False
            and all(
                document.get(name) == runtimes.get(name)
                for name in (
                    "codex",
                    "claude",
                    "qoder",
                )
            )
            and document.get("limits", {}) == request.get("limits", {})
            and document.get("acp_profiles", []) == request.get("acp_profiles", [])
        )
    except (KeyError, TypeError):
        return False


def inspect_attachment(
    root: Path,
    instance: str,
    request: dict,
    *,
    staged=False,
    stopped=False,
    nonexecuting=False,
    _blocked_update: tuple[str, str] | None = None,
) -> str:
    if sum((staged, stopped, _blocked_update is not None)) > 1:
        raise ValueError("invalid attachment phase")
    document = _read(root, "bridge.json")
    config = BridgeConfig.from_document(document)
    if (
        config.bridge_id != instance
        or not config.core_grants_enabled
        or config.state_dir != root / "state"
        or config.lock_dir != root / "locks"
        or not policy_matches(document, request)
    ):
        raise ValueError("owner policy differs")
    state = read_owner_state(root, bridge_id=instance, core_id=instance)
    generation = state.prepared_generation
    if config.managed_generation != generation:
        raise ValueError("owner generation differs")
    raw = _read(config.state_dir, "core-grants.json")
    if raw.get("schema_version") != 3 or raw.get("generation") != generation:
        raise ValueError("owner grants differ")
    grants = _parse_grants(raw, instance, config.policies)
    verify_prepared_grants(state, generation=generation, grants=grants)
    binding = _read(root.parent / "core", "bridge-binding.json")
    if (
        set(binding)
        != {
            "schema_version",
            "instance_id",
            "bridge_mode",
            "bridge_id",
            "key_id",
            "secret_hex",
            "workdirs",
            "generation",
        }
        or binding["schema_version"] != 2
        or binding["instance_id"] != instance
        or binding["bridge_id"] != instance
        or binding["bridge_mode"] != "owned"
        or binding["generation"] != generation
        or binding["key_id"] != state.credential.key_id
        or binding["secret_hex"] != state.credential.secret.hex()
        or sorted(binding["workdirs"], key=lambda item: item["alias"])
        != [
            {"alias": entry.alias, "policy_sha256": entry.policy_revision}
            for entry in state.prepared_scope
        ]
        or not grants
    ):
        raise ValueError("owner binding differs")
    if nonexecuting or stopped or _blocked_update is not None:
        # Native Codex, Claude and Qoder run within the existing Windows
        # owner Job. The manager authenticates and drains that exact Job.
        # Arbitrary ACP commands may delegate outside the local process tree.
        if config.acp_profiles and any(
            method.startswith(("task.", "runtime.")) for method in state.credential.methods
        ):
            raise ValueError("custom ACP execution quiescence requires separate proof")

    def require_idle():
        if nonexecuting or stopped or _blocked_update is not None:
            blockers = TaskStore.inspect_managed_transition_blockers(
                config.state_dir, core_id=instance, rebound_aliases=()
            )
            if blockers:
                raise ManagedTaskStateBlocked(blockers, "owner durable task state is unsafe")

    require_idle()
    if _blocked_update is not None:
        next_generation, transaction = _blocked_update

        def active():
            require_blocked_owner(
                config.state_dir, generation=next_generation, transaction=transaction
            )
            return True
    elif stopped:
        with _directory(config.state_dir) as (native, _):
            expected = _read_gate(native, config.state_dir)
        if expected[:2] != ("stopped", generation_revision(generation)):
            raise ValueError("owner verified stop record differs")

        def active():
            with _directory(config.state_dir) as (native, _):
                return _read_gate(native, config.state_dir) == expected
    elif staged:
        # Only the original, never-activated installation is a staging
        # candidate. A failed or interrupted later transition is not adoption.
        expected = ("blocked", generation_revision(generation), generation)

        def active():
            with _directory(config.state_dir) as (native, _):
                return _read_gate(native, config.state_dir) == expected

        initial = {(a, d) for a, d in state.credential.workdirs}
        if (
            initial != {(e.alias, e.policy_revision) for e in state.prepared_scope}
            or state.prepared_scope != state.retained_scope
            or state.prepared_methods != state.credential.methods
        ):
            raise ValueError("owner is not an initial staged installation")
    else:
        active = owner_admission(config.state_dir, generation)
    if (
        active is None
        or not active()
        or _read(root, "bridge.json") != document
        or _read(config.state_dir, "core-grants.json") != raw
        or _read(root.parent / "core", "bridge-binding.json") != binding
        or read_owner_state(root, bridge_id=instance, core_id=instance) != state
        or not active()
    ):
        raise ValueError("owner attachment changed")
    require_idle()
    if not active():
        raise ValueError("owner attachment changed")
    return generation


@dataclass(frozen=True)
class OwnerUpdateCandidate:
    """Private capture; configuration and signing material must never be logged."""

    previous: OwnerState = field(repr=False)
    old_config: dict = field(repr=False)
    old_grants: dict = field(repr=False)
    old_binding: dict = field(repr=False)
    candidate_config: dict = field(repr=False)
    plan: ReconciliationPlan = field(repr=False)
    prepared: OwnerState = field(repr=False)


def _capture_owner_update(
    root: Path,
    instance: str,
    old_request: dict,
    candidate_request: dict,
    *,
    generation: str,
    stopped: bool = False,
    blocked_transaction: str | None = None,
) -> OwnerUpdateCandidate:
    """Prepare a narrowing-only owner update without changing disk or services.

    The controller still needs exact native Job drain, manager locks,
    isolation and lease/guard proofs before publishing. No new writer
    or provider execution capability may be introduced by this slice.
    """
    blocked = (generation, blocked_transaction) if blocked_transaction is not None else None
    old_generation = inspect_attachment(
        root,
        instance,
        old_request,
        stopped=stopped,
        nonexecuting=True,
        _blocked_update=blocked,
    )
    old = _read(root, "bridge.json")
    config = BridgeConfig.from_document(old)
    state = read_owner_state(root, bridge_id=instance, core_id=instance)
    if (
        config.managed_generation != old_generation
        or state.prepared_generation != old_generation
        or not policy_matches(old, old_request)
    ):
        raise ValueError("owner generation or policy differs")
    grants = _read(config.state_dir, "core-grants.json")
    if grants.get("schema_version") != 3 or grants.get("generation") != old_generation:
        raise ValueError("owner grants generation differs")
    parsed = _parse_grants(grants, instance, config.policies)
    verify_prepared_grants(state, generation=old_generation, grants=parsed)
    old_binding = _read(root.parent / "core", "bridge-binding.json")
    # Use the same TOML projection as the native installer; keep the
    # installation identity, IPC paths and owner-private material intact.
    derived_keys = {"workdirs", "codex", "claude", "qoder", "limits", "acp_profiles"}
    candidate = {
        **{key: value for key, value in old.items() if key not in derived_keys},
        "workdirs": candidate_request["workdirs"],
        **{
            name: candidate_request["runtimes"][name]
            for name in ("codex", "claude", "qoder")
            if name in candidate_request.get("runtimes", {})
        },
        **{
            key: candidate_request[key]
            for key in ("limits", "acp_profiles")
            if key in candidate_request
        },
        "managed_generation": generation,
    }
    if not policy_matches(candidate, candidate_request):
        raise ValueError("owner policy differs")
    if candidate.get("acp_profiles", []) != old.get("acp_profiles", []):
        raise ValueError("custom ACP changes require separate verification")
    next_config = BridgeConfig.from_document(candidate)
    # The local manager checks candidate roots against installed peers.
    # Retained root pins and the installation's method ceiling remain
    # authoritative; ordinary changes do not mint new method authority.
    for alias, policy in next_config.policies._by_alias.items():
        prior = config.policies._by_alias.get(alias)
        if prior is not None and prior.host_path != policy.host_path:
            raise ValueError("owner scope expansion requires separate root verification")
        if policy.runtimes and not (prior and prior.runtimes):
            if "task.submit" not in state.credential.methods:
                raise ValueError("owner scope expansion exceeds installed task authority")
        if policy.repo_ops_enabled and not (prior and prior.repo_ops_enabled):
            if "repo.inspect" not in state.credential.methods:
                raise ValueError("owner scope expansion exceeds installed repository authority")
        if policy.repo_ops_enabled and policy.repo_actions != (prior.repo_actions if prior else ()):
            raise ValueError("owner repository action changes require separate verification")
    plan = plan_transition(
        mode="owned",
        installed_credential=state.credential,
        applied_scope=state.prepared_scope,
        applied_grants=parsed,
        retained_scope=state.retained_scope,
        candidate_policies=tuple(next_config.policies._by_alias.values()),
    )
    prepared = prepare_owner_state(state, plan=plan, generation=generation)
    blockers = TaskStore.inspect_managed_transition_blockers(
        config.state_dir, core_id=instance, rebound_aliases=plan.rebound_aliases
    )
    if blockers:
        raise ManagedTaskStateBlocked(blockers, "owner durable task state is unsafe")
    if (
        inspect_attachment(
            root,
            instance,
            old_request,
            stopped=stopped,
            nonexecuting=True,
            _blocked_update=blocked,
        )
        != old_generation
        or _read(root.parent / "core", "bridge-binding.json") != old_binding
        or _read(root, "bridge.json") != old
        or _read(config.state_dir, "core-grants.json") != grants
        or read_owner_state(root, bridge_id=instance, core_id=instance) != state
    ):
        raise ValueError("owner attachment changed")
    return OwnerUpdateCandidate(state, old, grants, old_binding, candidate, plan, prepared)


def preflight_owner_update(
    root: Path,
    instance: str,
    old_request: dict,
    candidate_request: dict,
    *,
    generation: str,
    stopped: bool = False,
) -> OwnerState:
    """Read-only preparation; no native stop or activation authority."""

    def capture():
        return _capture_owner_update(
            root, instance, old_request, candidate_request, generation=generation, stopped=stopped
        )

    expected = capture()
    with _hold_existing_leases(root, expected.previous.prepared_scope):
        if capture() != expected:
            raise ValueError("owner update preflight changed")
    return expected.prepared


@contextmanager
def _hold_existing_leases(root: Path, scope: tuple[ScopeEntry, ...]):
    """Lock the existing inventory; never create, repair or clear recovery state."""
    from .lease_identity import alias_lease_id, lock_artifact_name
    from .windows_lease import acquire_exclusive

    lock_dir = root / "locks"
    with _directory(lock_dir) as (native, _), ExitStack() as stack:
        names = {p.name for p in lock_dir.iterdir()}
        required = {lock_artifact_name(alias_lease_id(entry.alias)) for entry in scope}
        if not required <= names or "active" not in names:
            raise ValueError("owner lease inventory unavailable")
        active = lock_dir / "active"
        stack.enter_context(_directory(active))
        if any(active.iterdir()):
            raise ValueError("owner recovery guard is unresolved")
        for name in sorted(names - {"active"}):
            if not re.fullmatch(r"(?:0[1-9]|1[0-6]|[0-9a-f]{40})\.lock", name):
                raise ValueError("unsafe owner lease inventory")
            path = lock_dir / name
            # Retain a no-delete handle so the existing file cannot be
            # substituted between security verification and LockFileEx.
            native.acquire(stack, path, attributes=True)
            native.private(path, protected=False)
            stack.enter_context(acquire_exclusive(path, "alias:managed-owner"))
        yield
        if {p.name for p in lock_dir.iterdir()} != names or any(active.iterdir()):
            raise ValueError("owner lease or recovery inventory changed")


def publish_blocked_owner_update(
    root: Path,
    instance: str,
    old_request: dict,
    candidate_request: dict,
    *,
    generation: str,
    transaction: str,
    expected: OwnerUpdateCandidate,
    require_stopped,
) -> OwnerState:
    """Internal publication under the exact manager fence and stopped proof.

    The trusted native manager supplies a repeated stop/isolation check;
    this primitive is not exposed as an independent command. Every
    intermediate state stays blocked, including on partial write failure.
    """
    from .managed_owner_state import replace_private_record

    def capture():
        return _capture_owner_update(
            root,
            instance,
            old_request,
            candidate_request,
            generation=generation,
            blocked_transaction=transaction,
        )

    require_blocked_owner(root / "state", generation=generation, transaction=transaction)
    require_stopped()
    captured = capture()
    if captured != expected:
        raise ValueError("owner update preflight changed")
    with _hold_existing_leases(root, captured.previous.prepared_scope):
        require_stopped()
        if capture() != captured:
            raise ValueError("owner update preflight changed")
        prepared = captured.prepared
        grants = {
            "schema_version": 3,
            "bridge_id": instance,
            "generation": generation,
            "grants": [
                {
                    "core_id": grant.core_id,
                    "key_id": grant.key_id,
                    "secret_hex": grant.secret.hex(),
                    "methods": sorted(grant.methods),
                    "workdirs": [
                        {
                            "alias": alias,
                            "policy_sha256": digest,
                            "root_sha256": dict(grant.root_pins)[alias],
                        }
                        for alias, digest in grant.workdirs
                    ],
                }
                for grant in captured.plan.grants
            ],
        }
        config = BridgeConfig.from_document(captured.candidate_config)
        verify_prepared_grants(
            prepared,
            generation=generation,
            grants=_parse_grants(grants, instance, config.policies),
        )
        binding = {
            **captured.old_binding,
            "generation": generation,
            "workdirs": [
                {"alias": entry.alias, "policy_sha256": entry.policy_revision}
                for entry in prepared.prepared_scope
            ],
        }
        observed = publish_prepared_ledger(
            root,
            previous=captured.previous,
            plan=captured.plan,
            generation=generation,
            transaction=transaction,
        )
        for directory, name, old, new in (
            (root, "bridge.json", captured.old_config, captured.candidate_config),
            (root / "state", "core-grants.json", captured.old_grants, grants),
            (root.parent / "core", "bridge-binding.json", captured.old_binding, binding),
        ):
            require_stopped()
            require_blocked_owner(root / "state", generation=generation, transaction=transaction)
            replace_private_record(directory, name, previous=old, document=new)
        if (
            observed != prepared
            or read_owner_state(root, bridge_id=instance, core_id=instance) != prepared
            or _read(root, "bridge.json") != captured.candidate_config
            or _read(root / "state", "core-grants.json") != grants
            or _read(root.parent / "core", "bridge-binding.json") != binding
        ):
            raise ValueError("owner publication is unverified")
        require_blocked_owner(root / "state", generation=generation, transaction=transaction)
        require_stopped()
    return prepared


def _capture_installed_owner_update(
    root: Path,
    instance: str,
    request: dict,
    *,
    stopped: bool = False,
    blocked_transaction: str | None = None,
    observation_only: bool = False,
):
    """Capture the same installed policy in preflight and blocked publication."""
    if observation_only and blocked_transaction is not None:
        raise ValueError("preview cannot authorize owner publication")
    document = _read(root, "bridge.json")
    old_generation = document.get("managed_generation")
    generation_revision(old_generation)
    old_request = {
        "workdirs": document["workdirs"],
        "runtimes": {
            name: document[name] for name in ("codex", "claude", "qoder") if name in document
        },
        "limits": document.get("limits", {}),
        "acp_profiles": document.get("acp_profiles", []),
    }

    def encode(value):
        return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()

    generation = hashlib.sha256(
        b"serverfs-windows-owner-generation-v1\0" + bytes.fromhex(old_generation) + encode(request)
    ).hexdigest()[:32]

    def capture():
        result = _capture_owner_update(
            root,
            instance,
            old_request,
            request,
            generation=generation,
            stopped=stopped,
            blocked_transaction=blocked_transaction,
        )
        if result.old_config != document:
            raise ValueError("installed owner policy changed")
        return result

    expected = capture()
    with (
        nullcontext()
        if observation_only
        else _hold_existing_leases(root, expected.previous.prepared_scope)
    ):
        if capture() != expected:
            raise ValueError("owner update preflight changed")
        revision = hmac.new(
            expected.previous.credential.secret,
            b"serverfs-windows-owner-update-v1\0"
            + encode(
                {
                    "configuration": expected.old_config,
                    "grants": expected.old_grants,
                    "binding": expected.old_binding,
                    "candidate": expected.candidate_config,
                    "retained": [
                        [entry.alias, entry.policy_revision, entry.root_digest]
                        for entry in expected.previous.retained_scope
                    ],
                    "ceiling": sorted(expected.previous.credential.methods),
                    "initial_scope": expected.previous.credential.workdirs,
                    "initial_roots": expected.previous.credential.root_pins,
                }
            ),
            hashlib.sha256,
        ).hexdigest()
    receipt = {
        "previous_generation": old_generation,
        "generation": generation,
        "revision": revision,
        "binding_revision": hmac.new(
            expected.previous.credential.secret,
            b"serverfs-windows-owner-binding-v1\0" + encode(expected.old_binding),
            hashlib.sha256,
        ).hexdigest(),
        "aliases": [entry.alias for entry in expected.prepared.prepared_scope],
    }
    return old_request, expected, receipt


def prepare_installed_owner_update(
    root: Path,
    instance: str,
    request: dict,
    *,
    stopped: bool = False,
    observation_only: bool = False,
) -> dict:
    """Return only a keyed receipt of verified installed policy and binding."""
    return _capture_installed_owner_update(
        root, instance, request, stopped=stopped, observation_only=observation_only
    )[2]


def publish_installed_owner_update(
    root: Path,
    instance: str,
    request: dict,
    *,
    transaction: str,
    expected_receipt: dict,
    require_stopped,
) -> OwnerState:
    """Local manager-only bridge from the redacted receipt to publication.

    Never reconstruct the old policy from edited administrator input. The
    trusted manager still provides the repeated independent native stop proof.
    No subprocess CLI grants publication authority.
    """
    require_stopped()
    old_request, captured, receipt = _capture_installed_owner_update(
        root, instance, request, blocked_transaction=transaction
    )
    if receipt != expected_receipt:
        raise ValueError("installed owner preflight receipt changed")
    return publish_blocked_owner_update(
        root,
        instance,
        old_request,
        request,
        generation=receipt["generation"],
        transaction=transaction,
        expected=captured,
        require_stopped=require_stopped,
    )


def _require_native_job_absent(instance: str, document: dict) -> None:
    """Read-only kernel check; access denial is not evidence of absence."""
    import ctypes
    from ctypes import wintypes

    from .local_ipc import PIPE_NAMESPACE
    from .windows_security import current_user_sid

    sid = current_user_sid()
    digest = hashlib.sha256(
        b"serverfs-windows-v25-bridge\0"
        + sid.upper().encode("ascii")
        + b"\0"
        + instance.encode("ascii")
    ).hexdigest()
    if (
        instance == "default"
        or document.get("allowed_peer_sid") != sid
        or document.get("socket_path")
        != PIPE_NAMESPACE + "serverfs-agent-bridge-v25-" + digest[:16]
    ):
        raise ValueError("native owner endpoint identity differs")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenJobObjectW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    kernel.OpenJobObjectW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    handle = kernel.OpenJobObjectW(
        0x0004, False, "Global\\serverfs-agent-bridge-job-v25-" + digest[:32]
    )
    if handle:
        kernel.CloseHandle(handle)
        raise ValueError("previous owner Job remains present")
    if ctypes.get_last_error() != 2:
        raise ValueError("native owner Job absence is unverified")


def publish_manager_update(root: Path, instance: str, envelope: dict) -> dict:
    """Local worker boundary: manager has drained the authenticated old Job.

    Both blocked journals and native lock ownership are independently checked.
    The manager still owns Scheduler stop proof and the original held Job;
    absence alone is not a historical exit proof. No authorization is issued.
    """
    from .managed_owner_state import require_blocked_record

    if not isinstance(envelope, dict) or set(envelope) != {
        "request",
        "receipt",
        "transaction",
        "core_revision",
    }:
        raise ValueError("invalid owner publication request")
    receipt = envelope["receipt"]
    if (
        not isinstance(receipt, dict)
        or set(receipt)
        != {"previous_generation", "generation", "revision", "binding_revision", "aliases"}
        or not receipt["aliases"]
    ):
        raise ValueError("nonempty managed owner scope required")
    transaction = envelope["transaction"]
    generation = receipt["generation"]

    def require_stopped():
        require_blocked_record(
            root.parent / "core", revision=envelope["core_revision"], transaction=transaction
        )
        require_blocked_owner(root / "state", generation=generation, transaction=transaction)
        _require_native_job_absent(instance, _read(root, "bridge.json"))

    prepared = publish_installed_owner_update(
        root,
        instance,
        envelope["request"],
        transaction=transaction,
        expected_receipt=receipt,
        require_stopped=require_stopped,
    )
    return {
        "generation": prepared.prepared_generation,
        "aliases": [entry.alias for entry in prepared.prepared_scope],
    }


def main() -> int:
    try:
        from .core_grants import _id

        flags = sys.argv[3:]
        if (
            len(sys.argv) < 3
            or len(set(flags)) != len(flags)
            or not set(flags)
            <= {
                "--staged",
                "--stopped",
                "--nonexecuting",
                "--prepare-update",
                "--preview-update",
                "--publish-update",
            }
        ):
            raise ValueError
        root = Path(sys.argv[1])
        instance = _id(sys.argv[2])
        if not root.is_absolute() or root.name != "bridge" or root.parent.parent.name != instance:
            raise ValueError
        raw = sys.stdin.buffer.read(256 * 1024 + 1)
        if not 0 < len(raw) <= 256 * 1024:
            raise ValueError
        request = json.loads(raw)
        if "--publish-update" in flags:
            if flags != ["--publish-update"]:
                raise ValueError
            result = publish_manager_update(root, instance, request)
        elif "--prepare-update" in flags or "--preview-update" in flags:
            if (
                "--staged" in flags
                or "--nonexecuting" in flags
                or {"--prepare-update", "--preview-update"} <= set(flags)
            ):
                raise ValueError
            result = prepare_installed_owner_update(
                root,
                instance,
                request,
                stopped="--stopped" in flags,
                observation_only="--preview-update" in flags,
            )
        else:
            generation = inspect_attachment(
                root,
                instance,
                request,
                staged="--staged" in flags,
                stopped="--stopped" in flags,
                nonexecuting="--nonexecuting" in flags,
            )
            result = {"generation": generation}
    except ManagedTaskStateBlocked as exc:
        if "--preview-update" in flags:
            return exc.preview_exit_code
        print("managed owner attachment refused", file=sys.stderr)
        return 2
    except Exception:  # noqa: BLE001 - no private policy diagnostics
        print("managed owner attachment refused", file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
