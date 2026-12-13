"""Explicit component-only Windows v0.25 service operator interface.

No legacy "serverfs service" alias or Tunnel/Bridge cascade. This CLI does
not automatically create folders, credentials, Python environments or
workdir permissions. A normal current-user admin must prepare private paths
once before any manifest is published.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from serverfs_mcp.instance_identity import DEFAULT_INSTANCE_ID, InstanceIdentityError, valid_id

from . import storage
from .spec import COMPONENTS, Manifest, ManifestError
from .tasks import Scheduler, TaskError


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(prog="serverfs-windows-v25")
    result.add_argument("component", choices=tuple(COMPONENTS))
    result.add_argument("--instance", default=DEFAULT_INSTANCE_ID)
    result.add_argument("--connector-id")
    result.add_argument(
        "action",
        choices=(
            "prepare",
            "configure",
            "migrate-v0270",
            "install",
            "status",
            "start",
            "stop",
            "restart",
            "uninstall",
        ),
    )
    result.add_argument("--config", type=Path)
    result.add_argument(
        "--policy-mode", choices=("managed-file-only", "managed-owned", "managed-shared")
    )
    result.add_argument("--auth-file", type=Path)
    result.add_argument("--port", type=int)
    result.add_argument("--hostname")
    result.add_argument("--bridge-python", type=Path)
    result.add_argument("--cloudflared", type=Path)
    result.add_argument("--token-file", type=Path)
    result.add_argument("--tunnel-client", type=Path)
    result.add_argument("--tunnel-id")
    result.add_argument("--control-plane-key-file", type=Path)
    result.add_argument("--core-auth-header-file", type=Path)
    result.add_argument("--bridge-mode", choices=("owned", "shared"), help=argparse.SUPPRESS)
    result.add_argument("--core-method", action="append", default=[], help=argparse.SUPPRESS)
    result.add_argument("--publish-core-selectors", action="store_true", help=argparse.SUPPRESS)
    result.add_argument("--owner-policy", type=Path, help=argparse.SUPPRESS)
    return result


_FLAGS = {
    "config": "config",
    "policy_mode": "policy_mode",
    "auth_file": "auth_file",
    "port": "port",
    "hostname": "hostname",
    "bridge_python": "bridge_python",
    "cloudflared": "cloudflared",
    "token_file": "token_file",
    "tunnel_client": "tunnel_client",
    "tunnel_id": "tunnel_id",
    "control_plane_key_file": "control_plane_key_file",
    "core_auth_header_file": "core_auth_header_file",
}


def _requested_settings(args: argparse.Namespace) -> dict[str, str | int]:
    supplied = {
        field: getattr(args, option)
        for option, field in _FLAGS.items()
        if getattr(args, option) is not None
    }
    return {
        key: str(value) if isinstance(value, Path) else value for key, value in supplied.items()
    }


def _preflight(manifest: Manifest, *, allow_staged=False) -> None:
    from .runtime import _core_configuration, _private_input, _roots

    if manifest.component == "core":
        if manifest.settings.get("policy_mode") == "managed-shared":
            from .runtime import capture_managed_shared

            capture_managed_shared(
                manifest, allow_blocked=allow_staged, verify_live=not allow_staged
            )
            return
        if manifest.settings.get("policy_mode") == "managed-owned":
            from .runtime import capture_managed_owned

            if allow_staged:
                from serverfs_mcp.managed_activation import read_record

                gate = read_record(
                    storage.home("bridge", manifest.instance_id) / "state", sid=manifest.sid
                )
                if gate.phase == "blocked":
                    capture_managed_owned(manifest, phase="blocked")
                    return
            capture_managed_owned(manifest)
            return
        if manifest.settings.get("policy_mode") == "managed-file-only":
            from .runtime import _managed_core_candidate

            candidate = _managed_core_candidate(manifest)
            _core_configuration(manifest, candidate=candidate)
            return
        _core_configuration(manifest)
        if manifest.instance_id != DEFAULT_INSTANCE_ID:
            from serverfs_mcp.native_config import load_native_config

            workdirs, policy = load_native_config(Path(str(manifest.settings["config"])))
            if policy.bridge_required:
                from .core_bridge_binding import load_native_core_bridge_binding

                load_native_core_bridge_binding(manifest, workdirs)
            else:
                from .core_bridge_binding import refuse_uncoordinated_managed_detach

                refuse_uncoordinated_managed_detach(manifest)
        return
    if manifest.component == "bridge":
        if manifest.instance_id != DEFAULT_INSTANCE_ID:
            from .bridge_v2_owner import load_native_bridge_plan

            load_native_bridge_plan(manifest)
            return
        from serverfs_mcp.native_config import load_native_config

        config, roots = _roots(Path(str(manifest.settings["config"])))
        _workdirs, settings = load_native_config(config)
        if not settings.bridge_required:
            raise ManifestError("Bridge must be enabled by native workdir policy")
        _private_input(Path(str(manifest.settings["bridge_python"])), roots, manifest.sid)
        return
    core = (
        storage.load("core")
        if manifest.instance_id == DEFAULT_INSTANCE_ID
        else storage.load("core", manifest.instance_id)
    )
    if (
        manifest.settings["port"] != core.settings["port"]
        or manifest.settings["hostname"] != core.settings["hostname"]
    ):
        raise ManifestError("connector target does not match the independent Core")
    if core.settings.get("policy_mode") == "managed-file-only":
        from .runtime import _managed_core_candidate

        candidate = _managed_core_candidate(core, connector=manifest)
        roots = [wd.root for wd in candidate.workdirs]
    else:
        _config, roots = _roots(Path(str(core.settings["config"])))
    if manifest.component == "cloudflare":
        for key in ("cloudflared", "token_file"):
            _private_input(Path(str(manifest.settings[key])), roots, manifest.sid)
    else:
        for key in ("tunnel_client", "control_plane_key_file", "core_auth_header_file"):
            _private_input(Path(str(manifest.settings[key])), roots, manifest.sid)


def _assert_instance_isolation(manifest: Manifest, *, proposed=None) -> None:
    if manifest.instance_id == DEFAULT_INSTANCE_ID:
        return
    if manifest.component == "core":
        from .isolation import assert_core_isolation

        assert_core_isolation(manifest, storage.core_inventory())
    elif manifest.component == "bridge":
        from .bridge_v2_owner import load_owned_bridge_workdir_claims
        from .workdir_ownership import assert_independent_bridge_roots

        if proposed is None:
            proposed = load_owned_bridge_workdir_claims(manifest)
        existing = tuple(
            claim
            for peer in storage.component_inventory("bridge")
            if peer.instance_id != manifest.instance_id
            for claim in load_owned_bridge_workdir_claims(peer)
        )
        assert_independent_bridge_roots(proposed, existing)
    elif manifest.component in ("cloudflare", "openai"):
        from .isolation import assert_connector_isolation

        peers = (
            *storage.component_inventory("cloudflare"),
            *storage.component_inventory("openai"),
        )
        assert_connector_isolation(manifest, peers)


def configure(args: argparse.Namespace) -> dict[str, bool | str]:
    from serverfs_mcp.native_endpoint import current_user_sid

    options = _requested_settings(args)
    profile = {
        "schema": 1 if args.instance == DEFAULT_INSTANCE_ID else 2,
        "component": args.component,
        "sid": current_user_sid(),
        "pythonw": str(
            storage.pinned_pythonw(args.component)
            if args.instance == DEFAULT_INSTANCE_ID
            else storage.pinned_pythonw(args.component, args.instance)
        ),
        "settings": options,
    }
    if args.instance != DEFAULT_INSTANCE_ID:
        profile["instance_id"] = args.instance
        if args.connector_id is not None:
            profile["connector_id"] = args.connector_id
    manifest = Manifest.parse(profile)

    def stage():
        _preflight(manifest)
        _assert_instance_isolation(manifest)
        storage.stage(manifest)

    if manifest.component in {"cloudflare", "openai"} and args.instance != DEFAULT_INSTANCE_ID:
        core = storage.load("core", args.instance)
        if core.settings.get("policy_mode") == "managed-file-only":
            from serverfs_mcp.managed_activation import hold_activation

            with hold_activation(storage.home("core", args.instance), sid=core.sid):
                if storage.load("core", args.instance) != core:
                    raise ManifestError("managed Core installation changed")
                state = Scheduler().status(core)
                if state.get("running") or state.get("enabled"):
                    raise ManifestError("stop managed Core before staging a Connector")
                stage()
        else:
            stage()
    else:
        stage()
    return {"component": manifest.component, "configured": True}


def _legacy_bridge_active() -> bool:
    """Exclude an active legacy owner, distinguishing exact absence from query failure."""
    from serverfs_mcp.windows_service import TASK_NAME, _schtasks_executable

    from .tasks import _NOT_FOUND, _run

    # Use Scheduler's locale-independent HRESULT contract (also used by
    # Scheduler._task_xml). A failed targeted PowerShell query alone does
    # not distinguish an absent task from an inaccessible Scheduler.
    query = _run([str(_schtasks_executable()), "/Query", "/TN", TASK_NAME, "/XML", "/HResult"])
    if query.returncode != 0:
        if query.returncode & 0xFFFFFFFF in _NOT_FOUND:
            return False
        raise TaskError("legacy same-user Bridge ownership cannot be excluded")
    script = (
        "$ErrorActionPreference='Stop';"
        "$t=@(Get-ScheduledTask -TaskPath '\\' -TaskName 'ServerFS Native Tunnel');"
        "if($t.Count -ne 1){exit 17};"
        "[Console]::Out.Write($t[0].State.ToString())"
    )
    result = _run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script])
    if result.returncode != 0:
        raise TaskError("legacy same-user Bridge ownership cannot be excluded")
    state = result.stdout.decode("ascii", errors="replace").strip()
    if state not in ("Running", "Ready", "Disabled", "Queued"):
        raise TaskError("legacy Bridge owner state is unknown")
    return state in ("Running", "Queued")


def dispatch(args: argparse.Namespace) -> dict[str, bool | str]:
    try:
        valid_id(args.instance)
    except InstanceIdentityError as exc:
        raise ManifestError("invalid service instance ID") from exc
    if args.connector_id is not None:
        if args.instance == DEFAULT_INSTANCE_ID or args.component not in ("cloudflare", "openai"):
            raise ManifestError("Connector ID requires an independent ingress instance")
        try:
            valid_id(args.connector_id)
        except InstanceIdentityError as exc:
            raise ManifestError("invalid Connector ID") from exc
    if args.action != "configure" and _requested_settings(args):
        raise ManifestError("configuration options are allowed only for configure")
    bridge_mode = getattr(args, "bridge_mode", None)
    core_methods = getattr(args, "core_method", [])
    publish_core_selectors = getattr(args, "publish_core_selectors", False)
    owner_policy = getattr(args, "owner_policy", None)
    if (
        bridge_mode is not None
        or core_methods
        or publish_core_selectors
        or owner_policy is not None
    ):
        if (
            args.action != "migrate-v0270"
            or args.component != "bridge"
            or bridge_mode is None
            or not core_methods
            or (owner_policy is not None and bridge_mode != "shared")
        ):
            raise ManifestError("legacy method authority requires a Bridge migration")
    if args.action == "prepare":
        if args.connector_id is not None:
            storage.prepare(args.component, args.instance, args.connector_id)
        elif args.instance != DEFAULT_INSTANCE_ID:
            storage.prepare(args.component, args.instance)
        else:
            storage.prepare(args.component)
        return {"component": args.component, "prepared": True}
    if args.action == "configure":
        return configure(args)
    manifest = (
        storage.load(args.component, args.instance, args.connector_id)
        if args.connector_id is not None
        else storage.load(args.component, args.instance)
        if args.instance != DEFAULT_INSTANCE_ID
        else storage.load(args.component)
    )
    service = Scheduler()
    if args.action == "migrate-v0270":
        from .migration import migrate_file_only, run_legacy_bridge_worker

        if bridge_mode is not None:
            return run_legacy_bridge_worker(
                manifest,
                mode=bridge_mode,
                scheduler=service,
                core_methods=core_methods,
                publish_selectors=publish_core_selectors,
                owner_policy=owner_policy,
            )
        return migrate_file_only(manifest, service)
    if args.action == "status":
        response = service.status(manifest)
        if manifest.settings.get("policy_mode") in {
            "managed-file-only",
            "managed-owned",
            "managed-shared",
        }:
            from .managed_status import configuration_status

            response.update(configuration_status(manifest, response))
        return response
    if manifest.settings.get("policy_mode") in {
        "managed-file-only",
        "managed-owned",
        "managed-shared",
    }:
        from serverfs_mcp.managed_activation import hold_activation

        from .managed_lifecycle import activate_managed_core, stop_managed_core

        if args.action in {"start", "restart"}:
            return activate_managed_core(manifest, service, start_only=args.action == "start")
        if args.action == "stop":
            return stop_managed_core(manifest, service)
        if args.action in {"install", "uninstall"}:
            with hold_activation(storage.home("core", manifest.instance_id), sid=manifest.sid):
                if storage.load("core", manifest.instance_id) != manifest:
                    raise ManifestError("installed Core identity changed")
                if args.action == "install":
                    if manifest.settings.get("policy_mode") in {"managed-owned", "managed-shared"}:
                        _preflight(manifest, allow_staged=True)
                    else:
                        _preflight(manifest)
                    _assert_instance_isolation(manifest)
                    return service.install(manifest)
                if manifest.settings.get("policy_mode") == "managed-shared":
                    raise ManifestError(
                        "Shared Core retirement requires owner-authorized grant revocation"
                    )
                return service.uninstall(manifest)
    if (
        args.component == "bridge"
        and args.instance != DEFAULT_INSTANCE_ID
        and args.action in {"stop", "uninstall"}
    ):
        # Detect the independent managed installation even if the current
        # config was corrupted. Do not silently fall through to legacy stop.
        marker = storage.home("bridge", manifest.instance_id) / "owner-installation.json"
        try:
            marker.lstat()
        except FileNotFoundError:
            pass
        else:
            storage.check_private(marker, directory=False, sid=manifest.sid)
            if args.action == "uninstall":
                raise ManifestError("managed owner removal requires coordinated retirement")
            from .managed_lifecycle import stop_managed_owner

            return stop_managed_owner(manifest, service)
    if args.action == "install":
        _preflight(manifest)
        _assert_instance_isolation(manifest)
        return service.install(manifest)
    if args.action == "uninstall":
        return service.uninstall(manifest)
    if (
        args.action in ("start", "restart")
        and args.component == "bridge"
        and args.instance == DEFAULT_INSTANCE_ID
    ):
        if _legacy_bridge_active():
            raise TaskError("legacy same-user Bridge remains active; W3 handover is required")
    if (
        args.component == "bridge"
        and args.instance != DEFAULT_INSTANCE_ID
        and args.action in {"start", "restart"}
    ):
        from .bridge_v2_owner import load_native_bridge_plan

        plan = load_native_bridge_plan(manifest)
        if plan.managed_generation is not None:
            marker = storage.home("bridge", manifest.instance_id) / "owner-installation.json"
            storage.check_private(marker, directory=False, sid=manifest.sid)
            if not 0 < marker.stat().st_size <= 262_144:
                raise ManifestError("managed Bridge installation inventory is invalid")
            installation = json.loads(marker.read_text("utf-8"))
            shared = (
                isinstance(installation, dict)
                and installation.get("bridge_mode") == "shared"
                and installation.get("bridge_id") == manifest.instance_id
            )
            if shared:
                if args.action == "restart":
                    from .shared_owner_operator import restart_shared_owner

                    return restart_shared_owner(manifest, service)
                from .managed_lifecycle import activate_staged_shared_owner

                return activate_staged_shared_owner(manifest, service)
            if args.action != "start":
                raise ManifestError(
                    "managed Bridge restart requires a coordinated owner transaction"
                )
            from .managed_lifecycle import activate_staged_owner

            return activate_staged_owner(manifest, service)
    if args.action in ("start", "restart"):
        _preflight(manifest)
        _assert_instance_isolation(manifest)
        if manifest.component == "bridge" and manifest.instance_id != DEFAULT_INSTANCE_ID:
            from .legacy_bridge_ownership import assert_legacy_writable_roots_disjoint

            assert_legacy_writable_roots_disjoint(manifest)
    if args.action == "start":
        return service.start(manifest)
    if args.action == "stop":
        return service.stop(manifest)
    if args.action == "restart":
        service.stop(manifest)
        return service.start(manifest)
    raise ManifestError("unsupported service lifecycle command")


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        result = dispatch(args)
    except Exception as exc:  # noqa: BLE001 - fixed redacted operator messages only
        message = (
            str(exc)
            if isinstance(exc, (ManifestError, TaskError, storage.StorageError))
            else f"service refused ({type(exc).__name__})"
        )
        print("windows-v25: " + message, file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True, separators=(",", ":")))
    return 5 if result.get("configuration_changed") is True else 0


if __name__ == "__main__":
    raise SystemExit(main())
