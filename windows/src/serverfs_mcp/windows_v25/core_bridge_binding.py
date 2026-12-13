"""Opt-in v25 Windows Core -> owned/shared Bridge protocol-v2 binding.

Each Core has one private, operator-provisioned HMAC identity. The binding
contains NO endpoint, Job name or filesystem root supplied by the client;
those derive from the verified current-user Bridge manifest and bridge_id.
Core startup does not start, stop, adopt or supervise the referenced Bridge.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from serverfs_mcp.instance_identity import DEFAULT_INSTANCE_ID, InstanceIdentity, valid_id

from . import storage
from .bridge_resources import WindowsBridgeResources
from .spec import Manifest

_HEX = re.compile(r"[0-9a-f]{64}\Z")
_ALIAS = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,31}\Z")
_MAX_FILE_BYTES = 32 * 1024
_TOP_FIELDS = frozenset(
    {
        "schema_version",
        "instance_id",
        "bridge_mode",
        "bridge_id",
        "key_id",
        "secret_hex",
        "workdirs",
    }
)
_WORKDIR_FIELDS = frozenset({"alias", "policy_sha256"})


class CoreBridgeBindingError(ValueError):
    """No trusted, nonsecret native Core-v2 Bridge binding is available."""


def _deny() -> CoreBridgeBindingError:
    return CoreBridgeBindingError("independent Core Bridge binding is invalid or not private")


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for name, item in pairs:
        if name in value:
            raise _deny()
        value[name] = item
    return value


@dataclass(frozen=True)
class NativeCoreBridgeBinding:
    instance_id: str
    bridge_mode: str
    bridge_id: str
    key_id: str
    secret: bytes = field(repr=False)
    policy_revisions: tuple[tuple[str, str], ...]
    pipe_name: str
    job_name: str
    lock_dir: Path
    managed_generation: str | None = None

    def build_wiring(self, *, log_level: str = "INFO", peer_validator=None):
        """No ambient env variables, no fallback to v1; Core owns only its client."""
        from serverfs_mcp.agent_core_grant_client import CoreGrantBridgeClient
        from serverfs_mcp.config import Settings

        if peer_validator is None:
            from .bridge_peer_job import make_bridge_peer_validator
            from .storage import _sid

            peer_validator = make_bridge_peer_validator(bridge_id=self.bridge_id, user_sid=_sid())
        settings = Settings(
            log_level=log_level,
            agent_bridge_enabled=True,
            agent_bridge_socket=self.pipe_name,
            agent_lock_dir=str(self.lock_dir),
        )
        client = CoreGrantBridgeClient(
            Path(self.pipe_name),
            core_id=self.instance_id,
            bridge_id=self.bridge_id,
            key_id=self.key_id,
            secret=self.secret,
            policy_revisions=dict(self.policy_revisions),
            managed_generation=self.managed_generation,
            timeout_seconds=30.0,
            server_pid_validator=peer_validator,
        )
        return settings, client


def parse_core_bridge_binding(
    manifest: Manifest,
    document: object,
    *,
    local_aliases: frozenset[str],
    verified_bridge: Manifest,
    bridge_lock_dir: Path,
) -> NativeCoreBridgeBinding:
    """Pure authenticated plan: exact Core ID, Bridge ID, aliases and OS resources."""
    try:
        if (
            manifest.component != "core"
            or manifest.instance_id == DEFAULT_INSTANCE_ID
            or manifest.schema != 2
            or not isinstance(document, dict)
            or type(document.get("schema_version")) is not int
            or document["schema_version"] not in (1, 2)
            or set(document)
            != (_TOP_FIELDS | {"generation"} if document["schema_version"] == 2 else _TOP_FIELDS)
            or document["instance_id"] != manifest.instance_id
        ):
            raise _deny()
        generation = document.get("generation")
        if document["schema_version"] == 2 and (
            not isinstance(generation, str) or not re.fullmatch(r"[0-9a-f]{32}", generation)
        ):
            raise _deny()
        bridge_mode = document["bridge_mode"]
        bridge_id = document["bridge_id"]
        InstanceIdentity(manifest.instance_id, bridge_mode, bridge_id)
        if (
            bridge_mode not in ("shared", "owned")
            or bridge_id == DEFAULT_INSTANCE_ID
            or (
                manifest.settings.get("policy_mode") == "managed-shared"
                and (bridge_mode != "shared" or bridge_id != manifest.settings.get("bridge_id"))
            )
        ):
            raise _deny()
        if (
            verified_bridge.component != "bridge"
            or verified_bridge.instance_id != bridge_id
            or verified_bridge.schema != 2
            or verified_bridge.sid != manifest.sid
        ):
            raise _deny()
        key_id = valid_id(document["key_id"])
        secret_hex = document["secret_hex"]
        if not isinstance(secret_hex, str) or not _HEX.fullmatch(secret_hex):
            raise _deny()
        workdirs = document["workdirs"]
        if not isinstance(workdirs, list) or not 1 <= len(workdirs) <= 16:
            raise _deny()
        pinned: dict[str, str] = {}
        for item in workdirs:
            if not isinstance(item, dict) or set(item) != _WORKDIR_FIELDS:
                raise _deny()
            alias = item["alias"]
            digest = item["policy_sha256"]
            if (
                not isinstance(alias, str)
                or not _ALIAS.fullmatch(alias)
                or alias in pinned
                or not isinstance(digest, str)
                or not _HEX.fullmatch(digest)
            ):
                raise _deny()
            pinned[alias] = digest
        if set(pinned) != local_aliases or not pinned:
            raise _deny()
        resources = WindowsBridgeResources(manifest.sid, bridge_id)
        return NativeCoreBridgeBinding(
            instance_id=manifest.instance_id,
            bridge_mode=bridge_mode,
            bridge_id=bridge_id,
            key_id=key_id,
            secret=bytes.fromhex(secret_hex),
            policy_revisions=tuple(sorted(pinned.items())),
            pipe_name=resources.pipe_name,
            job_name=resources.job_name,
            lock_dir=bridge_lock_dir,
            managed_generation=generation,
        )
    except (TypeError, ValueError, KeyError, AttributeError):
        raise _deny() from None


def project_legacy_core_binding(
    manifest: Manifest,
    document: dict,
    *,
    verified_bridge: Manifest,
    bridge_lock_dir: Path,
    mode: str,
    verified_policy_revisions: tuple[tuple[str, str], ...],
    generation: str,
) -> dict:
    """Project one verified old Core binding to schema 2 without writing.

    The coordinator must authenticate the native manifests, exact old roots,
    policy revisions, complete attachment inventory and method ceilings
    independently. A binding alone cannot establish any of that authority.
    This result contains private key material; never expose it in diagnostics.
    """
    try:
        if (
            type(document.get("schema_version")) is not int
            or document["schema_version"] != 1
            or mode not in {"owned", "shared"}
            or manifest.settings.get("policy_mode") is not None
            or verified_bridge.settings.get("policy_mode") is not None
            or not isinstance(generation, str)
            or re.fullmatch(r"[0-9a-f]{32}", generation) is None
        ):
            raise _deny()
        expected = dict(verified_policy_revisions)
        if len(expected) != len(verified_policy_revisions):
            raise _deny()
        arguments = {
            "local_aliases": frozenset(expected),
            "verified_bridge": verified_bridge,
            "bridge_lock_dir": bridge_lock_dir,
        }
        previous = parse_core_bridge_binding(manifest, document, **arguments)
        if (
            previous.bridge_mode != mode
            or previous.managed_generation is not None
            or dict(previous.policy_revisions) != expected
        ):
            raise _deny()
        projected = {
            **document,
            "schema_version": 2,
            "generation": generation,
            "workdirs": [dict(row) for row in document["workdirs"]],
        }
        observed = parse_core_bridge_binding(manifest, projected, **arguments)
        from dataclasses import replace

        if observed != replace(previous, managed_generation=generation):
            raise _deny()
        return projected
    except (TypeError, ValueError, KeyError, AttributeError):
        raise _deny() from None


@dataclass(frozen=True)
class LegacyBindingInventoryEntry:
    core_id: str
    manifest: Manifest = field(repr=False)
    snapshot: object = field(repr=False)
    binding: NativeCoreBridgeBinding = field(repr=False)


def capture_legacy_binding_inventory(
    bridge: Manifest, *, mode: str
) -> tuple[LegacyBindingInventoryEntry, ...]:
    """Read named installed Core binding references using pinned NTFS handles.

    This is an inventory of protected installed manifests, not full native
    attachment authority. The coordinator must independently prove Scheduler
    registration, orphan-free topology, roots, methods and process quiescence.
    Never pass these self-declared policy digests as historical root evidence.
    """
    return _capture_binding_inventory(bridge, mode=mode, generation=None)


def _capture_binding_inventory(
    bridge: Manifest, *, mode: str, generation: str | None, selected=None
) -> tuple[LegacyBindingInventoryEntry, ...]:
    """Read old bindings or the exact intended generation during publication."""
    from serverfs_mcp.managed_policy_input import _capture_private_file

    try:
        if (
            bridge.component != "bridge"
            or bridge.schema != 2
            or bridge.instance_id == DEFAULT_INSTANCE_ID
            or bridge.settings.get("policy_mode") is not None
            or mode not in {"owned", "shared"}
            or (generation is not None and not re.fullmatch(r"[0-9a-f]{32}", generation))
        ):
            raise _deny()

        def capture():
            if storage.load("bridge", bridge.instance_id) != bridge:
                raise _deny()
            cores = storage.core_inventory()
            if (
                len(cores) > 512
                or len({core.instance_id for core in cores}) != len(cores)
                or any(core.component != "core" or core.sid != bridge.sid for core in cores)
            ):
                raise _deny()
            inventory = []
            for core in sorted(cores, key=lambda item: item.instance_id):
                directory = storage.home("core", core.instance_id)
                path = directory / "bridge-binding.json"
                owned_peer = core.instance_id == bridge.instance_id and (
                    mode == "owned" or core.settings.get("policy_mode") == "managed-owned"
                )
                try:
                    path.lstat()
                except FileNotFoundError:
                    if (
                        core.settings.get("policy_mode") == "managed-shared"
                        and core.settings.get("bridge_id") == bridge.instance_id
                    ) or owned_peer:
                        raise _deny() from None
                    inventory.append((core, None, None))
                    continue
                snapshot = _capture_private_file(directory, path.name, sid=core.sid)
                if not 2 <= len(snapshot.raw) <= _MAX_FILE_BYTES:
                    raise _deny()
                document = json.loads(snapshot.raw, object_pairs_hook=_unique_pairs)
                if not isinstance(document, dict):
                    raise _deny()
                peer_id = valid_id(document.get("bridge_id"))
                if document.get("instance_id") != core.instance_id:
                    raise _deny()
                if (
                    core.settings.get("policy_mode") == "managed-shared"
                    and core.settings.get("bridge_id") != peer_id
                ):
                    raise _deny()
                if peer_id != bridge.instance_id:
                    if owned_peer:
                        raise _deny()
                    inventory.append((core, snapshot, None))
                    continue
                if (
                    (
                        core.settings.get("policy_mode") is not None
                        and (
                            generation is None
                            or selected is None
                            or selected.get(core.instance_id) != core
                            or core.settings.get("policy_mode") != "managed-" + mode
                            or document.get("schema_version") != 2
                            or document.get("generation") != generation
                        )
                    )
                    or type(document.get("schema_version")) is not int
                    or (
                        document["schema_version"] != 1
                        and (
                            generation is None
                            or document["schema_version"] != 2
                            or document.get("generation") != generation
                        )
                    )
                ):
                    raise _deny()
                binding = parse_core_bridge_binding(
                    core,
                    document,
                    local_aliases=frozenset(row["alias"] for row in document["workdirs"]),
                    verified_bridge=bridge,
                    bridge_lock_dir=storage.home("bridge", bridge.instance_id) / "locks",
                )
                if binding.bridge_mode != mode:
                    raise _deny()
                inventory.append((core, snapshot, binding))
            if storage.load("bridge", bridge.instance_id) != bridge:
                raise _deny()
            return tuple(inventory)

        initial = capture()
        if capture() != initial:
            raise _deny()
        entries = tuple(
            LegacyBindingInventoryEntry(core.instance_id, core, snapshot, binding)
            for core, snapshot, binding in initial
            if binding is not None
        )
        if not 1 <= len(entries) <= 32 or (mode == "owned" and len(entries) != 1):
            raise _deny()
        return entries
    except Exception:  # noqa: BLE001 - no private manifest or binding diagnostics
        raise _deny() from None


def verify_core_peer_bridge_owner(
    manifest: Manifest, bridge_config: object, *, owner_home: Path
) -> None:
    """Core validates one Bridge's nonsecret owner contract, not its grants."""
    import ntpath

    if (
        manifest.component != "bridge"
        or manifest.schema != 2
        or manifest.instance_id == DEFAULT_INSTANCE_ID
        or not isinstance(bridge_config, dict)
    ):
        raise _deny()
    resources = WindowsBridgeResources(manifest.sid, manifest.instance_id)

    def same_path(raw: object, owned: Path | str) -> bool:
        return isinstance(raw, str) and ntpath.normcase(ntpath.normpath(raw)) == (
            ntpath.normcase(ntpath.normpath(str(owned)))
        )

    if (
        bridge_config.get("bridge_id") != manifest.instance_id
        or bridge_config.get("core_grants_enabled") is not True
        or not same_path(bridge_config.get("socket_path"), resources.pipe_name)
        or not same_path(bridge_config.get("state_dir"), owner_home / "state")
        or not same_path(bridge_config.get("lock_dir"), owner_home / "locks")
        or bridge_config.get("allowed_peer_sid") != manifest.sid
    ):
        raise _deny()


