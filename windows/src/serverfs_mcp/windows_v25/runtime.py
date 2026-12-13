"""Four separate Task Scheduler entrypoints, with no coupled Windows owner.

Core uses the existing cross-platform ServerFS MCP HTTP engine.
Bridge uses cross-platform Agent IPC/lease and Win32 named Job primitives.
Each ingress runs only its own transport process in an anonymous Job.
No component invokes an old W2 Core/Bridge/Connector lifecycle controller.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time
from pathlib import Path

from serverfs_mcp.instance_identity import DEFAULT_INSTANCE_ID, InstanceIdentityError, valid_id

from . import storage
from .spec import COMPONENTS, Manifest


class RuntimeErrorV25(Exception):
    """Fixed non-secret current-user runtime failure."""


_ENV = frozenset(
    {
        "SYSTEMROOT",
        "WINDIR",
        "PATH",
        "PATHEXT",
        "COMSPEC",
        "TEMP",
        "TMP",
        "APPDATA",
        "LOCALAPPDATA",
        "USERPROFILE",
        "PROGRAMDATA",
    }
)
_HTTP_KEYS = frozenset(
    {
        "SERVERFS_HTTP_API_KEY",
        "SERVERFS_HTTP_ALLOWED_HOSTS",
        "SERVERFS_OAUTH_ENABLED",
        "SERVERFS_OAUTH_RESOURCE_URL",
        "SERVERFS_OAUTH_ISSUER_URL",
        "SERVERFS_OAUTH_REQUIRED_SCOPES",
        "SERVERFS_OAUTH_INTROSPECTION_URL",
        "SERVERFS_OAUTH_INTROSPECTION_SECRET",
        "SERVERFS_OAUTH_INTROSPECTION_TIMEOUT_SECONDS",
        "SERVERFS_OTEL_METRICS_ENABLED",
    }
)


def _verified_owner(
    component: str,
    instance_id: str = DEFAULT_INSTANCE_ID,
    connector_id: str | None = None,
) -> Manifest:
    if sys.platform != "win32" or os.name != "nt":
        raise RuntimeErrorV25("native Windows component required")
    if component not in COMPONENTS or not sys.flags.isolated or not sys.dont_write_bytecode:
        raise RuntimeErrorV25("component process startup identity is invalid")
    try:
        valid_id(instance_id)
        if connector_id is not None:
            if component not in ("cloudflare", "openai") or instance_id == DEFAULT_INSTANCE_ID:
                raise RuntimeErrorV25("Connector process identity is invalid")
            valid_id(connector_id)
    except InstanceIdentityError as exc:
        raise RuntimeErrorV25("instance process startup identity is invalid") from exc
    manifest = (
        storage.load(component, instance_id, connector_id)
        if connector_id is not None
        else storage.load(component, instance_id)
        if instance_id != DEFAULT_INSTANCE_ID
        else storage.load(component)
    )
    expected = (
        storage.pinned_pythonw(component)
        if instance_id == DEFAULT_INSTANCE_ID
        else storage.pinned_pythonw(component, instance_id)
    )
    if os.path.normcase(str(Path(sys.executable).resolve(strict=True))) != os.path.normcase(
        str(expected.resolve(strict=True))
    ) or os.path.normcase(str(Path(sys.prefix).resolve(strict=True))) != os.path.normcase(
        str(expected.parent.parent.resolve(strict=True))
    ):
        raise RuntimeErrorV25("component does not run from its registered private venv")
    storage.check_private(expected, directory=False, sid=manifest.sid)
    return manifest


def _roots(config: Path) -> tuple[Path, list[Path]]:
    from serverfs_mcp.native_config import load_native_config
    from serverfs_mcp.windows_cloudflare_security import _no_reparse_components

    try:
        _no_reparse_components(config)
        source = config.resolve(strict=True)
        if not source.is_file() or source.suffix.casefold() != ".toml":
            raise ValueError("Core config must be a TOML file")
        workdirs, _settings = load_native_config(source)
        if not workdirs:
            raise ValueError("Core workdir policy is empty")
        roots = []
        for item in workdirs:
            _no_reparse_components(item.root)
            roots.append(item.root.resolve(strict=True))
        return source, roots
    except Exception as exc:  # noqa: BLE001 - no config/host paths in error
        raise RuntimeErrorV25("native workdir policy is invalid") from exc


def _private_input(path: Path, roots: list[Path], sid: str) -> Path:
    from serverfs_mcp.windows_cloudflare_security import validate_private_file

    checkout = Path(__file__).resolve().parents[3]
    try:
        return validate_private_file(
            path, checkout_root=checkout, workdir_roots=roots, user_sid=sid
        )
    except Exception as exc:  # noqa: BLE001 - no secret paths
        raise RuntimeErrorV25("component private input cannot be verified") from exc


def _managed_core_candidate(manifest: Manifest, *, owned_binding=False, connector=None):
    """Capture the pinned private policy and native roots once for startup.

    The owned-binding opt-in is internal and used only after the named
    Core's generation-bound Bridge binding was independently verified.
    """
    from serverfs_mcp.managed_policy_input import capture_candidate
    from serverfs_mcp.native_config import NativeConfigError

    if (
        manifest.component != "core"
        or manifest.instance_id == DEFAULT_INSTANCE_ID
        or (not owned_binding and manifest.settings.get("policy_mode") != "managed-file-only")
        or (owned_binding and manifest.settings.get("policy_mode") == "managed-file-only")
    ):
        raise RuntimeErrorV25("managed policy requires its named Core topology")
    directory = storage.home("core", manifest.instance_id)
    if Path(str(manifest.settings["config"])) != directory / "serverfs.toml":
        raise RuntimeErrorV25("managed Core config must use its pinned private entry")
    protected = {storage.root(), Path(__file__).resolve().parents[3]}
    protected.add(Path(str(manifest.settings["auth_file"])).parent)
    # Also protect external inputs of every installed peer, not just this Core.
    for component in COMPONENTS:
        peers = storage.component_inventory(component)
        if connector is not None and connector.component == component:
            peers = (*peers, connector)
        for peer in peers:
            if (
                not owned_binding
                and peer.instance_id == manifest.instance_id
                and component == "bridge"
            ):
                raise RuntimeErrorV25("managed file-only Core cannot own a Bridge")
            for key, value in peer.settings.items():
                if key in {
                    "config",
                    "auth_file",
                    "bridge_python",
                    "cloudflared",
                    "token_file",
                    "tunnel_client",
                    "control_plane_key_file",
                    "core_auth_header_file",
                }:
                    protected.add(Path(str(value)).parent)
    try:
        candidate = capture_candidate(
            directory, protected_directories=tuple(sorted(protected)), sid=manifest.sid
        )
    except NativeConfigError:
        raise RuntimeErrorV25("managed Core policy is invalid") from None
    if candidate.settings.bridge_required != owned_binding:
        raise RuntimeErrorV25("managed Core policy and installed Bridge scope differ")
    return candidate


def _core_configuration(manifest: Manifest, *, candidate=None) -> tuple[Path, dict[str, str]]:
    from serverfs_mcp.config import settings_from_env
    from serverfs_mcp.otel_metrics import METRICS_ENABLED_ENV
    from serverfs_mcp.windows_service import _read_env_file

    options = manifest.settings
    if candidate is not None or options.get("policy_mode") in {
        "managed-file-only",
        "managed-owned",
        "managed-shared",
    }:
        if candidate is None:
            candidate = _managed_core_candidate(
                manifest,
                owned_binding=options.get("policy_mode") in {"managed-owned", "managed-shared"},
            )
        config = Path(str(options["config"]))
        roots = [item.root for item in candidate.workdirs]
    else:
        config, roots = _roots(Path(str(options["config"])))
    auth_file = _private_input(Path(str(options["auth_file"])), roots, manifest.sid)
    try:
        values = _read_env_file(auth_file)
        if set(values) - _HTTP_KEYS:
            raise ValueError("unsupported HTTP authentication fields")
        hostname = options["hostname"]
        port = options["port"]
        hosts = values.get("SERVERFS_HTTP_ALLOWED_HOSTS", "").split(",")
        if (
            type(hostname) is not str
            or type(port) is not int
            or len(hosts) != 2
            or set(hosts) != {hostname, f"127.0.0.1:{port}"}
        ):
            raise ValueError("Core HTTP Host policy differs from ingress identity")
        parsed = settings_from_env(values)
        if bool(parsed.http_api_key) == bool(parsed.oauth_enabled):
            raise ValueError("exactly one HTTP authorization mode is required")
        if parsed.oauth_enabled and not parsed.oauth_introspection_secret:
            raise ValueError("OAuth introspection secret is absent")
        if METRICS_ENABLED_ENV in values:
            values[METRICS_ENABLED_ENV] = (
                "true"
                if values[METRICS_ENABLED_ENV].strip().lower() in {"1", "true", "yes", "on"}
                else "false"
            )
        return config, values
    except (OSError, ValueError, TypeError) as exc:
        raise RuntimeErrorV25("Core HTTP policy cannot be validated") from exc


def _require_managed_core_peer_ready(manifest: Manifest, binding, wiring) -> None:
    """A managed Core may publish readiness only for an admitted signed peer."""
    if binding.managed_generation is None:
        return
    import hashlib

    from serverfs_mcp.managed_activation import require_activation

    if (
        binding.bridge_mode not in {"owned", "shared"}
        or (binding.bridge_mode == "owned" and binding.bridge_id != manifest.instance_id)
        or (binding.bridge_mode == "shared" and binding.bridge_id == manifest.instance_id)
    ):
        raise RuntimeErrorV25("managed Core Bridge topology differs")
    directory = storage.home("bridge", binding.bridge_id) / "state"
    revision = hashlib.sha256(
        b"serverfs-owner-generation-v1\0" + bytes.fromhex(binding.managed_generation)
    ).hexdigest()
    admitted = require_activation(directory, revision, sid=manifest.sid)
    probe_token = None
    if binding.bridge_mode == "shared":
        marker_path = directory / "shared-commit.json"
        try:
            marker_path.lstat()
        except FileNotFoundError:
            pass
        else:
            from serverfs_mcp.managed_activation import (
                read_shared_commit,
                read_shared_probe_token,
            )

            try:
                marker = read_shared_commit(directory, sid=manifest.sid)
                if marker.phase == "pending":
                    _, probe_token = read_shared_probe_token(directory, sid=manifest.sid)
            except (OSError, ValueError):
                raise RuntimeErrorV25("managed Core signed Bridge readiness refused") from None
    _, client = wiring

    async def probe():
        async with asyncio.timeout(15):
            for alias, _ in binding.policy_revisions:
                params = {"workdir": alias}
                if probe_token is not None:
                    params["managed_probe_token"] = probe_token
                if await client.call("bridge.ping", params) != {"status": "ok"}:
                    raise RuntimeErrorV25("managed Core signed Bridge readiness refused")

    try:
        asyncio.run(probe())
        if require_activation(directory, revision, sid=manifest.sid) != admitted:
            raise RuntimeErrorV25("managed Core owner activation changed")
    except Exception:  # noqa: BLE001 - redact IPC and provider diagnostics
        raise RuntimeErrorV25("managed Core signed Bridge readiness refused") from None


def _assert_managed_owned_candidate(candidate) -> None:
    # New independent writers and overlapping roots require separate
    # host-wide inventory proof, even for an otherwise narrowing update.
    for item in candidate.workdirs:
        if (
            item.agent_mode == "disabled"
            and not item.policy.repo_ops_enabled
            and not item.read_only
        ):
            raise RuntimeErrorV25("managed Core-only writer inventory is unverified")
    for index, chain in enumerate(candidate.root_chains):
        for other in candidate.root_chains[index + 1 :]:
            if chain[-1] in other or other[-1] in chain:
                raise RuntimeErrorV25("managed Core workdir roots overlap")


def capture_managed_owned(manifest: Manifest, *, phase="applied", nonexecuting=False):
    """Read-only exact attachment proof from the installed Bridge worker."""
    import hashlib
    import json

    from serverfs_mcp.agent_lifecycle import render_request_from_config
    from serverfs_mcp.managed_activation import ActivationRecord, read_record, require_activation

    from .core_bridge_binding import CoreBridgeBindingError, load_native_core_bridge_binding

    if manifest.settings.get("policy_mode") != "managed-owned":
        raise RuntimeErrorV25("managed Owned Core manifest required")
    candidate = _managed_core_candidate(manifest, owned_binding=True)
    _assert_managed_owned_candidate(candidate)
    _, auth = _core_configuration(manifest, candidate=candidate)
    try:
        binding = load_native_core_bridge_binding(manifest, list(candidate.workdirs))
    except CoreBridgeBindingError:
        raise RuntimeErrorV25("managed owner attachment differs") from None
    if (
        binding.managed_generation is None
        or binding.bridge_mode != "owned"
        or binding.bridge_id != manifest.instance_id
    ):
        raise RuntimeErrorV25("managed Owned Core binding required")
    bridge = storage.load("bridge", manifest.instance_id)
    root = storage.home("bridge", manifest.instance_id)
    worker = storage.root(manifest.instance_id) / "envs/agent-bridge/Scripts/python.exe"
    if Path(bridge.settings["bridge_python"]) != worker:
        raise RuntimeErrorV25("managed Bridge worker identity differs")
    storage.check_private(worker, directory=False, sid=manifest.sid)
    revision = hashlib.sha256(
        b"serverfs-owner-generation-v1\0" + bytes.fromhex(binding.managed_generation)
    ).hexdigest()

    def observe_gate():
        if phase == "blocked":
            observed = read_record(root / "state", sid=manifest.sid)
            if observed != ActivationRecord("blocked", revision, binding.managed_generation):
                raise RuntimeErrorV25("owner is not initially staged")
            return observed
        if phase == "stopped":
            observed = read_record(root / "state", sid=manifest.sid)
            if observed.phase != "stopped" or observed.revision != revision:
                raise RuntimeErrorV25("owner verified stop record differs")
            return observed
        if phase not in {"authorized", "applied"}:
            raise RuntimeErrorV25("invalid owner attachment phase")
        observed = require_activation(root / "state", revision, sid=manifest.sid)
        if observed.phase != phase:
            raise RuntimeErrorV25("managed owner activation phase differs")
        return observed

    gate = observe_gate()
    try:
        proc = subprocess.run(
            [
                str(worker),
                "-I",
                "-B",
                "-m",
                "serverfs_agent_bridge.windows_managed_attachment",
                str(root),
                manifest.instance_id,
                *(["--staged"] if phase == "blocked" else []),
                *(["--stopped"] if phase == "stopped" else []),
                *(["--nonexecuting"] if nonexecuting else []),
            ],
            input=json.dumps(render_request_from_config(candidate.workdirs, candidate.settings)),
            capture_output=True,
            text=True,
            timeout=25,
            cwd=root,
            env={k: v for k, v in os.environ.items() if k.upper() in _ENV},
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            check=False,
        )
        if (
            proc.returncode
            or len(proc.stdout) > 4096
            or json.loads(proc.stdout) != {"generation": binding.managed_generation}
            or storage.load("bridge", manifest.instance_id) != bridge
            or load_native_core_bridge_binding(manifest, list(candidate.workdirs)) != binding
            or observe_gate() != gate
        ):
            raise ValueError
    except Exception:  # noqa: BLE001 - redact private policy and IPC diagnostics
        raise RuntimeErrorV25("managed owner attachment differs") from None
    return candidate, auth, binding, bridge, gate


def capture_managed_shared(
    manifest: Manifest,
    *,
    allow_blocked: bool = False,
    verify_live: bool = True,
    allow_coordinated: bool = False,
):
    """Read-only Shared attachment proof; never changes or controls the owner.

    The Core verifies the exact local workdir projection against the owner's
    private Bridge manifest, then proves the generation-bound grant with a
    live v2 ping. Only the initial blocked provisioning check may skip IPC.
    """
    import hashlib

    from serverfs_mcp.managed_activation import (
        ActivationRecord,
        read_record,
        require_shared_owner_admission,
        require_shared_owner_commit_admission,
        require_shared_topology,
    )
    from serverfs_mcp.managed_policy_input import owned_core_revision

    from .core_bridge_binding import load_native_core_bridge_binding

    if (
        manifest.settings.get("policy_mode") != "managed-shared"
        or (allow_blocked and (verify_live or allow_coordinated))
        or (allow_coordinated and not verify_live)
    ):
        raise RuntimeErrorV25("managed Shared Core manifest required")
    service_file = storage.home("core", manifest.instance_id) / "service.json"
    try:
        service_file.lstat()
    except FileNotFoundError:
        if not allow_blocked:
            raise RuntimeErrorV25("managed Shared Core manifest is not installed") from None
        installed = None
    else:
        try:
            installed = storage.load("core", manifest.instance_id)
        except storage.StorageError:
            raise RuntimeErrorV25("managed Shared Core manifest is unsafe") from None
        if installed != manifest:
            raise RuntimeErrorV25("managed Shared Core manifest changed")
    candidate = _managed_core_candidate(manifest, owned_binding=True)
    _assert_managed_owned_candidate(candidate)
    _, auth = _core_configuration(manifest, candidate=candidate)
    try:
        binding = load_native_core_bridge_binding(manifest, list(candidate.workdirs))
        if (
            binding.bridge_mode != "shared"
            or binding.bridge_id == manifest.instance_id
            or binding.managed_generation is None
        ):
            raise ValueError
        bridge = storage.load("bridge", binding.bridge_id)
        if bridge.sid != manifest.sid:
            raise ValueError
        owner_directory = storage.home("bridge", binding.bridge_id) / "state"
        owner_revision = hashlib.sha256(
            b"serverfs-owner-generation-v1\0" + bytes.fromhex(binding.managed_generation)
        ).hexdigest()
        gate = read_record(owner_directory, sid=manifest.sid)
        core_revision = owned_core_revision(candidate, binding.managed_generation)

        def admission():
            result = require_shared_owner_admission(
                owner_directory,
                owner_revision,
                service_file.parent,
                core_revision,
                sid=manifest.sid,
                allow_coordinated=allow_coordinated,
            )
            if not allow_coordinated:
                topology = require_shared_topology(
                    owner_directory, manifest.instance_id, owner_revision, sid=manifest.sid
                )
                if (
                    require_shared_owner_commit_admission(
                        owner_directory, owner_directory, owner_revision, sid=manifest.sid
                    )
                    != topology
                ):
                    raise ValueError("Shared owner topology changed")
            return result

        if allow_blocked and gate == ActivationRecord(
            "blocked", owner_revision, binding.managed_generation
        ):
            admitted = gate
        else:
            admitted = admission()
            if admitted != gate:
                raise ValueError
        if verify_live:
            _require_managed_core_peer_ready(
                manifest,
                binding,
                binding.build_wiring(log_level=candidate.settings.log_level),
            )
        try:
            service_file.lstat()
        except FileNotFoundError:
            repeated_installation = None
        else:
            repeated_installation = storage.load("core", manifest.instance_id)
        if (
            repeated_installation != installed
            or (installed is None and admitted.phase != "blocked")
            or storage.load("bridge", binding.bridge_id) != bridge
            or load_native_core_bridge_binding(manifest, list(candidate.workdirs)) != binding
            or read_record(owner_directory, sid=manifest.sid) != gate
            or (verify_live and admission() != admitted)
        ):
            raise ValueError
    except Exception:  # noqa: BLE001 - no private binding or owner diagnostics
        raise RuntimeErrorV25("managed Shared attachment differs") from None
    return candidate, auth, binding, bridge, gate


def capture_managed_owned_update(manifest: Manifest, *, observation_only=False):
    """Read-only candidate/installed-owner reconciliation across the worker boundary.

    Never use the edited TOML as evidence of the previous generation.
    This does not authorize a stop, write, or startup.
    """
    import hashlib
    import json
    import re

    from serverfs_mcp.agent_lifecycle import render_request_from_config
    from serverfs_mcp.managed_activation import read_record
    from serverfs_mcp.managed_operator import OperatorRefusal, preview_task_state_refusal

    from .cli import _assert_instance_isolation
    from .core_bridge_binding import load_verified_previous_owned_binding
    from .isolation import assert_core_isolation
    from .legacy_bridge_ownership import assert_legacy_writable_roots_disjoint
    from .named_agent_proxy import load_named_agent_proxy
    from .workdir_ownership import WorkdirClaim

    if (
        manifest.settings.get("policy_mode") != "managed-owned"
        or storage.load("core", manifest.instance_id) != manifest
    ):
        raise RuntimeErrorV25("installed managed Owned Core required")
    candidate = _managed_core_candidate(manifest, owned_binding=True)
    _assert_managed_owned_candidate(candidate)
    _, auth = _core_configuration(manifest, candidate=candidate)
    assert_core_isolation(manifest, storage.core_inventory())
    instance = manifest.instance_id
    bridge = storage.load("bridge", instance)
    root = storage.home("bridge", instance)
    worker = storage.root(instance) / "envs/agent-bridge/Scripts/python.exe"
    if Path(bridge.settings["bridge_python"]) != worker or bridge.sid != manifest.sid:
        raise RuntimeErrorV25("managed Bridge worker identity differs")
    storage.check_private(worker, directory=False, sid=manifest.sid)
    gate = read_record(root / "state", sid=manifest.sid)
    if gate.phase not in {"applied", "stopped"}:
        raise RuntimeErrorV25("installed owner is not available for preflight")
    request = render_request_from_config(candidate.workdirs, candidate.settings)
    # Check the proposed roots rather than the previous Bridge projection.
    proposed = tuple(
        WorkdirClaim(
            instance, str(Path(item["host_path"]).resolve(strict=True)), not item["read_only"]
        )
        for item in request["workdirs"]
    )
    _assert_instance_isolation(bridge, proposed=proposed)
    assert_legacy_writable_roots_disjoint(bridge, proposed=proposed)
    # Reuse native proxy admission before stopping the old service.
    load_named_agent_proxy(
        bridge_home=root,
        sid=manifest.sid,
        bridge_document={
            **request.get("runtimes", {}),
            "acp_profiles": request.get("acp_profiles", []),
        },
    )
    aliases = sorted(
        wd.alias
        for wd in candidate.workdirs
        if wd.agent_mode != "disabled" or wd.policy.repo_ops_enabled
    )

    def read_receipt():
        proc = subprocess.run(
            [
                str(worker),
                "-I",
                "-B",
                "-m",
                "serverfs_agent_bridge.windows_managed_attachment",
                str(root),
                instance,
                "--preview-update" if observation_only else "--prepare-update",
                *(["--stopped"] if gate.phase == "stopped" else []),
            ],
            input=json.dumps(request),
            capture_output=True,
            text=True,
            timeout=25,
            cwd=root,
            env={k: v for k, v in os.environ.items() if k.upper() in _ENV},
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            check=False,
        )
        if observation_only:
            refusal = preview_task_state_refusal(proc.returncode, proc.stdout)
            if refusal is not None:
                raise refusal
        if proc.returncode or not 0 < len(proc.stdout) <= 4096:
            raise ValueError
        receipt = json.loads(proc.stdout)
        if (
            not isinstance(receipt, dict)
            or set(receipt)
            != {"previous_generation", "generation", "revision", "binding_revision", "aliases"}
            or any(
                not isinstance(receipt[key], str) or not re.fullmatch(r"[0-9a-f]{32}", receipt[key])
                for key in ("previous_generation", "generation")
            )
            or receipt["previous_generation"] == receipt["generation"]
            or any(
                not isinstance(receipt[key], str) or not re.fullmatch(r"[0-9a-f]{64}", receipt[key])
                for key in ("revision", "binding_revision")
            )
            or receipt["aliases"] != aliases
            or hashlib.sha256(
                b"serverfs-owner-generation-v1\0" + bytes.fromhex(receipt["previous_generation"])
            ).hexdigest()
            != gate.revision
        ):
            raise ValueError
        return receipt

    try:
        receipt = read_receipt()
        previous_binding = load_verified_previous_owned_binding(manifest, bridge, receipt)
        if (
            storage.load("core", instance) != manifest
            or storage.load("bridge", instance) != bridge
            or _managed_core_candidate(manifest, owned_binding=True) != candidate
            or _core_configuration(manifest, candidate=candidate)[1] != auth
            or read_record(root / "state", sid=manifest.sid) != gate
            or read_receipt() != receipt
            or load_verified_previous_owned_binding(manifest, bridge, receipt) != previous_binding
            or read_record(root / "state", sid=manifest.sid) != gate
        ):
            raise ValueError
    except OperatorRefusal:
        raise
    except Exception:  # noqa: BLE001 - no private worker diagnostics
        raise RuntimeErrorV25("managed owner update preflight refused") from None
    return candidate, auth, receipt, bridge, gate


def managed_owner_publication_payload(candidate, receipt, *, transaction, core_revision) -> str:
    import json

    from serverfs_mcp.agent_lifecycle import render_request_from_config

    payload = json.dumps(
        {
            "request": render_request_from_config(candidate.workdirs, candidate.settings),
            "receipt": receipt,
            "transaction": transaction,
            "core_revision": core_revision,
        },
        separators=(",", ":"),
        allow_nan=False,
    )
    if not receipt["aliases"] or len(payload.encode("utf-8")) > 256 * 1024:
        raise RuntimeErrorV25("managed owner publication scope or size is unsupported")
    return payload


def publish_managed_owner_update(
    manifest: Manifest,
    bridge: Manifest,
    receipt: dict,
    *,
    payload: str,
    transaction: str,
    core_revision: str,
    require_stopped,
) -> None:
    """Run the pinned Bridge worker only inside the blocked manager transaction."""
    import hashlib
    import json

    from serverfs_mcp.managed_activation import ActivationRecord, lock_active, read_record

    instance = manifest.instance_id
    root = storage.home("bridge", instance)
    core_home = storage.home("core", instance)
    worker = storage.root(instance) / "envs/agent-bridge/Scripts/python.exe"
    owner_revision = hashlib.sha256(
        b"serverfs-owner-generation-v1\0" + bytes.fromhex(receipt["generation"])
    ).hexdigest()

    def verify():
        require_stopped()
        if (
            storage.load("core", instance) != manifest
            or storage.load("bridge", instance) != bridge
            or Path(bridge.settings["bridge_python"]) != worker
            or bridge.sid != manifest.sid
            or not lock_active(core_home, sid=manifest.sid)
            or not lock_active(root / "state", sid=manifest.sid)
            or read_record(core_home, sid=manifest.sid)
            != ActivationRecord("blocked", core_revision, transaction)
            or read_record(root / "state", sid=manifest.sid)
            != ActivationRecord("blocked", owner_revision, transaction)
        ):
            raise RuntimeErrorV25("managed owner publication fence differs")
        storage.check_private(worker, directory=False, sid=manifest.sid)

    try:
        verify()
        proc = subprocess.run(
            [
                str(worker),
                "-I",
                "-B",
                "-m",
                "serverfs_agent_bridge.windows_managed_attachment",
                str(root),
                instance,
                "--publish-update",
            ],
            input=payload,
            capture_output=True,
            text=True,
            timeout=60,
            cwd=root,
            env={k: v for k, v in os.environ.items() if k.upper() in _ENV},
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            check=False,
        )
        if (
            proc.returncode
            or not 0 < len(proc.stdout) <= 4096
            or json.loads(proc.stdout)
            != {"generation": receipt["generation"], "aliases": receipt["aliases"]}
        ):
            raise ValueError
        verify()
    except Exception:  # noqa: BLE001 - redact private worker data
        raise RuntimeErrorV25("managed owner publication refused") from None


def run_core(manifest: Manifest) -> int:
    """One resident native MCP HTTP Core; zero child owners or tunnels."""
    from .readiness import publish

    policy_mode = manifest.settings.get("policy_mode")
    if policy_mode is None and manifest.instance_id != "default":
        backup = storage.home("core", manifest.instance_id) / "service.v0270.json"
        try:
            backup.lstat()
        except FileNotFoundError:
            pass
        else:
            raise RuntimeErrorV25("legacy Core migration requires completion")
    explicit_owned = policy_mode == "managed-owned"
    explicit_shared = policy_mode == "managed-shared"
    owned_receipt = capture_managed_owned(manifest) if explicit_owned else None
    shared_receipt = (
        capture_managed_shared(manifest, allow_coordinated=True) if explicit_shared else None
    )
    explicit_managed = explicit_owned or explicit_shared
    if explicit_managed:
        candidate = (owned_receipt or shared_receipt)[0]
    elif policy_mode == "managed-file-only":
        candidate = _managed_core_candidate(manifest)
    else:
        candidate = None
    config, auth = (
        _core_configuration(manifest, candidate=candidate)
        if candidate is not None
        else _core_configuration(manifest)
    )
    agent_wiring = None
    owned_candidate = None
    if explicit_managed:
        receipt = owned_receipt or shared_receipt
        binding = receipt[2]
        if auth != receipt[1]:
            raise RuntimeErrorV25("managed Core authentication changed")
        agent_wiring = binding.build_wiring(log_level=candidate.settings.log_level)
    if manifest.instance_id != DEFAULT_INSTANCE_ID and candidate is None:
        from serverfs_mcp.native_config import load_native_config

        workdirs, policy = load_native_config(config)
        if policy.bridge_required:
            from .core_bridge_binding import load_native_core_bridge_binding

            binding = load_native_core_bridge_binding(manifest, workdirs)
            if binding.managed_generation is not None:
                owned_candidate = _managed_core_candidate(manifest, owned_binding=True)
                # Authenticate the HTTP policy and signed peer against exactly
                # the snapshot that will be passed to the server. Never parse
                # a newer administrator edit in the subsequent CLI dispatch.
                config, auth = _core_configuration(manifest, candidate=owned_candidate)
                verified = load_native_core_bridge_binding(manifest, list(owned_candidate.workdirs))
                if verified != binding:
                    raise RuntimeErrorV25("managed Core binding changed during startup")
                policy = owned_candidate.settings
                binding = verified
            agent_wiring = binding.build_wiring(log_level=policy.log_level)
        else:
            from .core_bridge_binding import refuse_uncoordinated_managed_detach

            refuse_uncoordinated_managed_detach(manifest)
        from .isolation import assert_core_isolation

        assert_core_isolation(manifest, storage.core_inventory())
        if agent_wiring is not None:
            _require_managed_core_peer_ready(manifest, binding, agent_wiring)
    elif candidate is not None:
        from .isolation import assert_core_isolation

        assert_core_isolation(manifest, storage.core_inventory())
        if explicit_managed:
            _require_managed_core_peer_ready(manifest, binding, agent_wiring)
            current = (
                capture_managed_owned(manifest)
                if explicit_owned
                else capture_managed_shared(manifest, allow_coordinated=True)
            )
            if current != (owned_receipt or shared_receipt):
                raise RuntimeErrorV25("managed Bridge attachment changed")
    # Preserve only Windows identity/runtime keys, explicit validated HTTP
    # credentials, and the nonsecret Core metrics opt-in. Do not forward
    # exporter configuration or ambient provider, proxy or Tunnel variables.
    from serverfs_mcp.otel_metrics import METRICS_ENABLED_ENV, metrics_enabled

    base = {k: v for k, v in os.environ.items() if k.upper() in _ENV}
    if metrics_enabled():
        base[METRICS_ENABLED_ENV] = "true"
    base["LOCALAPPDATA"] = str(storage.root().parent.parent)
    if manifest.instance_id != DEFAULT_INSTANCE_ID:
        base["SERVERFS_DATA_HOME"] = str(storage.root(manifest.instance_id))
    if candidate is None:
        publish(manifest)
    else:
        from serverfs_mcp.managed_activation import require_activation
        from serverfs_mcp.managed_policy_input import file_core_revision, owned_core_revision

        revision = (
            owned_core_revision(candidate, binding.managed_generation)
            if explicit_managed
            else file_core_revision(candidate)
        )
        require_activation(config.parent, revision, sid=manifest.sid)
        managed_admission_check = None
        if explicit_shared:
            from serverfs_mcp.managed_activation import (
                owner_generation_revision,
                require_shared_commit_admission,
                require_shared_probe_admission,
            )

            owner_directory = storage.home("bridge", binding.bridge_id) / "state"
            owner_revision = owner_generation_revision(binding.managed_generation)

            from serverfs_mcp.http_auth import managed_probe_token

            def managed_admission_check(scope):
                probe_token = managed_probe_token(scope)
                if probe_token is not None:
                    require_shared_probe_admission(
                        owner_directory,
                        owner_directory,
                        config.parent,
                        manifest.instance_id,
                        owner_revision,
                        revision,
                        probe_token,
                        sid=manifest.sid,
                    )
                else:
                    require_shared_commit_admission(
                        owner_directory,
                        owner_directory,
                        config.parent,
                        manifest.instance_id,
                        owner_revision,
                        revision,
                        sid=manifest.sid,
                    )

        publish(manifest, policy_revision=revision)
    os.environ.clear()
    os.environ.update(base | auth)
    from serverfs_mcp import cli

    arguments = [
        "serve",
        "--config",
        str(config),
        "--transport",
        "streamable-http",
        "--http-port",
        str(manifest.settings["port"]),
    ]
    if candidate is not None:
        if explicit_managed:
            return cli.main(
                arguments,
                agent_wiring_override=agent_wiring,
                native_config_override=(list(candidate.workdirs), candidate.settings),
                managed_admission_check=managed_admission_check,
            )
        return cli.main(
            arguments,
            native_config_override=(list(candidate.workdirs), candidate.settings),
        )
    if owned_candidate is not None:
        return cli.main(
            arguments,
            agent_wiring_override=agent_wiring,
            native_config_override=(list(owned_candidate.workdirs), owned_candidate.settings),
        )
    if agent_wiring is None:
        # Preserve the legacy native Core invocation, including no injected
        # bridge client, for default and nondefault file-only instances.
        return cli.main([*arguments])
    return cli.main(arguments, agent_wiring_override=agent_wiring)


def run_bridge(manifest: Manifest) -> int:
    """One Bridge-owned Job/lease; default preserves the existing v1 generation."""
    if manifest.instance_id != DEFAULT_INSTANCE_ID:
        return run_independent_bridge_v2(manifest)
    from serverfs_mcp.agent_lifecycle import (
        agent_proxy_from_environment,
        await_graceful_exit,
        bootstrap_frame_bytes,
        bridge_child_environment,
        render_request_from_config,
        request_graceful_shutdown,
        spawn_bridge,
        wait_for_bridge_readiness,
    )
    from serverfs_mcp.native_config import load_native_config
    from serverfs_mcp.native_lifecycle import LifecycleLease, job_name
    from serverfs_mcp.supervisor import _render_bridge_config
    from serverfs_mcp.windows_job import WindowsJob

    from .readiness import publish

    config, _roots_value = _roots(Path(str(manifest.settings["config"])))
    bridge_python = Path(str(manifest.settings["bridge_python"]))
    storage.check_private(bridge_python, directory=False, sid=manifest.sid)
    if bridge_python.name.casefold() != "python.exe":
        raise RuntimeErrorV25("private Bridge runtime interpreter differs")
    # Acquiring the existing SID lease must fail if the legacy Tunnel-owned
    # Bridge still exists. Never make a second same-SID Bridge endpoint.
    lease = LifecycleLease().acquire()
    bridge = None
    try:
        workdirs, settings = load_native_config(config)
        request = render_request_from_config(workdirs, settings)
        rendered = _render_bridge_config(request, bridge_python=bridge_python)
        proxy = agent_proxy_from_environment(settings.agent, os.environ)
        child_env = bridge_child_environment(proxy)
        child_env.pop("SERVERFS_BRIDGE_PYTHON", None)
        with WindowsJob(job_name()) as job:
            try:
                bridge = spawn_bridge(
                    config_path=rendered.config_path,
                    child_env=child_env,
                    job=job,
                    argv=[
                        str(bridge_python),
                        "-I",
                        "-B",
                        "-m",
                        "serverfs_agent_bridge.main",
                        "--config",
                        str(rendered.config_path),
                        "--supervised",
                    ],
                )
                if bridge.stdin is None:
                    raise RuntimeErrorV25("Bridge lifecycle bootstrap pipe is absent")
                frame = bootstrap_frame_bytes(proxy, prior_bridge_execution_stopped=True)
                if bridge.stdin.write(frame) != len(frame):
                    raise RuntimeErrorV25("Bridge bootstrap frame is incomplete")
                bridge.stdin.flush()
                asyncio.run(
                    wait_for_bridge_readiness(
                        rendered.socket_path, bridge, server_pid_validator=job.contains_pid
                    )
                )
                publish(manifest)
                while bridge.poll() is None:
                    time.sleep(0.4)
                return 3  # Bridge exited: OS Task Scheduler restarts only this task.
            finally:
                if bridge is not None:
                    request_graceful_shutdown(bridge)
                    await_graceful_exit(bridge)
            # Job close kills only the Bridge/providers, never the Core/ingress.
    finally:
        lease.close()


def run_independent_bridge_v2(manifest: Manifest) -> int:
    """Own a distinct v2-only Bridge without adopting or stopping legacy v1.

    Each owner has a protected instance root, its own kernel Job, a dedicated
    named pipe and a SID+bridge_id lease. Only an HMAC-authenticated health
    response from that exact Job generation completes startup.
    """
    from serverfs_mcp.agent_lifecycle import (
        await_graceful_exit,
        bootstrap_frame_bytes,
        bridge_child_environment,
        request_graceful_shutdown,
        spawn_bridge,
    )
    from serverfs_mcp.native_lifecycle import LifecycleLease
    from serverfs_mcp.windows_job import WindowsJob

    from .bridge_v2_owner import load_native_bridge_plan, wait_for_signed_bridge_v2_ready
    from .cli import _assert_instance_isolation
    from .legacy_bridge_ownership import assert_legacy_writable_roots_disjoint
    from .readiness import publish

    plan = load_native_bridge_plan(manifest)

    def require_owner_activation() -> None:
        if plan.managed_generation is None:
            return
        import hashlib

        from serverfs_mcp.managed_activation import require_activation

        revision = hashlib.sha256(
            b"serverfs-owner-generation-v1\0" + bytes.fromhex(plan.managed_generation)
        ).hexdigest()
        require_activation(plan.state_dir, revision, sid=manifest.sid)

    # Staging and inventory remain read-only and can inspect a blocked owner.
    # Actual service launch must refuse before taking a lease or creating a Job.
    require_owner_activation()
    from .named_agent_proxy import read_owned_named_agent_proxy

    proxy = read_owned_named_agent_proxy(manifest=manifest, config_path=plan.config_path)
    _assert_instance_isolation(manifest)
    assert_legacy_writable_roots_disjoint(manifest)
    lease = LifecycleLease(
        root=storage.home("bridge", manifest.instance_id),
        artifact_name=plan.lease_artifact,
    ).acquire()
    bridge = None
    try:
        require_owner_activation()
        with WindowsJob(plan.job_name) as job:
            try:
                child_env = bridge_child_environment(proxy)
                child_env.pop("SERVERFS_BRIDGE_PYTHON", None)
                bridge = spawn_bridge(
                    config_path=plan.config_path,
                    child_env=child_env,
                    job=job,
                    argv=[
                        str(plan.bridge_python),
                        "-I",
                        "-B",
                        "-m",
                        "serverfs_agent_bridge.main",
                        "--config",
                        str(plan.config_path),
                        "--supervised",
                    ],
                )
                if bridge.stdin is None:
                    raise RuntimeErrorV25("independent Bridge bootstrap is unavailable")
                # A fresh Job name is not a durable proof of the old generation's exit.
                frame = bootstrap_frame_bytes(
                    proxy, prior_bridge_execution_stopped=plan.managed_generation is None
                )
                if bridge.stdin.write(frame) != len(frame):
                    raise RuntimeErrorV25("independent Bridge bootstrap is incomplete")
                bridge.stdin.flush()
                asyncio.run(
                    wait_for_signed_bridge_v2_ready(
                        plan, bridge, server_pid_validator=job.contains_pid
                    )
                )
                require_owner_activation()
                publish(manifest)
                while bridge.poll() is None:
                    require_owner_activation()
                    time.sleep(0.4)
                return 3
            finally:
                try:
                    if bridge is not None:
                        request_graceful_shutdown(bridge)
                        await_graceful_exit(bridge)
                finally:
                    if plan.managed_generation is not None:
                        job.terminate_and_wait()
    finally:
        lease.close()


def _core_is_verified(manifest: Manifest) -> bool:
    from .readiness import core_ready
    from .tasks import Scheduler

    core = (
        storage.load("core")
        if manifest.instance_id == DEFAULT_INSTANCE_ID
        else storage.load("core", manifest.instance_id)
    )
    if (
        manifest.settings["port"] != core.settings["port"]
        or manifest.settings["hostname"] != core.settings["hostname"]
    ):
        return False
    state = Scheduler().status(core)
    return state["running"] is True and core_ready(core)


def _minimal_env(*, openai: bool) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k.upper() in _ENV}
    env["LOCALAPPDATA"] = str(storage.root().parent.parent)
    if openai:
        env["HEALTH_LISTEN_ADDR"] = "127.0.0.1:0"
    return env


def _connector_command(manifest: Manifest, roots: list[Path]) -> tuple[Path, list[str]]:
    info = manifest.settings
    if manifest.component == "cloudflare":
        binary = _private_input(Path(str(info["cloudflared"])), roots, manifest.sid)
        token = _private_input(Path(str(info["token_file"])), roots, manifest.sid)
        return binary, [
            "tunnel",
            "--no-autoupdate",
            "run",
            "--token-file",
            str(token),
        ]
    if manifest.component != "openai":
        raise RuntimeErrorV25("invalid ingress component")
    binary = _private_input(Path(str(info["tunnel_client"])), roots, manifest.sid)
    control = _private_input(Path(str(info["control_plane_key_file"])), roots, manifest.sid)
    header = _private_input(Path(str(info["core_auth_header_file"])), roots, manifest.sid)
    url = f"http://127.0.0.1:{info['port']}/mcp"
    return binary, [
        "run",
        "--control-plane.tunnel-id",
        str(info["tunnel_id"]),
        "--control-plane.api-key",
        "file:" + str(control),
        "--mcp.server-url",
        "url=" + url,
        "--mcp.extra-headers",
        "Authorization: file:" + str(header),
        "--mcp.discovery-extra-headers",
        "Authorization: file:" + str(header),
    ]


def run_connector(manifest: Manifest) -> int:
    """One external ingress binary, bounded inside its OWN anonymous Job."""
    from serverfs_mcp.windows_job import WindowsJob

    from .readiness import publish

    if manifest.instance_id != DEFAULT_INSTANCE_ID:
        from .isolation import assert_connector_isolation

        peers = (
            *storage.component_inventory("cloudflare"),
            *storage.component_inventory("openai"),
        )
        assert_connector_isolation(manifest, peers)

    core = (
        storage.load("core")
        if manifest.instance_id == DEFAULT_INSTANCE_ID
        else storage.load("core", manifest.instance_id)
    )
    if core.settings.get("policy_mode") == "managed-file-only":
        from serverfs_mcp.managed_policy_input import file_core_revision

        from .readiness import effective_policy_revision

        candidate = _managed_core_candidate(core, connector=manifest)
        if effective_policy_revision(core) != file_core_revision(candidate):
            raise RuntimeErrorV25("apply pending Core policy before Connector start")
        config = Path(str(core.settings["config"]))
        roots = [wd.root for wd in candidate.workdirs]
    else:
        config, roots = _roots(Path(str(core.settings["config"])))
    if not config.is_file():
        raise RuntimeErrorV25("Core native config is not available")
    if not _core_is_verified(manifest):
        raise RuntimeErrorV25("independent authenticated Core is not ready")
    binary, args = _connector_command(manifest, roots)
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | 0x00000004
    process = None
    with WindowsJob() as job:
        try:
            process = subprocess.Popen(
                [str(binary), *args],
                cwd=binary.parent,
                env=_minimal_env(openai=manifest.component == "openai"),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=flags,
            )
            job.assign(process)
            job.resume(process)
            publish(manifest)
            while process.poll() is None:
                time.sleep(5.0)
                if not _core_is_verified(manifest):
                    raise RuntimeErrorV25("Core changed; connector generation must stop")
            return process.wait() or 3
        except Exception:
            # Assignment can fail while a child is still CREATE_SUSPENDED
            # and not yet in our anonymous Job. Reap exactly that one
            # newly created process before leaving the kill-on-close scope.
            if process is not None and process.poll() is None:
                process.kill()
                process.wait(timeout=5)
            raise


def _attach_windowless_stdio(manifest: Manifest) -> None:
    """Give pythonw.exe a private error/log stream before importing HTTP.

    CPython's windowless Windows interpreter has no attached console, so
    sys.stdout/sys.stderr can be None. Structured logging writes to stderr;
    leaving None crashes the HTTP Core *after* identity publication but
    *before* uvicorn binds. The same issue affects any other v25 component.
    """
    from serverfs_mcp.windows_private_artifacts import protect_new_file

    root = (
        storage.home(manifest.component, manifest.instance_id, manifest.connector_id)
        if manifest.connector_id is not None
        else storage.home(manifest.component, manifest.instance_id)
        if manifest.instance_id != DEFAULT_INSTANCE_ID
        else storage.home(manifest.component)
    )
    storage.check_private(root, directory=True, sid=manifest.sid)
    log = root / "runtime.log"
    if log.exists() or log.is_symlink():
        storage.check_private(log, directory=False, sid=manifest.sid)
    else:
        with log.open("xb"):
            pass
        try:
            protect_new_file(log, manifest.sid)
            storage.check_private(log, directory=False, sid=manifest.sid)
        except Exception:
            log.unlink(missing_ok=True)
            raise
    # Keep a bounded private log across Task Scheduler restarts. Never log
    # credentials or manifest contents here; the server owns its own logging.
    mode = "w" if log.stat().st_size > 8 * 1024 * 1024 else "a"
    stream = log.open(mode, encoding="utf-8", buffering=1)
    sys.stderr = stream
    sys.stdout = stream


def main(argv: list[str] | None = None) -> int:
    # pythonw.exe does not have a console. A writable stderr is mandatory
    # even for the early malformed-argument and owner-refusal branches.
    windowless = sys.stderr is None or sys.stdout is None
    if windowless:
        sink = open(os.devnull, "w", encoding="utf-8")
        sys.stderr = sink
        sys.stdout = sink
    args = sys.argv[1:] if argv is None else argv
    if len(args) not in (1, 2, 3) or args[0] not in COMPONENTS:
        print("windows-v25: fixed component name required", file=sys.stderr)
        return 2
    component = args[0]
    instance_id = args[1] if len(args) >= 2 else DEFAULT_INSTANCE_ID
    connector_id = args[2] if len(args) == 3 else None
    try:
        manifest = (
            _verified_owner(component, instance_id, connector_id)
            if connector_id is not None
            else _verified_owner(component, instance_id)
            if instance_id != DEFAULT_INSTANCE_ID
            else _verified_owner(component)
        )
        if windowless:
            _attach_windowless_stdio(manifest)
        if component == "core":
            return run_core(manifest)
        if component == "bridge":
            return run_bridge(manifest)
        return run_connector(manifest)
    except Exception as exc:  # noqa: BLE001 - no raw paths or provider output
        print(f"windows-v25: {component} failed ({type(exc).__name__})", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
