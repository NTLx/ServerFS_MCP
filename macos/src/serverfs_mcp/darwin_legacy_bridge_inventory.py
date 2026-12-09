"""Read-only discovery of named legacy Core installations and attachments.

The native registrations and private manifests must agree. An absent launchd
job is not historical provider containment or proof of a stopped Shared owner.
No service registration, configuration, grants or task data are changed.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

from . import darwin_instance_runtime as runtime
from .darwin_instance_bridge_identity import named_owned_bridge_resources
from .darwin_instance_shared_lifecycle import _signed_shared_core_python
from .darwin_instance_shared_manifest import resolve_shared_core_manifest
from .darwin_instances import instance_service_home
from .darwin_owned_bridge_supervisor import verified_bridge_command
from .darwin_owned_v2_bootstrap import _pairs, load_owned_v2_clients, owned_protocol_marker
from .darwin_shared_binding_private import load_shared_core_binding
from .instance_identity import InstanceIdentity
from .managed_activation import ActivationError
from .managed_policy_input import PolicySnapshot, _capture_private_file, _root_chain
from .native_config import load_native_config

_OWNED = "owned-bridge-v2-binding.json"
_SHARED = "shared-bridge-binding.json"


@dataclass(frozen=True)
class LegacyDarwinAttachment:
    core_id: str
    roots: tuple[tuple[str, Path], ...] = field(repr=False)
    manifest: PolicySnapshot = field(repr=False)
    binding: PolicySnapshot | None = field(repr=False)
    environment: PolicySnapshot = field(repr=False)
    root_identities: tuple[tuple[tuple[int, int], ...], ...] = field(repr=False)
    registrations: tuple[tuple[str, str], ...]
    owner_identity: tuple[tuple[int, int], ...] = field(repr=False)


def _snapshot(root, name):
    snapshot = _capture_private_file(root, name)
    document = json.loads(snapshot.raw, object_pairs_hook=_pairs)
    if not isinstance(document, dict):
        raise ValueError
    return snapshot, document


def _offline(identity, manifest, home, *, owner_running=False):
    statuses = []
    for key in sorted(manifest["services"]):
        if owner_running and key == "agent-bridge":
            continue
        component, _, connector_id = key.partition(".")
        component = {"agent-bridge": "bridge", "http-origin": "core", "tunnel": "openai"}.get(
            component, component
        )
        status = runtime._manager(identity, "status", key, home=home)
        if (
            status
            not in {
                "not-registered",
                "not-found",
            }
            or runtime.darwin_service._launchd_job_present(
                identity.macos_label(component, connector_id or None)
            )
            is not False
        ):
            raise ValueError
        statuses.append((key, status))
    # An unregistered launchd job can still leave a process listening.
    # Match the existing native restart check, including TIME_WAIT handling.
    if not runtime.darwin_service._loopback_port_available(
        manifest["core"]["port"], reuse_address=True
    ):
        raise ValueError
    return tuple(statuses)


def _discover(
    bridge_id, mode, home, owner_home, resources, *, publication=None, shared_publication=None
):
    peers = runtime._read_collision_manifests(
        owner_home.parents[2], bridge_id, allow_candidate=True
    )
    if mode == "owned":
        _, document = _snapshot(owner_home, "services.json")
        peers.append((bridge_id, document))
    elif os.path.lexists(owner_home / "services.json"):
        # A legacy manual Shared owner is not an Owned installation.
        # A mixed or already managed owner requires a different proof.
        raise ValueError
    for core_id, document in sorted(peers):
        if core_id == "default":
            continue
        root = instance_service_home(InstanceIdentity(core_id), home=home)
        manifest, verified = _snapshot(root, "services.json")
        if verified != document:
            raise ValueError
        bindings = {}
        for filename in (_OWNED, _SHARED):
            if os.path.lexists(root / filename):
                bindings[filename] = _snapshot(root, filename)
        matches = [
            name
            for name, (_, binding) in bindings.items()
            if binding.get("bridge_id") == bridge_id
            or binding.get("bridge_config_path") == str(resources.config_path)
            or binding.get("socket_path") == str(resources.socket_path)
        ]
        if document.get("bridge_id") != bridge_id and not matches:
            continue
        name = _OWNED if mode == "owned" else _SHARED
        # Legacy v1 has no signed binding. Only the exact named Owned
        # manifest may select this route; a peer cannot claim its endpoint.
        v1 = (
            mode == "owned"
            and core_id == bridge_id
            and document.get("services", {}).get("agent-bridge", {}).get("protocol_mode")
            in (None, "v1")
        )
        if (
            document.get("bridge_mode") != mode
            or document.get("bridge_id") != bridge_id
            or set(bindings) != (set() if v1 else {name})
            or matches != ([] if v1 else [name])
            or (mode == "owned") != (core_id == bridge_id)
            or (
                publication is None
                and shared_publication is None
                and (
                    set(document["core"]) != {"config", "sha256", "port", "hostname"}
                    or any(
                        os.path.lexists(root / f)
                        for f in ("activation.json", "services.v0270.json")
                    )
                )
            )
            or (
                publication is not None
                and (mode != "owned" or core_id != bridge_id or document != publication)
            )
            or (
                shared_publication is not None
                and (mode != "shared" or document != shared_publication.get(core_id))
            )
        ):
            raise ValueError
        if v1:
            yield core_id, root, manifest, document, None, None, None
        else:
            binding, raw = bindings[name]
            yield core_id, root, manifest, document, name, binding, raw


def capture_stopped_legacy_darwin_attachments(
    bridge_id: str, *, mode: str, home: Path | None = None
) -> tuple[LegacyDarwinAttachment, ...]:
    """Discover fixed legacy attachments without trusting a supplied Core list.

    The first slice accepts only canonical named installations, exact published
    binding schemas and verified installed Core interpreters. Shared Cores
    retain their independent signed runtime pins. Shared owner registration
    and independent method ceilings are separate proofs.
    """
    return _capture_legacy_darwin_attachments(bridge_id, mode=mode, home=home)


def _capture_legacy_darwin_attachments(bridge_id, *, mode, home, owner_running=False):
    """Internal Owned pre-stop inventory; public capture remains fully offline."""
    try:
        owner = InstanceIdentity(bridge_id, "owned", bridge_id)
        if (
            bridge_id == "default"
            or mode not in {"owned", "shared"}
            or (owner_running and mode != "owned")
        ):
            raise ValueError
        owner_home = instance_service_home(owner, home=home)
        resources = named_owned_bridge_resources(owner, home=home)
        owner_identity = _root_chain(resources.config_path.parent)

        def capture():
            selected = []
            for core_id, root, manifest, document, name, binding, raw in _discover(
                bridge_id, mode, home, owner_home, resources
            ):
                if raw is not None and (
                    raw.get("bridge_id") != bridge_id
                    or raw.get("bridge_config_path") != str(resources.config_path)
                    or raw.get("socket_path") != str(resources.socket_path)
                    or type(raw.get("schema_version")) is not int
                    or raw["schema_version"] not in ({1} if mode == "owned" else {1, 2})
                ):
                    raise ValueError
                identity = InstanceIdentity(core_id, mode, bridge_id)
                config = Path(document["core"]["config"])
                port = document["core"]["port"]
                if mode == "owned":
                    if document["services"]["http-origin"]["executable"] != str(
                        Path(sys.executable).absolute()
                    ) or owned_protocol_marker(identity, home=home) != (
                        "v1" if name is None else "v2",
                        document,
                    ):
                        raise ValueError
                    # A conflicting private target cannot be reconciled by
                    # stopping the old Owner. Refuse before native stop, and
                    # retain the same check in stopped inventory captures.
                    if (
                        os.path.lexists(root / "serverfs.toml")
                        and hashlib.sha256(
                            _capture_private_file(root, "serverfs.toml").raw
                        ).hexdigest()
                        != document["core"]["sha256"]
                    ):
                        raise ValueError
                    if name is None:
                        from .darwin_instance_owned_binding import resolve_owned_v1_startup

                        socket, _, admission = resolve_owned_v1_startup(
                            identity, config, port, home=home, environ={}
                        )
                        if socket != str(resources.socket_path) or admission is not None:
                            raise ValueError
                        aliases = {
                            item.alias
                            for item in load_native_config(config)[0]
                            if item.agent_mode != "disabled" or item.policy.repo_ops_enabled
                        }
                    else:
                        aliases = set(load_owned_v2_clients(identity, config, home=home))
                    verified_bridge_command(identity, home=home)
                else:
                    python = _signed_shared_core_python(identity, home)
                    aliases, socket = resolve_shared_core_manifest(
                        identity, config, port, home=home, environ={}, expected_executable=python
                    )
                    if socket != resources.socket_path:
                        raise ValueError
                    aliases = {aliases} if isinstance(aliases, str) else set(aliases)
                    loaded = load_shared_core_binding(
                        identity=identity,
                        trusted_core_home=root,
                        binding_path=root / name,
                        expected_socket_path=resources.socket_path,
                    )
                    if loaded.bridge_config_path != resources.config_path:
                        raise ValueError
                workdirs, _ = load_native_config(config)
                roots = tuple(
                    sorted(
                        (item.alias, Path(item.root)) for item in workdirs if item.alias in aliases
                    )
                )
                if not roots or {alias for alias, _ in roots} != aliases:
                    raise ValueError
                chains = tuple(_root_chain(path) for _, path in roots)
                environment, _ = _snapshot(root, "http-origin-environment.json")
                registrations = _offline(identity, document, home, owner_running=owner_running)
                selected.append(
                    LegacyDarwinAttachment(
                        core_id,
                        roots,
                        manifest,
                        binding,
                        environment,
                        chains,
                        registrations,
                        owner_identity,
                    )
                )
            if not 1 <= len(selected) <= 32 or (mode == "owned" and len(selected) != 1):
                raise ValueError
            if _root_chain(resources.config_path.parent) != owner_identity:
                raise ValueError
            return tuple(selected)

        first = capture()
        if capture() != first:
            raise ValueError
        return first
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError):
        raise ActivationError("legacy Darwin attachment inventory is unverified") from None


def require_legacy_darwin_attachments_inhibited(
    bridge_id: str,
    *,
    mode: str,
    expected: tuple[LegacyDarwinAttachment, ...],
    home: Path | None = None,
    _publication=None,
    _shared_publication=None,
) -> None:
    """Recheck native offline topology during a blocked migration publication.

    Selected binding bytes may intentionally change to the managed schema.
    The publisher must independently validate those exact bytes at each
    prefix. Keep checking the native manifests, roots, environment and jobs,
    without invoking the old-binding-only startup path. Not historical
    process exit evidence; caller must retain its native lifecycle exclusion.
    """
    try:
        if bridge_id == "default" or mode not in {"owned", "shared"} or not expected:
            raise ValueError
        owner = InstanceIdentity(bridge_id, "owned", bridge_id)
        owner_home = instance_service_home(owner, home=home)
        resources = named_owned_bridge_resources(owner, home=home)
        previous = {entry.core_id: entry for entry in expected}
        if (
            len(previous) != len(expected)
            or (_publication is not None and (mode != "owned" or len(expected) != 1))
            or (
                _shared_publication is not None
                and (
                    mode != "shared"
                    or _publication is not None
                    or set(_shared_publication) != set(previous)
                )
            )
        ):
            raise ValueError

        def check():
            found = set()
            owner_identity = _root_chain(resources.config_path.parent)
            for core_id, root, manifest, document, _, _, raw in _discover(
                bridge_id,
                mode,
                home,
                owner_home,
                resources,
                publication=_publication,
                shared_publication=_shared_publication,
            ):
                entry = previous[core_id]
                old = json.loads(entry.manifest.raw)
                selected = (
                    _shared_publication[core_id]
                    if _shared_publication is not None
                    else _publication
                )
                if (
                    core_id in found
                    or (raw is None) != (entry.binding is None)
                    or (
                        raw is not None
                        and (
                            raw.get("bridge_id") != bridge_id
                            or raw.get("bridge_config_path") != str(resources.config_path)
                            or raw.get("socket_path") != str(resources.socket_path)
                        )
                    )
                    or (
                        manifest != entry.manifest
                        if selected is None or selected == old
                        else manifest.raw
                        != json.dumps(selected, sort_keys=True, separators=(",", ":")).encode()
                    )
                    or owner_identity != entry.owner_identity
                    or _snapshot(root, "http-origin-environment.json")[0] != entry.environment
                    or hashlib.sha256(Path(old["core"]["config"]).read_bytes()).hexdigest()
                    != old["core"]["sha256"]
                    or tuple(_root_chain(path) for _, path in entry.roots) != entry.root_identities
                    or _offline(InstanceIdentity(core_id, mode, bridge_id), document, home)
                    != entry.registrations
                ):
                    raise ValueError
                found.add(core_id)
            if (
                found != previous.keys()
                or _root_chain(resources.config_path.parent) != owner_identity
            ):
                raise ValueError

        check()
        check()
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError):
        raise ActivationError("legacy Darwin attachment inhibition is unverified") from None
