"""Read-only native preflight for named legacy signed Bridge migration.

Discover Cores from protected manifests and an independent Scheduler roster.
An offline snapshot is not historical process/provider exit proof. The local
migration coordinator must hold lifecycle exclusion and prove that separately.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from pathlib import Path

from serverfs_mcp.managed_activation import ActivationError
from serverfs_mcp.managed_policy_input import PolicyCandidate, PolicySnapshot, _capture_private_file
from serverfs_mcp.native_config import load_native_config

from . import readiness, storage
from .bridge_v2_owner import load_native_bridge_plan
from .core_bridge_binding import (
    LegacyBindingInventoryEntry,
    _capture_binding_inventory,
    _unique_pairs,
    load_native_core_bridge_binding,
)
from .isolation import assert_connector_isolation, assert_core_isolation
from .runtime import _connector_command, _core_configuration, _managed_core_candidate
from .spec import COMPONENTS, Manifest
from .tasks import Scheduler, _record_from_xml_state


@dataclass(frozen=True)
class LegacyWindowsAttachment:
    core_id: str
    binding: LegacyBindingInventoryEntry = field(repr=False)
    policy: PolicyCandidate = field(repr=False)
    authentication: dict[str, str] = field(repr=False)
    manifest: PolicySnapshot = field(repr=False)
    registrations: tuple[tuple[Manifest, str], ...] = field(repr=False)
    connectors: tuple[tuple[Manifest, PolicySnapshot], ...] = field(repr=False)

    @property
    def roots(self) -> tuple[tuple[str, Path], ...]:
        aliases = dict(self.binding.binding.policy_revisions)
        return tuple(
            sorted((wd.alias, wd.root) for wd in self.policy.workdirs if wd.alias in aliases)
        )


def _manifest_snapshot(manifest: Manifest) -> PolicySnapshot:
    snapshot = _capture_private_file(
        storage.home(manifest.component, manifest.instance_id, manifest.connector_id),
        "service.json",
        sid=manifest.sid,
    )
    if Manifest.parse(json.loads(snapshot.raw)) != manifest:
        raise ValueError("installed manifest differs")
    return snapshot


def _capture_offline_topology(
    bridge, mode, scheduler, *, generation=None, selected=None, owner_stopped=False
):
    from serverfs_mcp.windows_core_listener import _windows_ipv4_tcp_listeners

    peers = tuple(
        peer for component in COMPONENTS for peer in storage.component_inventory(component)
    )
    names = {peer.task_name(): peer for peer in peers}
    states = scheduler.registered_v25_states()
    roster = tuple(states)
    if (
        len(peers) > 512
        or len(names) != len(peers)
        or len({name.casefold() for name in names}) != len(names)
        or any(peer.sid != bridge.sid for peer in peers)
        or names.get(bridge.task_name()) != bridge
        or bridge.task_name() not in roster
        or not set(roster) <= names.keys()
    ):
        raise ValueError
    # Validate the exact XML contract even for unrelated registered
    # v25 peers, without imposing offline state on those peers.
    registrations = {name: scheduler._task_xml(names[name]) for name in roster}

    # Every observation still uses the exact independently queried roster,
    # validated Scheduler XML, OS state and native process identity. Reuse
    # the XML and batched state within this capture, never between captures.
    def disabled(item):
        name = item.task_name()
        record = _record_from_xml_state(registrations[name], states[name])
        return (
            not record.enabled and not record.running and readiness._current_identity(item) is None
        )

    if owner_stopped and not disabled(bridge):
        raise ValueError
    cores = tuple(peer for peer in peers if peer.component == "core")
    connectors = tuple(peer for peer in peers if peer.component in {"cloudflare", "openai"})
    entries = _capture_binding_inventory(
        bridge, mode=mode, generation=generation, selected=selected
    )
    selected = []
    for entry in entries:
        core = entry.manifest
        if (
            names.get(core.task_name()) != core
            or core.task_name() not in roster
            or not disabled(core)
            or any(row.port == core.settings["port"] for row in _windows_ipv4_tcp_listeners())
        ):
            raise ValueError
        assert_core_isolation(core, cores)
        policy = _managed_core_candidate(core, owned_binding=True)
        if (list(policy.workdirs), policy.settings) != load_native_config(
            Path(core.settings["config"])
        ):
            raise ValueError
        if generation is None and (
            load_native_core_bridge_binding(core, list(policy.workdirs)) != entry.binding
        ):
            raise ValueError
        _, auth = _core_configuration(core, candidate=policy)
        related = []
        tasks = [(core, registrations[core.task_name()])]
        roots = [wd.root for wd in policy.workdirs]
        for connector in connectors:
            if connector.instance_id != core.instance_id:
                continue
            if (
                connector.settings["port"] != core.settings["port"]
                or connector.settings["hostname"] != core.settings["hostname"]
                or connector.task_name() not in roster
                or not disabled(connector)
            ):
                raise ValueError
            assert_connector_isolation(connector, connectors)
            _connector_command(connector, roots)
            related.append((connector, _manifest_snapshot(connector)))
            tasks.append((connector, registrations[connector.task_name()]))
        selected.append(
            LegacyWindowsAttachment(
                core.instance_id,
                entry,
                policy,
                auth,
                _manifest_snapshot(core),
                tuple(tasks),
                tuple(related),
            )
        )
    return tuple(selected), peers, roster, registrations


def capture_stopped_legacy_windows_attachments(
    bridge: Manifest, *, mode: str, scheduler: Scheduler
) -> tuple[LegacyWindowsAttachment, ...]:
    """Capture exact offline dependent Cores and Connectors, not the owner stop.

    The named Bridge may still be running for a later same-invocation Job
    capture. Orphan v25 Scheduler registrations and unknown bindings refuse
    migration. Require the canonical private legacy TOML and its unchanged
    managed semantics; do not infer historical root or method authority.
    """
    try:
        if (
            bridge.component != "bridge"
            or bridge.schema != 2
            or bridge.instance_id == "default"
            or mode not in {"owned", "shared"}
            or storage.load("bridge", bridge.instance_id) != bridge
        ):
            raise ValueError
        owner = load_native_bridge_plan(bridge)
        owner_manifest = _manifest_snapshot(bridge)

        def owner_artifacts():
            return (
                _capture_private_file(owner.config_path.parent, "bridge.json", sid=bridge.sid),
                _capture_private_file(owner.state_dir, "core-grants.json", sid=bridge.sid),
            )

        artifacts = owner_artifacts()
        if owner.managed_generation is not None:
            raise ValueError
        grants = json.loads(artifacts[1].raw, object_pairs_hook=_unique_pairs)
        if (
            type(grants.get("schema_version")) is not int
            or grants["schema_version"] != 1
            or grants["bridge_id"] != bridge.instance_id
            or len(artifacts[1].raw) > 128 * 1024
        ):
            raise ValueError
        old_grants = {item["core_id"]: item for item in grants["grants"]}
        if len(old_grants) != len(grants["grants"]):
            raise ValueError

        def capture():
            result = _capture_offline_topology(bridge, mode, scheduler)
            entries = result[0]
            if {entry.core_id for entry in entries} != old_grants.keys():
                raise ValueError
            for entry in entries:
                grant = old_grants[entry.core_id]
                binding = entry.binding.binding
                if (
                    grant["key_id"] != binding.key_id
                    or grant["secret_hex"] != binding.secret.hex()
                    or tuple(
                        sorted((row["alias"], row["policy_sha256"]) for row in grant["workdirs"])
                    )
                    != binding.policy_revisions
                ):
                    raise ValueError
            if (
                load_native_bridge_plan(bridge) != owner
                or owner_artifacts() != artifacts
                or _manifest_snapshot(bridge) != owner_manifest
                or storage.load("bridge", bridge.instance_id) != bridge
            ):
                raise ValueError
            return result

        first = capture()
        if capture() != first:
            raise ValueError
        return first[0]
    except Exception:  # noqa: BLE001 - no paths, auth or binding diagnostics
        raise ActivationError("legacy Windows attachment inventory is unverified") from None


def require_legacy_windows_attachments_inhibited(
    bridge: Manifest,
    *,
    mode: str,
    expected: tuple[LegacyWindowsAttachment, ...],
    generation: str,
    scheduler: Scheduler,
    selected=None,
) -> None:
    """Repeat offline native checks across old-to-managed binding publication.

    A supplied selected mapping permits only the exact already-published
    managed manifest prefix. It is never accepted during old capture.

    The selected binding may now carry the intended generation; exact prefix
    bytes are verified by the publisher. The owner must also be disabled
    and stopped. The caller still holds the manager transaction and proves
    the original authenticated Job/provider exit independently.
    """
    try:
        if not expected or not isinstance(generation, str):
            raise ValueError
        previous = {entry.core_id: entry for entry in expected}
        if len(previous) != len(expected):
            raise ValueError

        def capture():
            result = _capture_offline_topology(
                bridge,
                mode,
                scheduler,
                generation=generation,
                selected=selected,
                owner_stopped=True,
            )
            if {entry.core_id for entry in result[0]} != previous.keys():
                raise ValueError
            for entry in result[0]:
                prior = previous[entry.core_id]
                binding = replace(entry.binding.binding, managed_generation=None)
                manifest = prior.binding.manifest
                if selected is not None and entry.core_id in selected:
                    wanted = selected[entry.core_id]
                    if (
                        entry.binding.manifest != wanted
                        or entry.manifest.raw
                        != json.dumps(
                            wanted.to_dict(), sort_keys=True, separators=(",", ":")
                        ).encode()
                        or entry.registrations[0] != (wanted, prior.registrations[0][1])
                    ):
                        raise ValueError
                    entry = replace(
                        entry,
                        manifest=prior.manifest,
                        registrations=prior.registrations[:1] + entry.registrations[1:],
                        binding=replace(entry.binding, manifest=manifest),
                    )
                if (
                    binding != prior.binding.binding
                    or replace(entry.binding, binding=binding, snapshot=prior.binding.snapshot)
                    != prior.binding
                    or replace(entry, binding=prior.binding) != prior
                ):
                    raise ValueError
            return result

        first = capture()
        if capture() != first:
            raise ValueError
    except Exception:  # noqa: BLE001 - no private native evidence in diagnostics
        raise ActivationError("legacy Windows attachment inhibition is unverified") from None