def verify_core_bridge_workdirs(
    workdirs: list,
    bridge_config: object,
    *,
    canonicalize,
) -> None:
    """Reject Core/Bridge scope drift before a bound Core can start.

    A valid HMAC/policy digest alone only proves which *Bridge* workdir was
    authorized.  If Core's local alias points to another host root, existing
    public file tools and Agent/Repo Ops would operate on different trees.
    Resolve both roots with the host's real filesystem (including reparse
    rejection) and require matching effective access/mode/runtime gates.

    Other Bridge aliases may be granted to independent Cores; this Core only
    needs exact parity for its Agent/Repo-enabled aliases.
    """
    import ntpath

    if not isinstance(bridge_config, dict):
        raise _deny()
    entries = bridge_config.get("workdirs")
    if not isinstance(entries, list) or not 1 <= len(entries) <= 64 or not callable(canonicalize):
        raise _deny()
    by_alias: dict[str, dict] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            raise _deny()
        alias = entry.get("alias")
        if not isinstance(alias, str) or not _ALIAS.fullmatch(alias) or alias in by_alias:
            raise _deny()
        by_alias[alias] = entry

    selected = [w for w in workdirs if w.agent_mode != "disabled" or w.policy.repo_ops_enabled]
    if not selected or len(selected) > 16:
        raise _deny()
    observed: set[str] = set()
    try:
        for core in selected:
            alias = core.alias
            if alias in observed or alias not in by_alias:
                raise _deny()
            observed.add(alias)
            peer = by_alias[alias]
            runtimes = peer.get("agent_runtimes", [])
            if (
                type(peer.get("read_only", True)) is not bool
                or type(peer.get("repo_ops_enabled", False)) is not bool
                or not isinstance(runtimes, list)
                or any(not isinstance(runtime, str) for runtime in runtimes)
                or len(set(runtimes)) != len(runtimes)
                or peer.get("read_only", True) != core.read_only
                or peer.get("agent_mode", "disabled") != core.agent_mode
                or frozenset(runtimes) != core.agent_runtimes
                or peer.get("repo_ops_enabled", False) != core.policy.repo_ops_enabled
            ):
                raise _deny()
            peer_root = peer.get("host_path")
            if not isinstance(peer_root, str) or not peer_root:
                raise _deny()
            actual = ntpath.normcase(ntpath.normpath(str(canonicalize(peer_root))))
            expected = ntpath.normcase(ntpath.normpath(str(canonicalize(str(core.root)))))
            if actual != expected:
                raise _deny()
    except (OSError, TypeError, ValueError, AttributeError, KeyError):
        raise _deny() from None


