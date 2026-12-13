"""Host-local managed Core operator for macOS."""

from __future__ import annotations

from . import darwin_instance_runtime as runtime
from .darwin_instance_owned_lifecycle import owned_instance_status
from .darwin_instances import instance_service_home
from .darwin_managed_lifecycle import activate_managed_core
from .darwin_owned_v2_bootstrap import _read_private_json
from .instance_identity import InstanceIdentity
from .managed_operator import (
    OperatorRefusal,
    _error,
    capability_diff_result,
    preview_result,
    run_operator,
)
from .managed_policy_input import file_core_revision


class NativeOperator:
    def __init__(self, target: str):
        self.identity = InstanceIdentity(instance_id=target)
        try:
            root = instance_service_home(self.identity)
            document = _read_private_json(root / "services.json", max_bytes=1_048_576)
            mode = document.get("core", {}).get("policy_mode")
            if mode == "managed-shared":
                self.identity = InstanceIdentity(target, "shared", document["bridge_id"])
                if not runtime._shared_collision_owner_valid(document, target):
                    raise ValueError("invalid Shared manifest")
                self.root, self.document = root, document
            else:
                if mode == "managed-owned":
                    self.identity = InstanceIdentity(target, "owned", target)
                self.root, self.document = runtime._load_connector_owner(self.identity)
        except (OSError, ValueError):
            raise OperatorRefusal("COMPONENT_NOT_INSTALLED") from None
        if mode not in {"managed-file-only", "managed-owned", "managed-shared"}:
            raise OperatorRefusal("OWNER_AUTH_REQUIRED")
        if mode == "managed-file-only":
            runtime._core_launch_details(self.identity, self.document, self.root)

    def config_path(self):
        return self.root / "serverfs.toml"

    def status(self, *, observation_only=False):
        if self.identity.bridge_mode == "shared":
            from .darwin_managed_shared_core import managed_shared_status

            return managed_shared_status(self.identity)
        if self.identity.bridge_mode == "owned":
            observed = owned_instance_status(self.identity, observation_only=observation_only)
            registration = observed["registrations"].get("core")
        else:
            observed = runtime.instance_status(self.identity)
            registration = observed["components"].get("core")
        pid = observed["pids"].get("core")
        effective = observed.get("effective_revision")
        observed["component_state"] = (
            "ready"
            if effective is not None
            else "stopped"
            if registration in {"not-registered", "not-found"} and pid is None
            else "unknown"
        )
        return observed

    def validate(self, *, observation_only=False):
        if self.identity.bridge_mode == "shared":
            from .darwin_managed_shared_core import capture_installed_shared_core

            try:
                captured = capture_installed_shared_core(self.identity)
            except Exception:
                raise OperatorRefusal("OWNER_AUTH_REQUIRED") from None
            if captured.manifest != self.document:
                raise OperatorRefusal("CONFIG_CHANGED", 5)
            observed = self.status(observation_only=observation_only)
            if (
                observed["configuration_state"] not in {"applied", "pending"}
                or observed["configured_revision"] != captured.revision
            ):
                raise OperatorRefusal("OWNER_AUTH_REQUIRED")
            return observed
        root, current = runtime._load_connector_owner(self.identity)
        if root != self.root or current != self.document:
            raise OperatorRefusal("CONFIG_CHANGED", 5)
        if self.identity.bridge_mode == "owned":
            try:
                runtime._managed_owned_candidate(self.identity, current, root)
            except runtime.DarwinInstanceRuntimeError as exc:
                if str(exc) == "managed owned Core policy is invalid":
                    raise OperatorRefusal("INVALID_CONFIG", 2) from None
                raise
            observed = self.status(observation_only=observation_only)
            if observation_only and observed.get("preview_reason") in {
                "ACTIVE_TASK_CONFLICT",
                "DURABLE_TASK_STATE_BLOCKED",
            }:
                raise OperatorRefusal(observed["preview_reason"])
            if (
                observed.get("configuration_state") not in {"applied", "pending"}
                or observed.get("configured_revision") is None
                or observed.get("owner_activation_phase") != "applied"
                or observed["registrations"].get("bridge") != "enabled"
                or observed["pids"].get("bridge") is None
            ):
                raise OperatorRefusal("OWNER_AUTH_REQUIRED")
            return observed
        try:
            candidate = runtime._managed_file_candidate(self.identity, current, root)
        except runtime.DarwinInstanceRuntimeError as exc:
            if str(exc) == "managed file-only Core policy is invalid":
                raise OperatorRefusal("INVALID_CONFIG", 2) from None
            raise
        runtime._core_details(self.identity, current, root, managed_candidate=candidate)
        _, _, _, env, _ = runtime._core_launch_details(self.identity, current, root)
        if not env.get("SERVERFS_HTTP_API_KEY"):
            raise OperatorRefusal("NOT_VERIFIED")
        observed = self.status(observation_only=observation_only)
        revision = file_core_revision(candidate)
        if observed.get("configured_revision") != revision:
            raise OperatorRefusal("CONFIG_CHANGED", 5)
        return observed

    def _capability_diff(self, observed):
        revision = observed.get("effective_revision")
        if observed.get("component_state") != "ready" or not revision:
            return None
        try:
            from . import darwin_managed_readiness as readiness
            from .managed_http_probe import read_effective_capabilities

            def capture():
                if self.identity.bridge_mode == "shared":
                    from .darwin_managed_shared_core import capture_managed_shared_core

                    captured = capture_managed_shared_core(self.identity, self.document, self.root)
                    return captured.candidate, captured.auth, captured.manifest["core"]["port"]
                root, document = runtime._load_connector_owner(self.identity)
                if root != self.root or document != self.document:
                    raise ValueError("managed Core manifest changed")
                if self.identity.bridge_mode == "owned":
                    candidate = runtime._managed_owned_candidate(self.identity, document, root)
                    auth = _read_private_json(
                        root / "http-origin-environment.json", max_bytes=16_384
                    )
                    return candidate, auth, document["core"]["port"]
                candidate = runtime._managed_file_candidate(self.identity, document, root)
                _, port, _, auth, _ = runtime._core_launch_details(self.identity, document, root)
                return candidate, auth, port

            candidate, auth, port = capture()
            label = self.identity.macos_label("core")

            def identity():
                pid = runtime.darwin_service._launchd_job_pid(label)
                if (
                    pid is None
                    or runtime._manager(self.identity, "status", "http-origin") != "enabled"
                    or not runtime._core_listener_owned_by(pid, port)
                    or not runtime._anonymous_core_401(port)
                    or readiness.effective_revision(self.root, pid) != revision
                ):
                    return None
                birth = readiness.process_birth(pid)
                return (pid, birth) if birth is not None else None

            before = identity()
            if before is None:
                return None
            effective = read_effective_capabilities(port, auth.get("SERVERFS_HTTP_API_KEY"))
            if effective is None or identity() != before or capture() != (candidate, auth, port):
                return None
            return capability_diff_result(candidate, effective)
        except Exception:  # noqa: BLE001 - unavailable evidence remains unknown
            return None

    def support_observations(self):
        import asyncio

        from . import darwin_managed_readiness as readiness
        from .agent_leases import (
            configured_guard_aliases,
            observe_guard_presence,
            observe_owned_guard_inventory,
            observe_owned_guard_presence,
            observe_owner_guard_inventory,
        )
        from .managed_operator import (
            observe_active_tasks,
            observe_runtime_readiness,
            observe_task_diagnostics,
        )

        result = {
            "source": "macos_service_manager",
            "bridge_process": (
                "disabled" if self.identity.bridge_mode == "disabled" else "not_checked"
            ),
            "bridge_admission": "not_checked",
            "bridge_rpc": (
                "not_applicable" if self.identity.bridge_mode == "disabled" else "not_verified"
            ),
            "connector_inventory": "not_verified",
            "connectors": [],
            "agent_tasks": {
                "availability": "not_applicable"
                if self.identity.bridge_mode == "disabled"
                else "not_verified"
            },
            "agent_diagnostics": {
                "availability": "not_applicable"
                if self.identity.bridge_mode == "disabled"
                else "not_verified"
            },
            "runtime_readiness": {
                "availability": "not_applicable"
                if self.identity.bridge_mode == "disabled"
                else "not_verified",
                "runtimes": [],
            },
            "guard_presence": {
                "availability": "not_applicable"
                if self.identity.bridge_mode == "disabled"
                else "not_verified"
            },
            "owner_guard_inventory": {
                "availability": "not_applicable"
                if self.identity.bridge_mode == "disabled"
                else "not_verified"
            },
        }

        def probe_bridge_rpc():
            if self.identity.bridge_mode == "shared":
                from .darwin_managed_shared_core import (
                    capture_installed_shared_core_with_clients,
                    capture_managed_shared_core,
                )

                captured, clients = capture_installed_shared_core_with_clients(self.identity)
                if captured.manifest != self.document or captured.owner_gate.phase != "applied":
                    return "not_verified"
                grants = captured.binding.grants or (captured.binding.grant,)
                if not isinstance(clients, dict):
                    clients = {grants[0].workdir_alias: clients}
                attached = {grant.workdir_alias for grant in grants}
                if set(clients) != attached:
                    return "not_verified"
                result["bridge_admission"] = captured.owner_gate.phase
                aliases = [
                    workdir.alias
                    for workdir in captured.candidate.workdirs
                    if workdir.agent_mode != "disabled"
                ]
                result["agent_tasks"] = observe_active_tasks(clients, aliases)
                result["agent_diagnostics"] = observe_task_diagnostics(clients, aliases)
                result["runtime_readiness"] = observe_runtime_readiness(clients, aliases)
                result["guard_presence"] = observe_guard_presence(
                    captured.owner_directory.parent / "locks", attached
                )
                result["owner_guard_inventory"] = observe_owner_guard_inventory(
                    captured.owner_directory.parent / "locks",
                    configured_guard_aliases(captured.owner),
                )
                if (
                    capture_managed_shared_core(self.identity, captured.manifest, self.root)
                    != captured
                ):
                    raise ValueError("Shared attachment changed")
                return "ready"
            if self.identity.bridge_mode == "owned":
                from .darwin_instance_bridge_identity import named_owned_bridge_resources
                from .darwin_owned_v2_bootstrap import (
                    load_owned_v2_clients,
                    owned_protocol_marker,
                )
                from .darwin_shared_bridge_readiness import probe_shared_v2_bridge
                from .managed_activation import owner_generation_revision, read_record

                resources = named_owned_bridge_resources(self.identity)
                gate = read_record(resources.state_dir)
                result["bridge_admission"] = gate.phase
                protocol, manifest = owned_protocol_marker(self.identity)
                if protocol != "v2" or manifest != self.document or gate.phase != "applied":
                    return "not_verified"
                core_gate = read_record(self.root)
                if core_gate.phase != "applied":
                    return "not_verified"
                clients = load_owned_v2_clients(
                    self.identity, self.config_path(), timeout_seconds=3
                )
                result["owner_guard_inventory"] = observe_owned_guard_inventory(resources, clients)
                if not clients or any(
                    client._managed_generation is None
                    or owner_generation_revision(client._managed_generation) != gate.revision
                    for client in clients.values()
                ):
                    return "not_verified"

                async def probe_all():
                    async with asyncio.timeout(10):
                        for client in clients.values():
                            if not await probe_shared_v2_bridge(
                                client,
                                resources.socket_path,
                                timeout_seconds=3,
                                require_private_parent=True,
                            ):
                                return False
                    return True

                if not asyncio.run(probe_all()):
                    return "not_verified"
                aliases = [alias for alias, client in clients.items() if client.agent_enabled]
                result["agent_tasks"] = observe_active_tasks(clients, aliases)
                result["agent_diagnostics"] = observe_task_diagnostics(clients, aliases)
                result["runtime_readiness"] = observe_runtime_readiness(clients, aliases)
                result["guard_presence"] = observe_owned_guard_presence(resources, clients)
                if (
                    read_record(resources.state_dir) != gate
                    or read_record(self.root) != core_gate
                    or owned_protocol_marker(self.identity) != (protocol, manifest)
                ):
                    raise ValueError("Owned attachment changed")
                return "ready"
            return "not_applicable"

        if self.identity.bridge_mode == "shared":
            try:
                result["bridge_rpc"] = probe_bridge_rpc()
            except Exception:  # noqa: BLE001 - private binding and IPC details stay local
                result["bridge_rpc"] = "not_verified"
                result["agent_tasks"] = {"availability": "not_verified"}
                result["agent_diagnostics"] = {"availability": "not_verified"}
                result["runtime_readiness"] = {
                    "availability": "not_verified",
                    "runtimes": [],
                }
                result["guard_presence"] = {"availability": "not_verified"}
                result["owner_guard_inventory"] = {"availability": "not_verified"}
            result["connector_inventory"] = "not_supported"
            return result

        def process_state(service, component, connector_id=None):
            try:
                registration = runtime._manager(self.identity, "status", service)
                label = self.identity.macos_label(component, connector_id)
                pid = runtime.darwin_service._launchd_job_pid(label)
                if registration == "requires-approval":
                    return "needs_approval"
                if registration in {"not-registered", "not-found"} and pid is None:
                    return "not_registered"
                if registration == "enabled":
                    if pid is None:
                        return "offline"
                    if readiness.process_birth(pid) is not None:
                        return "owner_alive"
                return "not_verified"
            except Exception:  # noqa: BLE001 - native details remain private
                return "not_verified"

        if self.identity.bridge_mode == "owned":
            result["bridge_process"] = process_state("agent-bridge", "bridge")
            try:
                result["bridge_rpc"] = probe_bridge_rpc()
            except Exception:  # noqa: BLE001 - private binding and IPC details stay local
                result["bridge_rpc"] = "not_verified"
                result["agent_tasks"] = {"availability": "not_verified"}
                result["agent_diagnostics"] = {"availability": "not_verified"}
                result["runtime_readiness"] = {
                    "availability": "not_verified",
                    "runtimes": [],
                }
                result["guard_presence"] = {"availability": "not_verified"}
                result["owner_guard_inventory"] = {"availability": "not_verified"}
            if (
                result["bridge_process"] in {"offline", "not_registered"}
                and result["bridge_rpc"] != "ready"
            ):
                result["bridge_rpc"] = "unavailable"
        try:
            root, document = runtime._load_connector_owner(self.identity)
            if root != self.root or document != self.document:
                return result
            port = document["core"]["port"]
            runtime._verify_cloudflare_spec(root, document, port)
            runtime._verify_openai_spec(root, document, port)
            services = [
                service
                for service in sorted(document["services"])
                if service.split(".", 1)[0] in {"cloudflare", "tunnel"}
            ]
            for service in services[:16]:
                kind, _, connector_id = service.partition(".")
                provider = "cloudflare" if kind == "cloudflare" else "openai"
                state = process_state(service, provider, connector_id or None)
                result["connectors"].append({"provider": provider, "state": state})
            result["connector_inventory"] = "truncated" if len(services) > 16 else "known"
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
            self.identity.instance_id,
            observed,
            container_action="not_applicable",
            reason_code=reason,
            capability_diff=capability_diff,
        )

    def restart(self):
        self.validate()
        if self.identity.bridge_mode == "shared":
            from .darwin_managed_shared_core import activate_managed_shared_core

            return activate_managed_shared_core(self.identity)
        return activate_managed_core(self.identity)


def main(argv: list[str] | None = None) -> int:
    return run_operator(NativeOperator, argv)


if __name__ == "__main__":
    raise SystemExit(main())
