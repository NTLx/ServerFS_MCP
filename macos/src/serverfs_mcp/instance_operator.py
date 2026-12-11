"""Host-local managed Core operator for macOS."""

from __future__ import annotations

from pathlib import Path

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

    def status(self):
        if self.identity.bridge_mode == "shared":
            from .darwin_managed_shared_core import managed_shared_status

            return managed_shared_status(self.identity)
        if self.identity.bridge_mode == "owned":
            observed = owned_instance_status(self.identity)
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

    def validate(self):
        if self.identity.bridge_mode == "shared":
            from .darwin_managed_shared_core import capture_installed_shared_core

            try:
                captured = capture_installed_shared_core(self.identity)
            except Exception:
                raise OperatorRefusal("OWNER_AUTH_REQUIRED") from None
            if captured.manifest != self.document:
                raise OperatorRefusal("CONFIG_CHANGED", 5)
            observed = self.status()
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
            observed = self.status()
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
        observed = self.status()
        revision = file_core_revision(candidate)
        if observed.get("configured_revision") != revision:
            raise OperatorRefusal("CONFIG_CHANGED", 5)
        return observed

    def _shared_candidate_for_preview(self):
        from .darwin_shared_binding_private import load_shared_core_binding
        from .managed_policy_input import capture_candidate

        if _read_private_json(self.root / "services.json", max_bytes=1_048_576) != self.document:
            raise ValueError("managed Shared manifest changed")
        binding_path = self.root / "shared-bridge-binding.json"
        raw = _read_private_json(binding_path, max_bytes=16_384)
        socket_path = Path(raw["socket_path"])
        binding = load_shared_core_binding(
            identity=self.identity,
            trusted_core_home=self.root,
            binding_path=binding_path,
            expected_socket_path=socket_path,
        )
        info = self.document["core"]
        candidate = capture_candidate(
            self.root,
            protected_directories=(
                *runtime._managed_protected(self.root, self.identity.instance_id),
                Path(info["source_env_parent"]),
                binding.bridge_config_path.parent,
            ),
        )
        auth = _read_private_json(
            self.root / "http-origin-environment.json", max_bytes=16_384
        )
        return candidate, auth, info["port"], binding

    def _capability_diff(self):
        try:
            from .managed_http_probe import read_effective_capabilities

            if self.identity.bridge_mode == "shared":
                candidate, auth, port, binding = self._shared_candidate_for_preview()

                def recapture():
                    fresh, _, _, fresh_binding = self._shared_candidate_for_preview()
                    return fresh, fresh_binding

                token = auth.get("SERVERFS_HTTP_API_KEY")
                expected = (candidate, binding)
            else:
                candidate_factory = (
                    runtime._managed_owned_candidate
                    if self.identity.bridge_mode == "owned"
                    else runtime._managed_file_candidate
                )
                candidate = candidate_factory(self.identity, self.document, self.root)
                _, port, _, environment, _ = runtime._core_launch_details(
                    self.identity, self.document, self.root
                )
                token = environment.get("SERVERFS_HTTP_API_KEY")

                def recapture():
                    return candidate_factory(self.identity, self.document, self.root)

                expected = candidate

            effective = read_effective_capabilities(port, token)
            if effective is None or recapture() != expected:
                return None
            return capability_diff_result(candidate, effective)
        except Exception:  # noqa: BLE001 - unavailable evidence remains unknown
            return None

    def preview(self):
        observed = {}
        capability_diff = None
        reason = None
        try:
            observed = self.validate()
            capability_diff = self._capability_diff()
        except Exception as exc:  # noqa: BLE001 - expose only stable reason codes
            _, reason = _error(exc)
            if reason in {"OWNER_AUTH_REQUIRED", "NOT_VERIFIED", "CONFIG_CHANGED"}:
                capability_diff = self._capability_diff()
            try:
                observed = self.status()
            except Exception:  # noqa: BLE001 - missing evidence stays unknown
                observed = {}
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
