"""Host-local managed Core operator for Windows."""

from __future__ import annotations

from pathlib import Path

from .managed_operator import (
    OperatorRefusal,
    _error,
    capability_diff_result,
    preview_result,
    run_operator,
)
from .managed_policy_input import file_core_revision, owned_core_revision
from .windows_v25 import storage
from .windows_v25.cli import _assert_instance_isolation
from .windows_v25.managed_lifecycle import activate_managed_core
from .windows_v25.managed_status import configuration_status
from .windows_v25.runtime import (
    RuntimeErrorV25,
    _core_configuration,
    _managed_core_candidate,
    capture_managed_owned,
    capture_managed_owned_update,
    capture_managed_shared,
)
from .windows_v25.tasks import Scheduler


class NativeOperator:
    def __init__(self, target: str):
        try:
            self.manifest = storage.load("core", target)
        except (OSError, ValueError, storage.StorageError):
            raise OperatorRefusal("COMPONENT_NOT_INSTALLED") from None
        if self.manifest.settings.get("policy_mode") not in {
            "managed-file-only",
            "managed-owned",
            "managed-shared",
        }:
            raise OperatorRefusal("OWNER_AUTH_REQUIRED")
        self.directory = storage.home("core", target)
        if Path(str(self.manifest.settings["config"])) != self.directory / "serverfs.toml":
            raise OperatorRefusal("PRIVATE_INPUT_UNSAFE")
        self.scheduler = Scheduler()

    def config_path(self):
        return self.directory / "serverfs.toml"

    def status(self, *, observation_only=False):
        service = self.scheduler.status(self.manifest)
        observed = configuration_status(self.manifest, service, observation_only=observation_only)
        observed["component_state"] = (
            "ready"
            if observed.get("effective_revision") is not None
            else "stopped"
            if service.get("registered") is True and service.get("running") is False
            else "unknown"
        )
        return observed

    def validate(self, *, observation_only=False):
        if storage.load("core", self.manifest.instance_id) != self.manifest:
            raise OperatorRefusal("CONFIG_CHANGED", 5)
        try:
            if self.manifest.settings.get("policy_mode") == "managed-owned":
                try:
                    candidate, auth, binding, bridge, _ = capture_managed_owned(self.manifest)
                    generation = binding.managed_generation
                except RuntimeErrorV25:
                    candidate, auth, receipt, bridge, _ = capture_managed_owned_update(
                        self.manifest, observation_only=observation_only
                    )
                    generation = receipt["generation"]
                owner_status = self.scheduler.status(bridge)
                if (
                    owner_status.get("running") is not True
                    or owner_status.get("readiness") != "owner_alive"
                ):
                    raise OperatorRefusal("NOT_VERIFIED")
                revision = owned_core_revision(candidate, generation)
            elif self.manifest.settings.get("policy_mode") == "managed-shared":
                candidate, auth, binding, bridge, _ = capture_managed_shared(self.manifest)
                owner_status = self.scheduler.status(bridge)
                if (
                    owner_status.get("running") is not True
                    or owner_status.get("readiness") != "owner_alive"
                ):
                    raise OperatorRefusal("NOT_VERIFIED")
                revision = owned_core_revision(candidate, binding.managed_generation)
            else:
                candidate = _managed_core_candidate(self.manifest)
                _, auth = _core_configuration(self.manifest, candidate=candidate)
                revision = file_core_revision(candidate)
        except RuntimeErrorV25 as exc:
            if str(exc) == "managed Core policy is invalid":
                raise OperatorRefusal("INVALID_CONFIG", 2) from None
            raise OperatorRefusal("OWNER_AUTH_REQUIRED") from None
        if not auth.get("SERVERFS_HTTP_API_KEY"):
            raise OperatorRefusal("NOT_VERIFIED")
        _assert_instance_isolation(self.manifest)
        if self.scheduler.status(self.manifest).get("registered") is not True:
            raise OperatorRefusal("COMPONENT_NOT_INSTALLED")
        observed = self.status(observation_only=observation_only)
        if observed.get("configured_revision") != revision:
            raise OperatorRefusal("CONFIG_CHANGED", 5)
        return observed

    def _capability_diff(self, observed):
        revision = observed.get("effective_revision")
        if observed.get("component_state") != "ready" or not revision:
            return None
        try:
            from .managed_http_probe import read_effective_capabilities
            from .windows_v25 import readiness

            owned = self.manifest.settings.get("policy_mode") in {
                "managed-owned",
                "managed-shared",
            }

            def capture():
                if storage.load("core", self.manifest.instance_id) != self.manifest:
                    raise ValueError("managed Core manifest changed")
                candidate = _managed_core_candidate(self.manifest, owned_binding=owned)
                _, auth = _core_configuration(self.manifest, candidate=candidate)
                return candidate, auth

            def identity():
                service = self.scheduler.status(self.manifest)
                record = readiness._current_record(self.manifest)
                if (
                    service.get("readiness") != "verified"
                    or record is None
                    or record[1]["policy_revision"] != revision
                    or not readiness.core_ready(self.manifest)
                ):
                    return None
                return record

            candidate, auth = capture()
            before = identity()
            if before is None:
                return None
            effective = read_effective_capabilities(
                self.manifest.settings["port"], auth.get("SERVERFS_HTTP_API_KEY")
            )
            if effective is None or identity() != before or capture() != (candidate, auth):
                return None
            return capability_diff_result(candidate, effective)
        except Exception:  # noqa: BLE001 - unavailable evidence remains unknown
            return None

    def support_observations(self):
        from .agent_leases import observe_bound_guard_inventory, observe_bound_guard_presence
        from .managed_operator import (
            observe_active_tasks,
            observe_runtime_readiness,
            observe_task_diagnostics,
        )

        mode = self.manifest.settings["policy_mode"]
        result = {
            "source": "windows_task_scheduler",
            "bridge_process": "disabled" if mode == "managed-file-only" else "not_verified",
            "bridge_admission": "not_checked",
            "bridge_rpc": "not_applicable" if mode == "managed-file-only" else "not_verified",
            "connector_inventory": "not_verified",
            "connectors": [],
            "agent_tasks": {
                "availability": "not_applicable" if mode == "managed-file-only" else "not_verified"
            },
            "agent_diagnostics": {
                "availability": "not_applicable" if mode == "managed-file-only" else "not_verified"
            },
            "runtime_readiness": {
                "availability": "not_applicable" if mode == "managed-file-only" else "not_verified",
                "runtimes": [],
            },
            "guard_presence": {
                "availability": "not_applicable" if mode == "managed-file-only" else "not_verified"
            },
            "owner_guard_inventory": {
                "availability": "not_applicable" if mode == "managed-file-only" else "not_verified"
            },
        }

        def process_state(manifest):
            try:
                status = self.scheduler.status(manifest)
                if status.get("registered") is False:
                    return "not_registered"
                if status.get("running") is False:
                    return "offline"
                if status.get("readiness") == "owner_alive":
                    return "owner_alive"
                return "not_verified"
            except Exception:  # noqa: BLE001 - native details remain private
                return "not_verified"

        if mode != "managed-file-only":
            try:
                owner = (
                    self.manifest.settings["bridge_id"]
                    if mode == "managed-shared"
                    else self.manifest.instance_id
                )
                result["bridge_process"] = process_state(storage.load("bridge", owner))
            except (OSError, ValueError):
                pass
            try:
                if mode == "managed-owned":
                    captured = capture_managed_owned(self.manifest)
                elif mode == "managed-shared":
                    captured = capture_managed_shared(self.manifest)
                else:
                    raise ValueError("unknown managed mode")
                candidate, auth, binding, owner_manifest, gate = captured
                if binding.managed_generation is None or gate.phase != "applied":
                    raise ValueError("signed Bridge generation is unavailable")
                wiring = binding.build_wiring(log_level=candidate.settings.log_level)
                if mode == "managed-owned":
                    from .windows_v25.runtime import _require_managed_core_peer_ready

                    _require_managed_core_peer_ready(self.manifest, binding, wiring)
                from .managed_activation import read_record

                directory = storage.home("bridge", binding.bridge_id) / "state"
                if read_record(directory, sid=self.manifest.sid) != gate:
                    raise ValueError("Owner activation changed")
                aliases = [
                    workdir.alias
                    for workdir in candidate.workdirs
                    if workdir.agent_mode != "disabled"
                ]
                client = wiring[1]
                result["agent_tasks"] = observe_active_tasks(
                    {alias: client for alias in aliases}, aliases
                )
                result["agent_diagnostics"] = observe_task_diagnostics(
                    {alias: client for alias in aliases}, aliases
                )
                result["runtime_readiness"] = observe_runtime_readiness(
                    {alias: client for alias in aliases}, aliases, explicit_workdir=True
                )
                result["guard_presence"] = observe_bound_guard_presence(
                    binding, sid=self.manifest.sid
                )
                result["owner_guard_inventory"] = observe_bound_guard_inventory(
                    binding, sid=self.manifest.sid
                )
                if mode == "managed-owned":
                    current = capture_managed_owned(self.manifest)
                else:
                    current = capture_managed_shared(self.manifest)
                if current != (candidate, auth, binding, owner_manifest, gate):
                    raise ValueError("Managed attachment changed")
                if read_record(directory, sid=self.manifest.sid) != gate:
                    raise ValueError("Owner activation changed")
                result["bridge_admission"] = gate.phase
                result["bridge_rpc"] = "ready"
            except Exception:  # noqa: BLE001 - private binding and IPC details stay local
                result["bridge_rpc"] = (
                    "unavailable"
                    if result["bridge_process"] in {"offline", "not_registered"}
                    else "not_verified"
                )
                result["agent_tasks"] = {"availability": "not_verified"}
                result["agent_diagnostics"] = {"availability": "not_verified"}
                result["runtime_readiness"] = {
                    "availability": "not_verified",
                    "runtimes": [],
                }
                result["guard_presence"] = {"availability": "not_verified"}
                result["owner_guard_inventory"] = {"availability": "not_verified"}
        try:
            connectors = [
                peer
                for provider in ("cloudflare", "openai")
                for peer in storage.component_inventory(provider)
                if peer.instance_id == self.manifest.instance_id
            ]
            for peer in connectors[:16]:
                result["connectors"].append(
                    {"provider": peer.component, "state": process_state(peer)}
                )
            result["connector_inventory"] = "truncated" if len(connectors) > 16 else "known"
        except Exception:  # noqa: BLE001 - retain independent Bridge evidence
            result["connector_inventory"] = "not_verified"
        return result

    def preview(self):
        observed = {}
        capability_diff = None
        reason = None
        try:
            observed = self.validate(observation_only=True)
            capability_diff = self._capability_diff(observed)
        except Exception as exc:  # noqa: BLE001 - expose only stable reason codes
            _, reason = _error(exc)
            try:
                observed = self.status(observation_only=True)
            except Exception:  # noqa: BLE001 - missing evidence stays unknown
                observed = {}
            if reason == "OWNER_AUTH_REQUIRED":
                capability_diff = self._capability_diff(observed)
        return preview_result(
            self.manifest.instance_id,
            observed,
            container_action="not_applicable",
            reason_code=reason,
            capability_diff=capability_diff,
        )

    def restart(self):
        self.validate()
        return activate_managed_core(self.manifest, self.scheduler, start_only=False)


def main(argv: list[str] | None = None) -> int:
    return run_operator(NativeOperator, argv)


if __name__ == "__main__":
    raise SystemExit(main())