def refuse_uncoordinated_managed_detach(manifest: Manifest) -> None:
    """Do not turn a generation-bound owner into legacy file-only startup.

    Managed staging predates an explicit Core manifest mode. Check both the
    pinned Core binding and same-instance owner config so removing the
    binding alone cannot downgrade an installed managed Owned pair.
    """
    if manifest.instance_id == DEFAULT_INSTANCE_ID:
        return
    paths = (
        (
            storage.home("core", manifest.instance_id) / "bridge-binding.json",
            _MAX_FILE_BYTES,
            "generation",
        ),
        (
            storage.home("bridge", manifest.instance_id) / "bridge.json",
            256 * 1024,
            "managed_generation",
        ),
    )
    try:
        for path, limit, marker in paths:
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            storage.check_private(path, directory=False, sid=manifest.sid)
            if not 2 <= info.st_size <= limit:
                raise _deny()
            document = json.loads(path.read_text("utf-8"), object_pairs_hook=_unique_pairs)
            if not isinstance(document, dict) or marker in document:
                raise _deny()
            if marker == "generation" and document.get("schema_version") != 1:
                raise _deny()
    except Exception:
        raise CoreBridgeBindingError(
            "managed owner detachment requires coordinated restart"
        ) from None


def load_verified_previous_owned_binding(
    manifest: Manifest, bridge: Manifest, receipt: dict
) -> NativeCoreBridgeBinding:
    return load_verified_previous_binding(manifest, bridge, receipt, mode="owned")


