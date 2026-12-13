"""Native ServerFS CLI (v0.10, §26).

Minimal stdlib-argparse command line for native deployments:

    serverfs serve --config serverfs.toml
    serverfs doctor --config serverfs.toml
    serverfs tunnel --config serverfs.toml --tunnel-id tunnel_... --api-key-file KEY
    serverfs bootstrap tunnel-client | native-wheel

Native serving uses the same MCP tools and platform backend dispatch as the
Docker service. Agent Bridge and file ingress remain disabled in this native
profile.

Output discipline (§27): MCP frames only on stdout; all structured logs go
to stderr. Doctor and bootstrap diagnostics print to stderr. The standalone
``diagnostics`` command writes its explicitly requested local report to stdout;
it is not registered with or reachable through the MCP server.
"""

from __future__ import annotations

import argparse
import asyncio
import atexit
import json
import os
import sys
import time
from pathlib import Path

from . import SERVER_VERSION
from . import logging as jsonlog
from .native_config import NativeConfigError, load_native_config


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="serverfs",
        description="ServerFS native MCP filesystem service",
    )
    parser.add_argument("--version", action="version", version=f"serverfs {SERVER_VERSION}")
    sub = parser.add_subparsers(dest="command", required=True)

    migration = sub.add_parser("migrate-v0270", help="Run a stopped v0.27 Core migration")
    migration.add_argument("--instance", required=True)
    migration.add_argument("--owned-bridge", action="store_true", help=argparse.SUPPRESS)
    migration.add_argument("--publish-core-selectors", action="store_true", help=argparse.SUPPRESS)

    owner = sub.add_parser("owner", help="Manage an installed independent Shared Bridge")
    owner_sub = owner.add_subparsers(dest="owner_command", required=True)
    for operation in ("validate", "restart", "status"):
        command = owner_sub.add_parser(operation)
        command.add_argument("--bridge-id", required=True)
        command.add_argument("--json", action="store_true", help="JSON result (default)")

    instance = sub.add_parser("instance", help="Manage a named managed Core instance")
    instance_sub = instance.add_subparsers(dest="instance_command", required=True)
    for operation in ("config-path", "preview", "support-bundle", "validate", "restart", "status"):
        command = instance_sub.add_parser(operation)
        command.add_argument("--instance", required=True)
        if operation != "config-path":
            command.add_argument("--json", action="store_true", help="JSON result (default)")

    serve = sub.add_parser("serve", help="Run the ServerFS MCP service (native profile)")
    serve.add_argument(
        "--config",
        required=True,
        type=Path,
        help="Path to serverfs.toml (operator configuration; never agent input)",
    )
    serve.add_argument(
        "--transport",
        choices=("stdio", "streamable-http"),
        default="stdio",
        help="Native transport (default: stdio)",
    )
    serve.add_argument("--port", "--http-port", dest="port", type=_http_port_arg, default=8765)
    serve.add_argument("--path", type=_http_path_arg, default="/mcp")
    serve.add_argument("--macos-managed-instance", default=None, help=argparse.SUPPRESS)
    serve.add_argument(
        "--macos-instance",
        default=None,
        help="macOS only: explicit named owned Core identity, verified against private manifest",
    )
    serve.add_argument(
        "--macos-shared-bridge",
        default=None,
        help="macOS only: explicitly bind a named Core to an authenticated shared Bridge",
    )
    serve.add_argument(
        "--macos-agent-protocol",
        choices=("v2",),
        default=None,
        help="macOS only: explicitly use signed-v2 Agent IPC for a staged owned Core",
    )

    doctor = sub.add_parser("doctor", help="Report configuration/platform diagnostics (read-only)")
    doctor.add_argument("--config", required=True, type=Path, help="Path to serverfs.toml")
    doctor.add_argument(
        "--env-file", type=Path, help="Proxy settings file (default: sibling .env, if present)"
    )
    doctor.add_argument(
        "--tunnel-client", type=Path, help="tunnel-client.exe to probe (default: bootstrap dir)"
    )

    diagnostics = sub.add_parser("diagnostics", help="Read local Agent Bridge diagnostics")
    diagnostics_sub = diagnostics.add_subparsers(dest="diagnostics_command", required=True)
    for name in ("snapshot", "task"):
        diagnostic = diagnostics_sub.add_parser(name)
        diagnostic.add_argument(
            "--format", choices=("json", "human"), default="human", dest="diagnostics_format"
        )
        if name == "task":
            diagnostic.add_argument("task_id")

    tunnel = sub.add_parser("tunnel", help="Run the official tunnel-client with native ServerFS")
    tunnel.add_argument("--config", required=True, type=Path, help="Path to serverfs.toml")
    tunnel.add_argument(
        "--env-file", type=Path, help="Proxy settings file (default: sibling .env, if present)"
    )
    tunnel.add_argument(
        "--tunnel-client",
        type=Path,
        help="Path to official tunnel-client.exe (default: bootstrapped copy)",
    )
    tunnel.add_argument("--tunnel-id", required=True, help="OpenAI tunnel_... identifier")
    tunnel.add_argument(
        "--api-key-file",
        type=Path,
        help=(
            "Control-plane key file (Windows flow). On macOS the key may instead be "
            "set as CONTROL_PLANE_API_KEY in the environment (.env)"
        ),
    )
    tunnel.add_argument(
        "--base-url",
        help="Override the https control-plane endpoint (acceptance/ops use; default upstream)",
    )
    tunnel.add_argument(
        "--health-listen-addr",
        help=(
            "tunnel-client health bind: 127.0.0.1:<port 0..65535> only "
            "(default 127.0.0.1:0, an ephemeral loopback port, because 8080 "
            "collides with common local services)"
        ),
    )

    bootstrap = sub.add_parser(
        "bootstrap", help="Download/verify connectivity artifacts (never touches PATH)"
    )
    bootstrap_sub = bootstrap.add_subparsers(dest="bootstrap_target", required=True)
    bt = bootstrap_sub.add_parser(
        "tunnel-client",
        help="Install an official tunnel-client under the ServerFS data dir",
    )
    bt.add_argument(
        "--version",
        help="Official release tag; defaults to the ServerFS-tested version",
    )
    bt.add_argument(
        "--manifest-sha256",
        help=(
            "SHA-256 of that release's official SHA256SUMS.txt; required when --version "
            "differs from the ServerFS-tested version"
        ),
    )
    bt.add_argument("--force", action="store_true", help="Reinstall over an existing bootstrap")
    bw = bootstrap_sub.add_parser(
        "native-wheel", help="Download and verify the published Windows native wheel"
    )
    bw.add_argument("--url", required=True, help="Exact https release URL of the .whl")
    bw.add_argument("--sha256", required=True, help="Release-recorded SHA-256 of the wheel")
    bc = bootstrap_sub.add_parser(
        "cloudflare-client", help="Install pinned official macOS/Windows cloudflared"
    )
    bc.add_argument(
        "--artifact", type=Path, help="Local official release archive (for offline use)"
    )

    agent = sub.add_parser(
        "agent-bridge",
        help="Manage the macOS user LaunchAgent for the Agent Bridge (v0.13, darwin only)",
    )
    agent_sub = agent.add_subparsers(dest="agent_command", required=True)
    ai = agent_sub.add_parser("install", help="Generate the LaunchAgent plist and bootstrap it")
    ai.add_argument("--bridge-config", required=True, type=Path, help="Bridge JSON config path")
    ai.add_argument(
        "--bridge-executable",
        type=Path,
        help="serverfs-agent-bridge executable (default: beside the active interpreter)",
    )
    ai.add_argument("--log-dir", type=Path, help="Bridge stdout/stderr log directory")
    ai.add_argument("--force", action="store_true", help="Reinstall over an existing plist")
    configure = agent_sub.add_parser(
        "configure",
        help="Create/update the private Bridge config from serverfs.toml and private env values",
    )
    configure.add_argument("--config", required=True, type=Path, help="native serverfs.toml path")
    configure.add_argument(
        "--env-file",
        type=Path,
        help="private Agent/Jev/proxy settings file (default: current process environment)",
    )
    agent_sub.add_parser("start", help="Kickstart the LaunchAgent")
    ar = agent_sub.add_parser(
        "restart",
        help="Optionally synchronize serverfs.toml policy, then kickstart -k the LaunchAgent",
    )
    ar.add_argument(
        "--config",
        type=Path,
        help="serverfs.toml to synchronize into the private Bridge config before restart",
    )
    ar.add_argument(
        "--env-file",
        type=Path,
        help="also refresh private Agent/Jev/proxy settings from this file before restart",
    )
    ar.add_argument("--_handover-child", action="store_true", help=argparse.SUPPRESS)
    async_parser = agent_sub.add_parser(
        "sync",
        help="Synchronize serverfs.toml-owned policy into the private Bridge config",
    )
    async_parser.add_argument(
        "--config", required=True, type=Path, help="native serverfs.toml path"
    )
    agent_sub.add_parser("stop", help="Stop the persistent Agent Bridge service")
    agent_sub.add_parser("status", help="Read the persistent Agent Bridge service status")
    agent_sub.add_parser("uninstall", help="Unregister the persistent Agent Bridge service")

    service = sub.add_parser(
        "service",
        help="Manage platform-native persistent ServerFS services (macOS / Windows)",
    )
    service_sub = service.add_subparsers(dest="service_command", required=True)
    service_install = service_sub.add_parser(
        "install",
        help="Build/install the native Service Manager and register Tunnel/Agent Bridge",
    )
    service_install.add_argument(
        "--config", required=True, type=Path, help="native serverfs.toml path"
    )
    service_install.add_argument(
        "--env-file",
        type=Path,
        help="private service settings (default: sibling .env)",
    )
    service_install.add_argument(
        "--_handover-child",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    service_install.add_argument(
        "--_handover-roots",
        help=argparse.SUPPRESS,
    )
    service_status = service_sub.add_parser("status", help="Report registration and process health")
    service_status.add_argument(
        "--format",
        dest="status_format",
        choices=("native", "common-json", "common-human"),
        default="native",
    )
    service_start = service_sub.add_parser("start", help="Register persistent services")
    service_restart = service_sub.add_parser("restart", help="Restart persistent services")
    service_restart.add_argument("--_handover-child", action="store_true", help=argparse.SUPPRESS)
    service_stop = service_sub.add_parser("stop", help="Unregister persistent services")
    for operation in (service_start, service_restart, service_stop):
        operation.add_argument(
            "--component",
            choices=("tunnel", "cloudflare", "core"),
            help="macOS component-only lifecycle; preserves other components",
        )
    service_sub.add_parser(
        "uninstall",
        help="Unregister services and remove platform-owned persistent lifecycle artifacts",
    )
    service_sub.add_parser("open-settings", help="Open System Settings > Login Items (macOS)")
    core = service_sub.add_parser(
        "core", help="Stage and inspect the independently managed macOS HTTP Core"
    )
    core_sub = core.add_subparsers(dest="core_command", required=True)
    core_stage = core_sub.add_parser(
        "stage", help="Validate and stage Core config without registering or starting it"
    )
    core_stage.add_argument("--config", required=True, type=Path)
    core_stage.add_argument("--env-file", required=True, type=Path)
    core_stage.add_argument("--http-port", required=True, type=_http_port_arg)
    core_stage.add_argument("--hostname", required=True)
    core_sub.add_parser("status")
    core_sub.add_parser("unstage", help="Remove only an unregistered staged Core definition")
    openai = service_sub.add_parser(
        "openai", help="Stage an independent macOS OpenAI Tunnel HTTP-to-Core connector"
    )
    openai_sub = openai.add_subparsers(dest="openai_command", required=True)
    openai_stage = openai_sub.add_parser(
        "stage", help="Stage direct HTTP-to-Core Tunnel without registering it"
    )
    openai_stage.add_argument("--config", required=True, type=Path)
    openai_stage.add_argument("--tunnel-client", required=True, type=Path)
    openai_stage.add_argument("--tunnel-id", required=True)
    openai_stage.add_argument("--control-plane-key-file", required=True, type=Path)
    openai_stage.add_argument("--core-bearer-file", required=True, type=Path)
    openai_sub.add_parser(
        "unstage", help="Remove an unregistered independent OpenAI HTTP connector"
    )
    cloudflare = service_sub.add_parser(
        "cloudflare", help="Manage opt-in macOS or Windows Cloudflare HTTP ingress"
    )
    cloudflare_sub = cloudflare.add_subparsers(dest="cloudflare_command", required=True)
    cloudflare_install = cloudflare_sub.add_parser("install")
    cloudflare_install.add_argument("--config", required=True, type=Path)
    cloudflare_install.add_argument("--cloudflared", required=True, type=Path)
    cloudflare_install.add_argument("--token-file", required=True, type=Path)
    cloudflare_install.add_argument("--env-file", required=True, type=Path)
    cloudflare_install.add_argument("--http-port", required=True, type=_http_port_arg)
    cloudflare_install.add_argument("--hostname", required=True)
    cloudflare_stage = cloudflare_sub.add_parser(
        "stage", help="Stage one macOS connector for an independently staged Core"
    )
    cloudflare_stage.add_argument("--config", required=True, type=Path)
    cloudflare_stage.add_argument("--cloudflared", required=True, type=Path)
    cloudflare_stage.add_argument("--token-file", required=True, type=Path)
    cloudflare_stage.add_argument("--hostname", required=True)
    cloudflare_sub.add_parser(
        "unstage", help="Remove only an unregistered independently staged macOS connector"
    )
    for lifecycle in ("status", "start", "stop", "restart", "uninstall"):
        cloudflare_sub.add_parser(lifecycle)
    parallel = service_sub.add_parser(
        "cloudflare-parallel",
        help="Manage the independent second Windows Cloudflare instance (WorkPC)",
    )
    parallel_sub = parallel.add_subparsers(dest="parallel_command", required=True)
    parallel_install = parallel_sub.add_parser("install")
    parallel_install.add_argument("--config", required=True, type=Path)
    parallel_install.add_argument("--cloudflared", required=True, type=Path)
    parallel_install.add_argument("--token-file", required=True, type=Path)
    parallel_install.add_argument("--env-file", required=True, type=Path)
    for lifecycle in ("status", "start", "stop", "restart", "uninstall"):
        parallel_sub.add_parser(lifecycle)
    for internal in ("_watchdog", "_run"):
        parallel_internal = parallel_sub.add_parser(internal, help=argparse.SUPPRESS)
        parallel_internal.add_argument("--config", required=True, type=Path, help=argparse.SUPPRESS)
        parallel_internal.add_argument(
            "--cloudflared", required=True, type=Path, help=argparse.SUPPRESS
        )
        parallel_internal.add_argument(
            "--token-file", required=True, type=Path, help=argparse.SUPPRESS
        )
        parallel_internal.add_argument(
            "--env-file", required=True, type=Path, help=argparse.SUPPRESS
        )
    service_watchdog = service_sub.add_parser("_watchdog", help=argparse.SUPPRESS)
    service_watchdog.add_argument("--config", required=True, type=Path, help=argparse.SUPPRESS)
    service_watchdog.add_argument("--env-file", required=True, type=Path, help=argparse.SUPPRESS)
    service_run = service_sub.add_parser("_run", help=argparse.SUPPRESS)
    service_run.add_argument("--config", required=True, type=Path, help=argparse.SUPPRESS)
    service_run.add_argument("--env-file", required=True, type=Path, help=argparse.SUPPRESS)
    service_sub.add_parser("_handover-cleanup", help=argparse.SUPPRESS)
    return parser


def _fail(message: str) -> int:
    sys.stderr.write(f"serverfs: {message}\n")
    jsonlog.error("cli_failed", reason=message)
    return 2


def _http_port_arg(value: str) -> int:
    try:
        port = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("port must be an integer from 1 to 65535") from exc
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError("port must be an integer from 1 to 65535")
    return port


def _http_path_arg(value: str) -> str:
    if (
        not value.startswith("/")
        or value.startswith("//")
        or any(char.isspace() for char in value)
        or "?" in value
        or "#" in value
    ):
        raise argparse.ArgumentTypeError("path must be an absolute URL path without query/fragment")
    return value


def _register_handover_finalizer(darwin_service) -> None:
    """Schedule verified cleanup at process exit for every handover-child return path."""

    def finalize() -> None:
        try:
            darwin_service.schedule_handover_cleanup()
        except darwin_service.DarwinServiceError:
            pass  # schedule_handover_cleanup persists final failure evidence.

    atexit.register(finalize)


def _load(path: Path):
    try:
        return load_native_config(path)
    except NativeConfigError as exc:
        raise SystemExit(_fail(f"configuration error: {exc}")) from exc


def _native_agent_settings(
    native_settings, *, owned_wiring: tuple[str, Path] | None = None
) -> tuple | None:
    """Build native Bridge wiring, or ``None`` when Agent and Repo Ops are both off.

    ``serverfs.toml`` is the only operator-facing source of Bridge policy: this function is gated on
    ``native_settings.bridge_required`` and never on an ambient environment variable, so a stray
    ``SERVERFS_AGENT_BRIDGE_ENABLED`` in a shell cannot turn either capability on.

    The endpoint and lock directory are **derived**, not required from the environment. A direct
    ``serverfs serve`` is not a supervisor launcher. The Bridge lifecycle belongs to the
    supervisor, so serve starts none, but it must still address one and must reach the same
    address a supervised serve would without being told. The supervisor may inject the same values
    as defence in depth; injecting *different* ones is a startup refusal, because two derivation
    paths producing two addresses would put a supervisor and a direct serve in different pipe and
    lease universes.

    With nothing listening, the ten Agent tools are still registered and calls fail closed through
    the frozen ``AgentBridgeUnavailable``. That is §15 D3's requirement, and it is why registration
    does not depend on a running Bridge.
    """
    from .config import Settings

    if not native_settings.bridge_required:
        return None

    from .native_endpoint import NativeEndpointError, resolve_native_agent_wiring

    try:
        if owned_wiring is not None:
            if sys.platform != "darwin":
                raise NativeEndpointError("named owned wiring requires macOS")
            endpoint, lock_dir = owned_wiring
        else:
            endpoint, lock_dir = resolve_native_agent_wiring()
    except NativeEndpointError as exc:
        raise SystemExit(_fail(f"agent endpoint unavailable: {exc}")) from exc

    settings = Settings(
        log_level=native_settings.log_level,
        agent_bridge_enabled=True,
        agent_bridge_socket=endpoint,
        agent_lock_dir=str(lock_dir),
    )
    from .agent_client import AgentBridgeClient

    client = AgentBridgeClient(Path(endpoint), timeout_seconds=30.0)
    return settings, client


def _darwin_ingress_helper(settings):  # noqa: ANN001 - Settings (avoid import cycle at module scope)
    """Spawn the native file-ingress helper for a darwin serve (Phase H).

    ServerFS MCP itself never fetches ChatGPT temporary URLs; the helper is
    a separate process the supervisor owns, reached over a private AF_UNIX
    HTTP socket in the per-user runtime dir. The child carries a parent
    guard so a killed supervisor cannot orphan a fetch-capable helper.
    """
    import subprocess as _subprocess
    import time as _time

    from .config import Settings
    from .darwin_libc import darwin_runtime_dir
    from .file_ingress_client import FileIngressClient

    assert isinstance(settings, Settings)
    runtime = darwin_runtime_dir() / "file-ingress-v1"
    runtime.mkdir(mode=0o700, parents=True, exist_ok=True)
    socket_path = runtime / "ingress.sock"
    child_env = {
        **os.environ,
        "SERVERFS_FILE_INGRESS_ENABLED": "true",
        "SERVERFS_FILE_INGRESS_SOCKET": str(socket_path),
        "SERVERFS_FILE_INGRESS_PARENT_GUARD": "1",
    }
    process = _subprocess.Popen(
        [sys.executable, "-m", "serverfs_mcp.file_ingress"],
        env=child_env,
        stdout=_subprocess.DEVNULL,
        stderr=_subprocess.DEVNULL,
    )
    deadline = _time.monotonic() + 10.0
    while _time.monotonic() < deadline:
        if socket_path.exists():
            return FileIngressClient(
                timeout_seconds=settings.file_ingress_timeout_seconds,
                socket_path=socket_path,
            )
        if process.poll() is not None:
            raise SystemExit(_fail("file ingress helper exited during startup"))
        _time.sleep(0.1)
    process.kill()
    raise SystemExit(_fail("file ingress helper did not become ready in time"))


def _overlay_ingress_env(settings):
    """Return ``settings`` with file-ingress fields resolved from the env.

    File-ingress policy is an environment-domain setting (the MCP child owns
    the helper process), while the agent-wiring and log-level Settings are
    built directly by their own code paths — so the env fields are overlaid
    here on BOTH branches of ``cmd_serve``. Without this, a directly
    constructed Settings kept ``file_ingress_enabled=False`` and the helper
    never spawned even with SERVERFS_FILE_INGRESS_ENABLED=true (measured).
    """
    from dataclasses import replace

    from .config import settings_from_env

    env_settings = settings_from_env()
    if env_settings.file_ingress_enabled == settings.file_ingress_enabled and (
        env_settings.file_ingress_timeout_seconds == settings.file_ingress_timeout_seconds
    ):
        return settings
    return replace(
        settings,
        file_ingress_enabled=env_settings.file_ingress_enabled,
        file_ingress_timeout_seconds=env_settings.file_ingress_timeout_seconds,
        file_ingress_socket=env_settings.file_ingress_socket,
    )


def cmd_serve(args: argparse.Namespace, *, agent_wiring_override=None) -> int:
    """Run the shared MCP tool registration over native stdio."""
    if sys.platform != "darwin":
        return _fail("native macOS serve requires macOS")
    if sys.platform == "darwin":
        # v0.13 macOS gate: M-series / native arm64 / macOS 27 / not Rosetta
        # (dev_plan_v0.13.md §2.1). Any other Darwin environment refuses
        # loudly instead of silently executing.
        from .darwin_platform import UNSUPPORTED_CODE, darwin_platform_status

        status = darwin_platform_status()
        if not status.supported:
            return _fail(f"{UNSUPPORTED_CODE}: {status.reason}")
    managed_instance = getattr(args, "macos_managed_instance", None)
    legacy_root = None
    if managed_instance is not None:
        if (
            args.transport != "streamable-http"
            or args.path != "/mcp"
            or getattr(args, "macos_instance", None) is not None
            or getattr(args, "macos_shared_bridge", None) is not None
            or getattr(args, "macos_agent_protocol", None) is not None
            or agent_wiring_override is not None
        ):
            return _fail("managed file-only Core requires its pinned native HTTP launch")
        from .darwin_instance_runtime import load_managed_file_policy
        from .instance_identity import InstanceIdentity

        try:
            candidate = load_managed_file_policy(
                InstanceIdentity(instance_id=managed_instance),
                args.config,
                args.port,
                runtime_env=dict(os.environ),
            )
        except (ValueError, OSError):
            return _fail("managed file-only Core policy preflight refused")
        workdirs, native_settings = list(candidate.workdirs), candidate.settings
    else:
        if args.transport == "streamable-http" and not getattr(args, "macos_instance", None):
            from .darwin_instance_runtime import legacy_file_launch_root

            try:
                legacy_root = legacy_file_launch_root(args.config, args.port, dict(os.environ))
                if legacy_root is not None and args.path != "/mcp":
                    raise ValueError("legacy named Core requires pinned HTTP path")
            except (ValueError, OSError):
                return _fail("legacy named Core policy preflight refused")
        workdirs, native_settings = _load(args.config)
    if agent_wiring_override is not None:
        return _fail("native Bridge v2 Core owner wiring is invalid")
    named_instance = getattr(args, "macos_instance", None)
    shared_bridge = getattr(args, "macos_shared_bridge", None)
    owned_agent_protocol = getattr(args, "macos_agent_protocol", None)
    if shared_bridge is not None and not named_instance:
        return _fail("--macos-shared-bridge requires explicit --macos-instance")
    if shared_bridge == "":
        return _fail("--macos-shared-bridge must be non-empty")
    if owned_agent_protocol is not None and (not named_instance or shared_bridge is not None):
        return _fail("--macos-agent-protocol v2 requires an explicitly named owned Core")
    shared_wiring = None
    owned_wiring: tuple[str, Path] | None = None
    owned_v2_wiring: tuple[object, Path, Path] | None = None
    owned_revision = None
    shared_capture = None
    managed_admission_check = None
    if named_instance and shared_bridge:
        if sys.platform != "darwin" or args.transport != "streamable-http":
            return _fail("named shared Bridge requires macOS Streamable HTTP")
        if not native_settings.bridge_required:
            return _fail("named shared Bridge requires an enabled Bridge policy")
        from .darwin_instance_shared_manifest import (
            DarwinSharedManifestError,
            resolve_shared_core_manifest,
        )
        from .darwin_shared_core_bootstrap import SharedCoreBootstrapError
        from .instance_identity import InstanceIdentity, InstanceIdentityError

        try:
            identity = InstanceIdentity(
                instance_id=named_instance,
                bridge_mode="shared",
                bridge_id=shared_bridge,
            )
            workdir_alias, trusted_socket = resolve_shared_core_manifest(
                identity, args.config, args.port
            )
            from .darwin_instances import instance_service_home
            from .darwin_shared_agent_factory import prepare_shared_agent_adapter
            from .darwin_shared_mutation_lease import prepare_shared_mutation_lease

            shared_root = instance_service_home(identity)
            if args.config.resolve() == shared_root / "serverfs.toml":
                from .darwin_managed_shared_core import capture_managed_shared_core
                from .darwin_owned_v2_bootstrap import _read_private_json
                from .managed_activation import require_activation

                shared_manifest = _read_private_json(
                    shared_root / "services.json", max_bytes=1_048_576
                )
                if shared_manifest.get("core", {}).get("policy_mode") == "managed-shared":
                    if args.path != "/mcp":
                        raise ValueError("managed Shared Core launch differs")
                    shared_capture = capture_managed_shared_core(
                        identity, shared_manifest, shared_root, allow_coordinated=True
                    )
                    if (
                        tuple(workdirs) != shared_capture.candidate.workdirs
                        or native_settings != shared_capture.candidate.settings
                    ):
                        raise ValueError("managed Shared Core policy changed")
                    require_activation(shared_root, shared_capture.revision)
                    workdirs = list(shared_capture.candidate.workdirs)
                    native_settings = shared_capture.candidate.settings

            client = asyncio.run(
                prepare_shared_agent_adapter(identity, Path(args.config), trusted_socket)
            )
            bound = (
                set(getattr(client, "_adapters", {}))
                if isinstance(workdir_alias, tuple)
                else {getattr(client, "_workdir_alias", None)}
            )
            expected = set(workdir_alias) if isinstance(workdir_alias, tuple) else {workdir_alias}
            if bound != expected:
                raise SharedCoreBootstrapError("shared Bridge grant mismatch")
            shared_lease = prepare_shared_mutation_lease(identity, trusted_socket, client)
            shared_wiring = (client, shared_lease)
        except (
            DarwinSharedManifestError,
            SharedCoreBootstrapError,
            InstanceIdentityError,
            OSError,
            ValueError,
        ):
            return _fail("named shared Bridge verification failed")
    elif named_instance and owned_agent_protocol == "v2":
        if sys.platform != "darwin" or args.transport != "streamable-http":
            return _fail("named owned Bridge v2 requires macOS Streamable HTTP")
        if not native_settings.bridge_required:
            return _fail("named owned Bridge v2 requires an enabled Agent policy")
        from .darwin_instance_bridge_identity import named_owned_bridge_resources
        from .darwin_instances import instance_service_home
        from .darwin_owned_v2_agent_factory import (
            DarwinOwnedV2AgentFactoryError,
            prepare_owned_v2_agent_adapter,
        )
        from .instance_identity import InstanceIdentity, InstanceIdentityError

        try:
            identity = InstanceIdentity(
                instance_id=named_instance,
                bridge_mode="owned",
                bridge_id=named_instance,
            )
            adapter = asyncio.run(
                prepare_owned_v2_agent_adapter(
                    identity, args.config, expected_policy=(workdirs, native_settings)
                )
            )
            resources = named_owned_bridge_resources(identity)
            owned_revision = getattr(adapter, "managed_core_revision", None)
            if owned_revision is not None and (
                args.port != adapter.managed_core_port or args.path != "/mcp"
            ):
                raise ValueError("managed owned Core launch differs from installation")
            owned_v2_wiring = (
                adapter,
                resources.socket_path,
                instance_service_home(identity) / "data" / "agent-bridge" / "locks",
            )
        except (DarwinOwnedV2AgentFactoryError, InstanceIdentityError, OSError, ValueError):
            return _fail("named owned signed-v2 Bridge verification failed")
    elif named_instance:
        if sys.platform != "darwin" or args.transport != "streamable-http":
            return _fail("named owned Core requires macOS Streamable HTTP")
        if not native_settings.bridge_required:
            return _fail("named owned Core requires an enabled Bridge policy")
        from .darwin_instance_owned_binding import (
            DarwinOwnedBindingError,
            resolve_owned_v1_startup,
        )
        from .instance_identity import InstanceIdentity, InstanceIdentityError

        try:
            identity = InstanceIdentity(
                instance_id=named_instance,
                bridge_mode="owned",
                bridge_id=named_instance,
            )
            socket_path, lock_dir, v1_admission = resolve_owned_v1_startup(
                identity,
                args.config,
                args.port,
                expected_policy=(workdirs, native_settings),
            )
            owned_wiring = (socket_path, lock_dir)
            if v1_admission is not None:
                if args.path != "/mcp":
                    raise DarwinOwnedBindingError("managed v1 Core requires /mcp")
                owned_revision = v1_admission.revision
                managed_admission_check = v1_admission.check
        except (DarwinOwnedBindingError, InstanceIdentityError) as exc:
            return _fail(f"named Core Bridge binding refused: {exc}")
    elif sys.platform == "darwin":
        if os.environ.get("SERVERFS_MACOS_INSTANCE_ID"):
            return _fail("named Core identity present without an explicit --macos-instance")
        if native_settings.bridge_required:
            from .darwin_bridge_policy import DarwinBridgePolicyError, policy_is_synced

            try:
                synced = policy_is_synced(workdirs, native_settings)
            except DarwinBridgePolicyError as exc:
                return _fail(f"Agent Bridge policy check failed: {exc}")
            if not synced:
                return _fail(
                    "Agent Bridge policy is stale relative to serverfs.toml; run "
                    "'serverfs agent-bridge restart --config <serverfs.toml>' before starting serve"
                )
    from .config import Settings
    from .main import create_server
    from .workdirs import WorkdirRegistry

    if shared_wiring is not None:
        client, shared_lease = shared_wiring
        settings = Settings(
            log_level=native_settings.log_level,
            agent_bridge_enabled=True,
            agent_bridge_socket=str(trusted_socket),
            agent_lock_dir=str(shared_lease.lock_dir) if shared_lease.lock_dir else "",
            shared_mutation_lease=shared_lease.hold,
        )
    elif owned_v2_wiring is not None:
        client, socket_path, lock_dir = owned_v2_wiring
        settings = Settings(
            log_level=native_settings.log_level,
            agent_bridge_enabled=True,
            agent_bridge_socket=str(socket_path),
            agent_lock_dir=str(lock_dir),
        )
    else:
        agent_wiring = _native_agent_settings(native_settings, owned_wiring=owned_wiring)
        if agent_wiring is None:
            settings = Settings(log_level=native_settings.log_level)
            client = None
        else:
            settings, client = agent_wiring
    if args.transport == "streamable-http":
        from dataclasses import replace

        from .config import settings_from_env

        try:
            http_settings = settings_from_env(os.environ)
            if not http_settings.http_api_key and not http_settings.oauth_enabled:
                return _fail("Streamable HTTP requires SERVERFS_HTTP_API_KEY or configured OAuth")
            settings = replace(
                settings,
                http_host="127.0.0.1",
                http_port=args.port,
                http_path=args.path,
                http_allowed_hosts=http_settings.http_allowed_hosts,
                http_allowed_origins=(f"http://127.0.0.1:{args.port}",),
                http_api_key=http_settings.http_api_key,
                oauth_enabled=http_settings.oauth_enabled,
                oauth_resource_url=http_settings.oauth_resource_url,
                oauth_issuer_url=http_settings.oauth_issuer_url,
                oauth_required_scopes=http_settings.oauth_required_scopes,
                oauth_introspection_url=http_settings.oauth_introspection_url,
                oauth_introspection_secret=http_settings.oauth_introspection_secret,
                oauth_introspection_timeout_seconds=http_settings.oauth_introspection_timeout_seconds,
            )
        except ValueError as exc:
            return _fail(f"Streamable HTTP configuration error: {exc}")
    if shared_wiring is None and owned_v2_wiring is None:
        settings = _overlay_ingress_env(settings)
    file_ingress_client = None
    if (
        shared_wiring is None
        and owned_v2_wiring is None
        and settings.file_ingress_enabled
        and sys.platform == "darwin"
    ):
        helper = _darwin_ingress_helper(settings)
        if helper is not None:
            file_ingress_client = helper
    from dataclasses import replace

    from .config import agent_apps_enabled_from_env, agent_elicitation_enabled_from_env

    try:
        settings = replace(
            settings,
            agent_apps_enabled=agent_apps_enabled_from_env(
                os.environ, default=native_settings.agent_apps_enabled
            ),
            agent_elicitation_enabled=agent_elicitation_enabled_from_env(
                os.environ, default=native_settings.agent_elicitation_enabled
            ),
        )
    except ValueError as exc:
        return _fail(f"Agent interaction configuration error: {exc}")
    registry = WorkdirRegistry(workdirs)
    jsonlog.set_level(settings.log_level)
    jsonlog.info(
        "native_serve_requested",
        workdirs=len(workdirs),
        read_write_workdirs=sum(1 for w in workdirs if not w.read_only),
        platform=sys.platform,
        agent_bridge_enabled=settings.agent_bridge_enabled,
        file_ingress_enabled=file_ingress_client is not None,
    )
    if args.transport == "streamable-http":
        from .main import run_streamable_http

        try:
            server = create_server(
                settings,
                registry,
                client,
                file_ingress_client,
                **({"managed_shared": True} if shared_capture is not None else {}),
            )
            if managed_instance is not None:
                from .darwin_managed_readiness import publish
                from .managed_activation import require_activation
                from .managed_policy_input import file_core_revision

                revision = file_core_revision(candidate)
                require_activation(args.config.parent, revision)
                publish(args.config.parent, revision)
            elif shared_capture is not None:
                from .darwin_managed_readiness import publish
                from .managed_activation import (
                    owner_generation_revision,
                    require_shared_commit_admission,
                    require_shared_probe_admission,
                )

                if (
                    capture_managed_shared_core(
                        identity, shared_manifest, shared_root, allow_coordinated=True
                    )
                    != shared_capture
                ):
                    raise ValueError("managed Shared Core policy changed")
                require_activation(shared_root, shared_capture.revision)
                owner_revision = owner_generation_revision(
                    shared_capture.binding.managed_generation
                )

                from .http_auth import managed_probe_token

                def managed_admission_check(scope):
                    probe_token = managed_probe_token(scope)
                    if probe_token is not None:
                        require_shared_probe_admission(
                            shared_capture.owner_directory,
                            shared_capture.owner_directory,
                            shared_root,
                            identity.instance_id,
                            owner_revision,
                            shared_capture.revision,
                            probe_token,
                        )
                    else:
                        require_shared_commit_admission(
                            shared_capture.owner_directory,
                            shared_capture.owner_directory,
                            shared_root,
                            identity.instance_id,
                            owner_revision,
                            shared_capture.revision,
                        )

                publish(shared_root, shared_capture.revision)
            elif owned_revision is not None:
                from .darwin_managed_readiness import publish
                from .managed_activation import require_activation

                require_activation(args.config.parent, owned_revision)
                if managed_admission_check is not None:
                    managed_admission_check(None)
                publish(args.config.parent, owned_revision)
            elif legacy_root is not None:
                from .darwin_instance_runtime import require_legacy_file_unfenced

                require_legacy_file_unfenced(legacy_root)

                def managed_admission_check(_scope):
                    require_legacy_file_unfenced(legacy_root)

            run_streamable_http(
                server,
                settings,
                registry,
                managed_admission_check=managed_admission_check,
            )
        except ValueError as exc:
            return _fail(f"Streamable HTTP configuration error: {exc}")
    else:
        server = create_server(settings, registry, client, file_ingress_client)
        server.run("stdio")
    return 0


def cmd_tunnel(args: argparse.Namespace) -> int:
    from .native_tunnel import run_native_tunnel

    api_key = os.environ.get("CONTROL_PLANE_API_KEY", "").strip() or None
    try:
        return run_native_tunnel(
            config_path=args.config,
            env_file=args.env_file,
            tunnel_client=args.tunnel_client,
            tunnel_id=args.tunnel_id,
            api_key_file=args.api_key_file,
            api_key=api_key,
            base_url=args.base_url,
            health_listen_addr=args.health_listen_addr,
        )
    except (OSError, ValueError) as exc:
        return _fail(str(exc))


def cmd_doctor(args: argparse.Namespace) -> int:
    from .doctor import run_doctor

    return run_doctor(
        args.config,
        env_file=args.env_file,
        tunnel_client=args.tunnel_client,
        writer=lambda line: print(line, file=sys.stderr),
    )


def _diagnostics_human(value: dict) -> str:
    lines: list[str] = []

    def visit(item, prefix: str) -> None:
        if isinstance(item, dict):
            for key in sorted(item):
                visit(item[key], f"{prefix}.{key}" if prefix else key)
        elif isinstance(item, list):
            lines.append(f"{prefix}: {json.dumps(item, ensure_ascii=False, separators=(',', ':'))}")
        else:
            lines.append(f"{prefix}: {json.dumps(item, ensure_ascii=False)}")

    visit(value, "")
    return "\n".join(lines)


def cmd_diagnostics(args: argparse.Namespace) -> int:
    from .agent_client import AgentBridgeClient, AgentBridgeUnavailable
    from .native_endpoint import NativeEndpointError, resolve_native_agent_wiring

    if sys.platform.startswith("linux"):
        endpoint = os.environ.get(
            "SERVERFS_AGENT_BRIDGE_SOCKET", "/run/serverfs-agent-bridge/bridge.sock"
        ).strip()
        if not endpoint:
            endpoint = "/run/serverfs-agent-bridge/bridge.sock"
    else:
        try:
            endpoint, _lock_dir = resolve_native_agent_wiring()
        except NativeEndpointError as exc:
            return _fail(f"agent endpoint unavailable: {exc}")
    method = (
        "diagnostics.snapshot" if args.diagnostics_command == "snapshot" else "diagnostics.task"
    )
    params = {} if method.endswith("snapshot") else {"task_id": args.task_id}
    try:
        result = asyncio.run(AgentBridgeClient(Path(endpoint)).call(method, params))
    except AgentBridgeUnavailable:
        result = {"catalog_version": 1, "disposition": "bridge_unavailable"}
    if args.diagnostics_format == "json":
        print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    else:
        print(_diagnostics_human(result))
    return 1 if result.get("disposition") == "bridge_unavailable" else 0


def cmd_bootstrap(args: argparse.Namespace) -> int:
    from .tunnel_bootstrap import (
        TESTED_TUNNEL_CLIENT_VERSION,
        BootstrapError,
        bootstrap_native_wheel,
        bootstrap_tunnel_client,
    )

    try:
        if args.bootstrap_target == "cloudflare-client":
            from .cloudflare_bootstrap import (
                VERSION,
                CloudflareBootstrapError,
                bootstrap_cloudflare_client,
            )

            try:
                path = bootstrap_cloudflare_client(artifact=args.artifact)
            except CloudflareBootstrapError as exc:
                return _fail(f"bootstrap failed: {exc}")
            sys.stderr.write(f"cloudflared {VERSION} installed: {path.resolve()}\n")
            return 0
        if args.bootstrap_target == "tunnel-client":
            if sys.platform == "darwin":
                # v0.13 ships and accepts only the darwin-arm64 official
                # asset; refuse anything else before downloading (C3).
                from .darwin_platform import UNSUPPORTED_CODE, darwin_platform_status

                status = darwin_platform_status()
                if not status.supported:
                    return _fail(
                        f"{UNSUPPORTED_CODE}: tunnel-client bootstrap requires native arm64 "
                        f"macOS 27 ({status.reason})"
                    )
            path = bootstrap_tunnel_client(
                force=args.force,
                version=args.version or TESTED_TUNNEL_CLIENT_VERSION,
                pinned_manifest_sha256=args.manifest_sha256,
            )
            sys.stderr.write(f"tunnel-client installed: {path}\n")
            return 0
        if args.bootstrap_target == "native-wheel":
            if sys.platform == "darwin":
                # C4: the native wheel stays Windows-only; macOS needs no
                # compiled kernel package, so refuse clearly instead of
                # creating a dummy artifact.
                return _fail(
                    "native-wheel is not required on macOS: the Darwin backend is pure "
                    "Python over POSIX/Darwin primitives (no native package exists for v0.13)"
                )
            path = bootstrap_native_wheel(url=args.url, sha256=args.sha256)
            sys.stderr.write(f"native wheel verified and stored: {path}\n")
            sys.stderr.write(
                "install into the active environment with: "
                f"uv pip install '{path}'  (or: python -m pip install '{path}')\n"
            )
            return 0
    except BootstrapError as exc:
        return _fail(f"bootstrap failed: {exc}")
    return _fail(f"unknown bootstrap target {args.bootstrap_target!r}")


def cmd_agent_bridge(args: argparse.Namespace) -> int:
    import platform as _platform

    if sys.platform != "darwin":
        return _fail("agent-bridge lifecycle management is macOS-only in v0.13")
    if _platform.machine() != "arm64":
        return _fail("the macOS Agent Bridge runs on Apple Silicon only")

    from . import darwin_service
    from .darwin_service import DarwinServiceError

    command = args.agent_command
    if command == "install":
        return _fail(
            "v0.13.2 no longer installs a standalone ~/Library/LaunchAgents plist; use "
            "'serverfs service install --config <serverfs.toml> --env-file <.env>'"
        )
    if command == "configure":
        from .darwin_bridge_policy import DarwinBridgePolicyError, configure_policy

        workdirs, native_settings = _load(args.config)
        if not native_settings.bridge_required:
            return _fail("the native configuration does not require the Agent Bridge")
        try:
            configure_policy(workdirs, native_settings, env_file=args.env_file)
        except DarwinBridgePolicyError as exc:
            return _fail(f"Agent Bridge configuration failed: {exc}")
        sys.stderr.write("Agent Bridge private configuration published\n")
        return 0
    if command == "sync":
        from .darwin_bridge_policy import DarwinBridgePolicyError, sync_policy

        workdirs, native_settings = _load(args.config)
        if not native_settings.bridge_required:
            return _fail("the native configuration does not require the Agent Bridge")
        try:
            sync_policy(workdirs, native_settings)
        except DarwinBridgePolicyError as exc:
            return _fail(f"Agent Bridge policy sync failed: {exc}")
        sys.stderr.write("Agent Bridge policy synchronized\n")
        return 0
    try:
        if command == "start":
            darwin_service.register_service(darwin_service.BRIDGE_SERVICE)
            return 0
        if command == "restart":
            if args.env_file is not None and args.config is None:
                return _fail("--env-file requires --config for Agent Bridge restart")
            if args.config is not None:
                from .darwin_bridge_policy import (
                    DarwinBridgePolicyError,
                    configure_policy,
                    sync_policy,
                )

                workdirs, native_settings = _load(args.config)
                if not native_settings.bridge_required:
                    return _fail("the native configuration does not require the Agent Bridge")
                try:
                    if args.env_file is None:
                        sync_policy(workdirs, native_settings)
                    else:
                        configure_policy(workdirs, native_settings, env_file=args.env_file)
                except DarwinBridgePolicyError as exc:
                    return _fail(f"Agent Bridge policy sync failed: {exc}")
            if bool(getattr(args, "_handover_child", False)):
                _register_handover_finalizer(darwin_service)
                try:
                    darwin_service.restart_service(darwin_service.BRIDGE_SERVICE)
                except DarwinServiceError as exc:
                    darwin_service.write_handover_result(ok=False, detail=str(exc), complete=False)
                    raise
                darwin_service.write_handover_result(
                    ok=True, detail="agent-bridge restarted", complete=False
                )
            else:
                darwin_service.schedule_handover("bridge-restart")
                sys.stderr.write(
                    "controlled macOS Agent Bridge restart hand-over scheduled via launchd\n"
                )
            return 0
        if command == "stop":
            darwin_service.unregister_service(darwin_service.BRIDGE_SERVICE)
            return 0
        if command == "status":
            service_status = darwin_service.status()
            states = service_status.get("services", {})
            processes = service_status.get("processes", {})
            sys.stderr.write(f"state: {states.get(darwin_service.BRIDGE_SERVICE, 'unknown')}\n")
            if isinstance(processes, dict):
                bridge = processes.get(darwin_service.BRIDGE_SERVICE, {})
                if isinstance(bridge, dict):
                    sys.stderr.write(f"pid: {bridge.get('pid') or ''}\n")
            return 0
        if command == "uninstall":
            darwin_service.unregister_service(darwin_service.BRIDGE_SERVICE)
            sys.stderr.write("Agent Bridge service unregistered\n")
            return 0
    except DarwinServiceError as exc:
        return _fail(str(exc))
    return _fail(f"unknown agent-bridge command {command!r}")


def cmd_service(args: argparse.Namespace) -> int:
    if sys.platform != "darwin":
        return _fail("persistent macOS service management requires macOS")
    command = args.service_command
    if command == "openai":
        if sys.platform != "darwin":
            return _fail("independent OpenAI HTTP Connector staging currently requires macOS")
        from . import darwin_service
        from .darwin_service import DarwinServiceError

        try:
            if args.openai_command == "stage":
                result = darwin_service.stage_openai_http_connector(
                    args.config,
                    args.tunnel_client,
                    args.tunnel_id,
                    args.control_plane_key_file,
                    args.core_bearer_file,
                )
                sys.stderr.write(json.dumps(result, sort_keys=True) + "\n")
            elif args.openai_command == "unstage":
                darwin_service.unstage_openai_http_connector()
                sys.stderr.write("independent OpenAI HTTP connector staging removed\n")
            return 0
        except DarwinServiceError as exc:
            return _fail(str(exc))
    if command == "core":
        if sys.platform != "darwin":
            return _fail("independent Core staging currently requires macOS")
        from . import darwin_service
        from .darwin_service import DarwinServiceError

        try:
            if args.core_command == "stage":
                result = darwin_service.stage_core_service(
                    args.config, args.env_file, args.http_port, args.hostname
                )
                sys.stderr.write(json.dumps(result, sort_keys=True) + "\n")
            elif args.core_command == "status":
                sys.stderr.write(json.dumps(darwin_service.core_status(), sort_keys=True) + "\n")
            elif args.core_command == "unstage":
                darwin_service.unstage_core_service()
                sys.stderr.write("independent Core staging removed\n")
            return 0
        except DarwinServiceError as exc:
            return _fail(str(exc))
    if command == "cloudflare-parallel":
        return _fail("parallel Cloudflare service lifecycle requires Windows")
    if command == "cloudflare":
        if args.cloudflare_command in {"stage", "unstage"} and sys.platform != "darwin":
            return _fail("independent Cloudflare Connector staging currently requires macOS")
        if sys.platform != "darwin":
            return _fail("Cloudflare service lifecycle requires macOS or Windows")
        from . import darwin_service
        from .darwin_service import DarwinServiceError

        try:
            action = args.cloudflare_command
            if action == "stage":
                states = darwin_service.stage_cloudflare_connector(
                    args.config, args.cloudflared, args.token_file, args.hostname
                )
                sys.stderr.write(json.dumps(states, sort_keys=True) + "\n")
            elif action == "unstage":
                darwin_service.unstage_cloudflare_connector()
                sys.stderr.write("independent Cloudflare connector staging removed\n")
            elif action == "install":
                states = darwin_service.install_cloudflare_service(
                    args.config,
                    args.cloudflared,
                    args.token_file,
                    args.env_file,
                    args.http_port,
                    args.hostname,
                )
                sys.stderr.write(json.dumps(states, sort_keys=True) + "\n")
            elif action == "status":
                sys.stderr.write(
                    json.dumps(darwin_service.cloudflare_status(), sort_keys=True) + "\n"
                )
            elif action == "start":
                sys.stderr.write(
                    json.dumps(darwin_service.cloudflare_start(), sort_keys=True) + "\n"
                )
            elif action == "stop":
                sys.stderr.write(
                    json.dumps(darwin_service.cloudflare_stop(), sort_keys=True) + "\n"
                )
            elif action == "restart":
                sys.stderr.write(
                    json.dumps(darwin_service.cloudflare_restart(), sort_keys=True) + "\n"
                )
            elif action == "uninstall":
                darwin_service.cloudflare_uninstall()
                sys.stderr.write("Cloudflare service pair uninstalled\n")
            return 0
        except DarwinServiceError as exc:
            return _fail(str(exc))
    if sys.platform != "darwin":
        return _fail("persistent service management is supported on macOS and Windows only")

    from . import darwin_service
    from .darwin_service import DarwinServiceError

    try:
        if command == "install":
            config_path = args.config.resolve()
            env_file = args.env_file
            if env_file is None:
                candidate = config_path.parent / ".env"
                env_file = candidate if candidate.is_file() else None
            if env_file is None:
                return _fail("service install requires --env-file or a sibling .env")
            env_file = env_file.resolve()
            handover_child = bool(getattr(args, "_handover_child", False))
            if handover_child:
                _register_handover_finalizer(darwin_service)
            expected_roots: list[int] | None = None
            if handover_child:
                raw_roots = (getattr(args, "_handover_roots", None) or "").strip()
                try:
                    expected_roots = sorted(
                        {int(value) for value in raw_roots.split(",") if value.strip()}
                    )
                except ValueError:
                    darwin_service.write_handover_result(
                        ok=False, detail="invalid frozen Tunnel root PID list", complete=False
                    )
                    return _fail("invalid frozen Tunnel root PID list")
                if any(pid <= 0 for pid in expected_roots):
                    darwin_service.write_handover_result(
                        ok=False, detail="invalid frozen Tunnel root PID list", complete=False
                    )
                    return _fail("invalid frozen Tunnel root PID list")
            else:
                unmanaged_roots = darwin_service.find_unmanaged_tunnel_roots()
                legacy_bridge = darwin_service.legacy_bridge_plist_path().is_file()
                if unmanaged_roots or legacy_bridge:
                    darwin_service.schedule_handover_install(config_path, env_file, unmanaged_roots)
                    sys.stderr.write(
                        "controlled v0.13.2 lifecycle hand-over scheduled via launchd\n"
                    )
                    return 0

            workdirs, native_settings = _load(config_path)
            if native_settings.bridge_required:
                from .darwin_bridge_policy import DarwinBridgePolicyError, configure_policy

                try:
                    configure_policy(workdirs, native_settings, env_file=env_file)
                except DarwinBridgePolicyError as exc:
                    if handover_child:
                        darwin_service.write_handover_result(
                            ok=False, detail=str(exc), complete=False
                        )
                    return _fail(f"Agent Bridge configuration failed: {exc}")
            states = darwin_service.install(
                config_path,
                env_file,
                bridge_enabled=native_settings.bridge_required,
                expected_unmanaged_roots=expected_roots,
            )
            for service, state in sorted(states.items()):
                sys.stderr.write(f"{service}: {state}\n")
            if handover_child:
                darwin_service.write_handover_result(ok=True, detail="installed", complete=False)
            return 0
        if command == "status":
            snapshot = darwin_service.status()
            status_format = getattr(args, "status_format", "native")
            if status_format == "native":
                sys.stderr.write(json.dumps(snapshot, sort_keys=True) + "\n")
            else:
                from .service_observability import (
                    darwin_common_projection,
                    render_common_human,
                    render_common_json,
                )

                observation, policy = darwin_common_projection(snapshot)
                renderer = (
                    render_common_json if status_format == "common-json" else render_common_human
                )
                sys.stderr.write(renderer(observation, policy))
            return 0
        component = getattr(args, "component", None)
        if component is not None:
            if component == "tunnel":
                operation = {
                    "start": darwin_service.register_service,
                    "stop": darwin_service.unregister_service,
                    "restart": darwin_service.restart_service,
                }[command]
                states = operation(darwin_service.TUNNEL_SERVICE)
            elif component == "cloudflare":
                operation = {
                    "start": darwin_service.cloudflare_connector_start,
                    "stop": darwin_service.cloudflare_connector_stop,
                    "restart": darwin_service.cloudflare_connector_restart,
                }[command]
                states = operation()
            else:
                operation = {
                    "start": darwin_service.core_start,
                    "stop": darwin_service.core_stop,
                    "restart": darwin_service.core_restart,
                }[command]
                states = operation()
            for service, state in sorted(states.items()):
                sys.stderr.write(f"{service}: {state}\n")
            return 0
        if command == "start":
            states = darwin_service.start()
            for service, state in sorted(states.items()):
                sys.stderr.write(f"{service}: {state}\n")
            return 0
        if command == "restart":
            handover_child = bool(getattr(args, "_handover_child", False))
            if handover_child:
                _register_handover_finalizer(darwin_service)
            if not handover_child:
                manifest = darwin_service._load_manifest_document()
                if darwin_service.BRIDGE_SERVICE in manifest["services"]:
                    darwin_service.schedule_handover("restart")
                    sys.stderr.write("controlled macOS restart hand-over scheduled via launchd\n")
                    return 0
            try:
                states = darwin_service.restart()
            except DarwinServiceError as exc:
                if handover_child:
                    darwin_service.write_handover_result(ok=False, detail=str(exc), complete=False)
                raise
            for service, state in sorted(states.items()):
                sys.stderr.write(f"{service}: {state}\n")
            if handover_child:
                darwin_service.write_handover_result(ok=True, detail="restarted", complete=False)
            return 0
        if command == "_handover-cleanup":
            time.sleep(1)
            darwin_service.cleanup_handover_job()
            return 0
        if command == "stop":
            states = darwin_service.stop()
            for service, state in sorted(states.items()):
                sys.stderr.write(f"{service}: {state}\n")
            return 0
        if command == "uninstall":
            darwin_service.uninstall()
            sys.stderr.write("persistent services uninstalled\n")
            return 0
        if command == "open-settings":
            darwin_service.open_settings()
            return 0
    except DarwinServiceError as exc:
        if command == "install" and bool(getattr(args, "_handover_child", False)):
            try:
                darwin_service.write_handover_result(ok=False, detail=str(exc), complete=False)
            except DarwinServiceError:
                pass
        if command == "restart" and bool(getattr(args, "_handover_child", False)):
            try:
                darwin_service.write_handover_result(ok=False, detail=str(exc), complete=False)
            except DarwinServiceError:
                pass
        return _fail(str(exc))
    return _fail(f"unknown service command {command!r}")


def main(argv: list[str] | None = None, *, agent_wiring_override=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "migrate-v0270":
        from .darwin_file_core_migration import migrate_file_only

        if args.publish_core_selectors and not args.owned_bridge:
            return _fail("Core selector publication requires an Owned Bridge migration")
        try:
            if args.owned_bridge:
                from .darwin_managed_lifecycle import run_legacy_owned_worker

                result = run_legacy_owned_worker(
                    args.instance, publish_selector=args.publish_core_selectors
                )
            else:
                result = migrate_file_only(args.instance)
        except Exception:
            return _fail("legacy migration refused")
        print(json.dumps(result, sort_keys=True))
        return 0
    if args.command == "owner":
        from .darwin_shared_owner_operator import restart_shared_owner
        from .managed_operator import _error

        operation = args.owner_command
        result = {
            "schema_version": 1,
            "target_kind": "bridge",
            "target_id": args.bridge_id,
            "operation": operation,
            "outcome": "refused",
            "configuration_state": "unknown",
            "configured_revision": None,
            "effective_revision": None,
            "affected_components": [],
            "components": [],
            "reason_code": None,
        }
        try:
            observed = restart_shared_owner(args.bridge_id, operation=operation)
            changed = observed["configuration_changed"]
            revision = observed["effective_revision"]
            owner = {"kind": "bridge", "id": args.bridge_id}
            cores = [{"kind": "core", "id": i} for i in observed["cores"]]
            code = 5 if operation == "restart" and changed else 0
            result.update(
                outcome="refused" if code else "ok",
                configuration_state="pending" if changed else "applied",
                configured_revision=None if changed else revision,
                effective_revision=revision,
                affected_components=[owner, *cores] if operation != "status" else [],
                components=[
                    {**owner, "state": "ready", "effective_revision": revision},
                    *(
                        {
                            **core,
                            "state": "ready",
                            "effective_revision": observed["core_revisions"][core["id"]],
                        }
                        for core in cores
                    ),
                ],
                reason_code="CONFIG_CHANGED" if code else None,
                cores=observed["cores"],
                owner_restarted=observed["owner_restarted"],
                configuration_changed=changed,
            )
        except Exception as exc:  # noqa: BLE001 - redact native and worker details
            code, reason = _error(exc)
            result.update(
                outcome="failed" if code == 4 else "refused",
                configuration_state=(
                    "failed" if code == 4 else "pending" if code == 5 else "unknown"
                ),
                reason_code=reason,
            )
        print(json.dumps(result, sort_keys=True))
        return code
    if args.command == "instance":
        from .instance_operator import main as instance_main

        return instance_main([args.instance_command, "--instance", args.instance, "--json"])
    if args.command == "serve":
        return cmd_serve(args, agent_wiring_override=agent_wiring_override)
    if args.command == "doctor":
        return cmd_doctor(args)
    if args.command == "diagnostics":
        return cmd_diagnostics(args)
    if args.command == "tunnel":
        return cmd_tunnel(args)
    if args.command == "bootstrap":
        return cmd_bootstrap(args)
    if args.command == "agent-bridge":
        return cmd_agent_bridge(args)
    if args.command == "service":
        return cmd_service(args)
    parser.error(f"unknown command {args.command!r}")


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