def load_verified_previous_binding(
    manifest: Manifest, bridge: Manifest, receipt: dict, *, mode: str
) -> NativeCoreBridgeBinding:
    """Recover only the exact old signed client for native stop verification.

    Unlike startup, this must not use the edited TOML to authenticate the
    installed owner. The independent Bridge worker supplied the keyed
    binding revision after verifying the private grants and owner ledger.
    """
    import hashlib
    import hmac

    try:
        if (
            mode not in {"owned", "shared"}
            or manifest.settings.get("policy_mode") != "managed-" + mode
            or bridge.instance_id
            != (manifest.instance_id if mode == "owned" else manifest.settings.get("bridge_id"))
            or storage.load("core", manifest.instance_id) != manifest
            or storage.load("bridge", bridge.instance_id) != bridge
        ):
            raise _deny()
        core_home = storage.home("core", manifest.instance_id)
        bridge_home = storage.home("bridge", bridge.instance_id)
        path = core_home / "bridge-binding.json"
        storage.check_private(path, directory=False, sid=manifest.sid)
        if not 2 <= path.stat().st_size <= _MAX_FILE_BYTES:
            raise _deny()
        raw = path.read_bytes()
        document = json.loads(raw, object_pairs_hook=_unique_pairs)
        bridge_path = bridge_home / "bridge.json"
        storage.check_private(bridge_path, directory=False, sid=manifest.sid)
        if not 2 <= bridge_path.stat().st_size <= 256 * 1024:
            raise _deny()
        bridge_raw = bridge_path.read_bytes()
        bridge_config = json.loads(bridge_raw, object_pairs_hook=_unique_pairs)
        verify_core_peer_bridge_owner(bridge, bridge_config, owner_home=bridge_home)
        lock_dir = bridge_home / "locks"
        storage.check_private(lock_dir, directory=True, sid=manifest.sid)
        result = parse_core_bridge_binding(
            manifest,
            document,
            local_aliases=frozenset(row["alias"] for row in document["workdirs"]),
            verified_bridge=bridge,
            bridge_lock_dir=lock_dir,
        )
        encoded = json.dumps(
            document, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode()
        binding_revision = hmac.new(
            result.secret,
            b"serverfs-windows-owner-binding-v1\0" + encoded,
            hashlib.sha256,
        ).hexdigest()
        if (
            result.bridge_mode != mode
            or result.bridge_id != bridge.instance_id
            or result.managed_generation != receipt["previous_generation"]
            or bridge_config.get("managed_generation") != result.managed_generation
            or not hmac.compare_digest(binding_revision, receipt["binding_revision"])
            or path.read_bytes() != raw
            or bridge_path.read_bytes() != bridge_raw
            or storage.load("core", manifest.instance_id) != manifest
            or storage.load("bridge", bridge.instance_id) != bridge
        ):
            raise _deny()
        return result
    except Exception:  # noqa: BLE001 - no private binding diagnostics
        raise _deny() from None


def load_native_core_bridge_binding(manifest: Manifest, workdirs: list) -> NativeCoreBridgeBinding:
    """Owner-private Core binding file; verify the separate Bridge manifest."""
    if manifest.component != "core" or manifest.instance_id == DEFAULT_INSTANCE_ID:
        raise _deny()
    path = storage.home("core", manifest.instance_id) / "bridge-binding.json"
    try:
        storage.check_private(path, directory=False, sid=manifest.sid)
        if not 2 <= path.stat().st_size <= _MAX_FILE_BYTES:
            raise ValueError("Core binding file size invalid")
        document = json.loads(path.read_text("utf-8"), object_pairs_hook=_unique_pairs)
        if not isinstance(document, dict):
            raise _deny()
        requested = valid_id(document.get("bridge_id"))
        expected_bridge = manifest.settings.get("bridge_id")
        if requested == DEFAULT_INSTANCE_ID or (
            manifest.settings.get("policy_mode") == "managed-shared"
            and requested != expected_bridge
        ):
            raise _deny()
        bridge = storage.load("bridge", requested)
        from serverfs_mcp.windows_cloudflare_security import _no_reparse_components

        # Core checks peer policy but never loads the Bridge owner's private
        # signed-health HMAC key/grant file: independent owners retain secrets.
        home = storage.home("bridge", requested)
        bridge_config = home / "bridge.json"
        storage.check_private(bridge_config, directory=False, sid=manifest.sid)
        if not 2 <= bridge_config.stat().st_size <= 256 * 1024:
            raise _deny()
        bridge_document = json.loads(
            bridge_config.read_text("utf-8"), object_pairs_hook=_unique_pairs
        )
        verify_core_peer_bridge_owner(bridge, bridge_document, owner_home=home)
        if bridge_document.get("managed_generation") != document.get("generation"):
            raise _deny()

        def canonicalize(raw: str) -> Path:
            candidate = Path(raw)
            if not candidate.is_absolute():
                raise _deny()
            _no_reparse_components(candidate)
            resolved = candidate.resolve(strict=True)
            if not resolved.is_dir():
                raise _deny()
            return resolved

        verify_core_bridge_workdirs(workdirs, bridge_document, canonicalize=canonicalize)
        lock_dir = home / "locks"
        storage.check_private(lock_dir, directory=True, sid=manifest.sid)
        aliases = frozenset(
            item.alias
            for item in workdirs
            if item.agent_mode != "disabled" or item.policy.repo_ops_enabled
        )
        return parse_core_bridge_binding(
            manifest,
            document,
            local_aliases=aliases,
            verified_bridge=bridge,
            bridge_lock_dir=lock_dir,
        )
    except Exception:
        raise _deny() from None
