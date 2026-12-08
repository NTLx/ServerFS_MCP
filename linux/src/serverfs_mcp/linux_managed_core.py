"""Linux file-only managed Core: stable slots and verified mount projection.

The administrator's host TOML and host paths never enter this payload. This
module does not invoke Docker or publish a generation. The host manager must
validate its own ownership inventory and reconcile the exact Compose mounts.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path

from .config import Settings
from .managed_policy_input import PolicyCandidate
from .native_config import (
    NativeConfigError,
    _parse_agent_mode,
    _parse_agent_runtimes,
    _parse_config_data,
)
from .workdirs import SLOT_COUNT, Workdir, WorkdirRegistry

CORE_POLICY = Path("/run/serverfs-policy/core.json")
LOADED_RECEIPT = Path("/tmp/serverfs-managed-loaded.json")


OWNED_BINDING = Path("/run/serverfs-core-bridge-binding/core-bridge-binding.json")
OWNED_SOCKET = Path("/run/serverfs-agent-bridge/bridge.sock")
OWNED_LOCKS = Path("/run/serverfs-agent-locks")


class MountPlanError(ValueError):
    """Redacted managed mount or policy refusal."""


@dataclass(frozen=True)
class MountBinding:
    slot: int
    alias: str
    source: Path = field(repr=False)
    root_id: tuple[int, int]
    read_only: bool

    @property
    def target(self) -> str:
        return f"/workdirs/{self.slot:02d}"


@dataclass(frozen=True)
class CoreMountPlan:
    bindings: tuple[MountBinding, ...]
    payload: bytes = field(repr=False)
    recreate_core: bool

    @property
    def revision(self) -> str:
        return hashlib.sha256(self.payload).hexdigest()

    def compose_mounts(self) -> list[dict]:
        return [
            {
                "type": "bind",
                "source": str(item.source),
                "target": item.target,
                "read_only": item.read_only,
                "bind": {"create_host_path": False},
            }
            for item in self.bindings
        ]


def _mount_signature(bindings: tuple[MountBinding, ...]) -> tuple:
    return tuple(
        (item.slot, item.source, item.root_id, item.read_only)
        for item in sorted(bindings, key=lambda value: value.slot)
    )


@dataclass(frozen=True)
class OwnedCoreIdentity:
    core_id: str
    bridge_id: str
    generation: str

    def __post_init__(self):
        from .instance_identity import DEFAULT_INSTANCE_ID, valid_id

        if (
            valid_id(self.core_id) == DEFAULT_INSTANCE_ID
            or valid_id(self.bridge_id) == DEFAULT_INSTANCE_ID
            or self.core_id == self.bridge_id
            or not isinstance(self.generation, str)
            or not re.fullmatch(r"[0-9a-f]{32}", self.generation)
        ):
            raise MountPlanError("invalid managed owned identity")

    def document(self):
        return {"core_id": self.core_id, "bridge_id": self.bridge_id, "generation": self.generation}


def plan_file_core(
    candidate: PolicyCandidate, previous: tuple[MountBinding, ...] = ()
) -> CoreMountPlan:
    return _plan_core(candidate, previous, owner=None)


def plan_owned_core(
    candidate: PolicyCandidate, previous: tuple[MountBinding, ...], *, owner: OwnedCoreIdentity
) -> CoreMountPlan:
    """Project only Core-facing policy, never host provider commands or credentials."""
    if not isinstance(owner, OwnedCoreIdentity):
        raise MountPlanError("managed owner identity required")
    return _plan_core(candidate, previous, owner=owner)


def _plan_core(
    candidate: PolicyCandidate,
    previous: tuple[MountBinding, ...],
    *,
    owner: OwnedCoreIdentity | None,
) -> CoreMountPlan:
    """Keep exact unchanged mounts stable, even for a file-only alias rename.

    A previous plan must describe the actual verified Core mounts.
    Binary resource download and base64 upload use the existing file policy.
    External file ingress remains a separate installed sidecar capability.
    Slot retirement/reuse for task-owning roots requires the owner transaction.
    """
    if (owner is None and candidate.settings.bridge_required) or (
        owner is not None
        and not any(
            w.agent_mode != "disabled" or w.policy.repo_ops_enabled for w in candidate.workdirs
        )
    ):
        raise MountPlanError("managed mount plan requires its exact installed capability scope")
    if (
        len(candidate.workdirs) != len(candidate.root_chains)
        or not 1 <= len(candidate.workdirs) <= SLOT_COUNT
        or len({item.slot for item in previous}) != len(previous)
        or any(not 1 <= item.slot <= SLOT_COUNT for item in previous)
    ):
        raise MountPlanError("invalid mount plan input")

    available = {item.slot: item for item in previous}
    selected: dict[int, int] = {}

    def match(index: int, *, exact_alias: bool) -> None:
        wd = candidate.workdirs[index]
        root_id = candidate.root_chains[index][-1]
        for slot, old in sorted(available.items()):
            if (
                old.source == wd.root
                and old.root_id == root_id
                and (not exact_alias or old.alias == wd.alias)
            ):
                selected[index] = slot
                del available[slot]
                return

    # Match all exact aliases first; an alias rename must not steal another
    # alias's unchanged slot when both refer to the same directory.
    for index in range(len(candidate.workdirs)):
        match(index, exact_alias=True)
    for index in range(len(candidate.workdirs)):
        if index not in selected:
            match(index, exact_alias=False)
    free = iter(sorted(set(range(1, SLOT_COUNT + 1)) - set(selected.values())))
    for index in range(len(candidate.workdirs)):
        if index not in selected:
            selected[index] = next(free)

    bindings = tuple(
        sorted(
            (
                MountBinding(
                    selected[index],
                    wd.alias,
                    wd.root,
                    candidate.root_chains[index][-1],
                    wd.read_only,
                )
                for index, wd in enumerate(candidate.workdirs)
            ),
            key=lambda item: item.slot,
        )
    )
    by_alias = {wd.alias: wd for wd in candidate.workdirs}
    entries = []
    for item in bindings:
        wd = by_alias[item.alias]
        p = wd.policy
        entry = {
            "alias": wd.alias,
            "path": item.target,
            "read_only": wd.read_only,
            "allow_hidden": p.allow_hidden,
            "disable_default_deny": p.disable_default_deny,
            "extra_deny_globs": list(p.extra_deny_globs),
            "max_read_bytes": p.max_read_bytes,
            "max_read_lines": p.max_read_lines,
            "max_write_bytes": p.max_write_bytes,
            "binary_transfer_enabled": p.binary_transfer_enabled,
            "max_binary_transfer_bytes": p.max_binary_transfer_bytes,
        }
        if wd.description is not None:
            entry["description"] = wd.description
        slot = {"slot": item.slot, "root_id": list(item.root_id), "policy": entry}
        if owner is not None:
            slot["scope"] = {
                "agent_mode": wd.agent_mode,
                "agent_runtimes": sorted(wd.agent_runtimes),
                "repo_ops_enabled": p.repo_ops_enabled,
            }
        entries.append(slot)
    document = {"schema": 1, "log_level": candidate.settings.log_level, "slots": entries}
    if owner is not None:
        document.update(schema=2, owner=owner.document())
    payload = json.dumps(
        document,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return CoreMountPlan(
        bindings, payload, _mount_signature(bindings) != _mount_signature(previous)
    )


def _pairs(items: list[tuple]) -> dict:
    result = {}
    for key, value in items:
        if key in result:
            raise MountPlanError("duplicate managed Core policy key")
        result[key] = value
    return result


def _mount_points() -> set[str]:
    """Read actual mount targets, including same-device bind mounts."""
    try:
        with open("/proc/self/mountinfo", encoding="utf-8") as stream:
            return {
                re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), line.split()[4])
                for line in stream
            }
    except (OSError, IndexError):
        raise MountPlanError("Core mount inventory unavailable") from None


def _verify_mount(path: Path, root_id: tuple[int, int], read_only: bool) -> None:
    try:
        info = path.lstat()
        if (
            str(path) not in _mount_points()
            or not stat.S_ISDIR(info.st_mode)
            or (info.st_dev, info.st_ino) != root_id
            or bool(os.statvfs(path).f_flag & os.ST_RDONLY) != read_only
        ):
            raise MountPlanError("Core workdir mount does not match expected identity/access")
    except OSError:
        raise MountPlanError("Core workdir mount unavailable") from None


def load_core_projection(
    raw: bytes, *, owner: OwnedCoreIdentity | None = None
) -> tuple[WorkdirRegistry, str]:
    """Validate the complete generated policy and physical mounts before serve."""
    try:
        doc = json.loads(raw, object_pairs_hook=_pairs)
        if (
            not isinstance(doc, dict)
            or set(doc)
            != (
                {"schema", "log_level", "slots", "owner"}
                if owner is not None
                else {"schema", "log_level", "slots"}
            )
            or type(doc["schema"]) is not int
            or doc["schema"] != (2 if owner is not None else 1)
            or (owner is not None and doc["owner"] != owner.document())
            or not isinstance(doc["slots"], list)
            or not 1 <= len(doc["slots"]) <= SLOT_COUNT
        ):
            raise MountPlanError("invalid managed Core policy")
        entries = []
        seen = set()
        for item in doc["slots"]:
            if not isinstance(item, dict) or set(item) != (
                {"slot", "root_id", "policy", "scope"}
                if owner is not None
                else {"slot", "root_id", "policy"}
            ):
                raise MountPlanError("invalid managed slot")
            slot, root_id, policy = item["slot"], item["root_id"], item["policy"]
            if (
                type(slot) is not int
                or not 1 <= slot <= SLOT_COUNT
                or slot in seen
                or not isinstance(root_id, list)
                or len(root_id) != 2
                or any(type(value) is not int or value < 0 for value in root_id)
                or not isinstance(policy, dict)
                or policy.get("path") != f"/workdirs/{slot:02d}"
                or type(policy.get("read_only")) is not bool
            ):
                raise MountPlanError("invalid managed slot identity")
            seen.add(slot)
            entries.append(policy)
        workdirs, settings = _parse_config_data(
            {"server": {"log_level": doc["log_level"]}, "workdirs": entries}, managed=True
        )
        if settings.bridge_required:
            raise MountPlanError("managed file projection cannot independently enable Bridge")
        expected = {str(wd.root) for wd in workdirs}
        actual = {
            mount
            for mount in _mount_points()
            if mount == "/workdirs" or mount.startswith("/workdirs/")
        }
        if actual != expected:
            raise MountPlanError("Core mount inventory differs from managed slots")
        result = []
        for item, wd in zip(doc["slots"], workdirs, strict=True):
            _verify_mount(wd.root, tuple(item["root_id"]), wd.read_only)
            effective = wd.policy
            if owner is not None:
                scope = item["scope"]
                if (
                    not isinstance(scope, dict)
                    or set(scope) != {"agent_mode", "agent_runtimes", "repo_ops_enabled"}
                    or type(scope["repo_ops_enabled"]) is not bool
                    or not isinstance(scope["agent_mode"], str)
                    or not isinstance(scope["agent_runtimes"], list)
                ):
                    raise MountPlanError("invalid managed Bridge scope")
                mode = _parse_agent_mode("managed scope", scope["agent_mode"])
                runtimes = _parse_agent_runtimes("managed scope", scope["agent_runtimes"])
                if (runtimes and mode != "workspace-write") or (
                    mode == "workspace-write" and wd.read_only
                ):
                    raise MountPlanError("invalid managed Bridge scope")
                effective = replace(
                    effective,
                    agent_mode=mode,
                    agent_runtimes=runtimes,
                    repo_ops_enabled=scope["repo_ops_enabled"],
                )
            result.append(
                Workdir(
                    wd.alias,
                    wd.root,
                    wd.description,
                    wd.read_only,
                    policy=effective,
                    legacy_slot=item["slot"],
                )
            )
        if owner is not None and not any(
            w.agent_mode != "disabled" or w.policy.repo_ops_enabled for w in result
        ):
            raise MountPlanError("managed owned scope is empty")
        return WorkdirRegistry(result), settings.log_level
    except (UnicodeError, json.JSONDecodeError, NativeConfigError, TypeError):
        raise MountPlanError("invalid managed Core policy") from None


def _read_installed_projection() -> bytes:
    """Read one exact projected policy snapshot from the dedicated mount."""
    parent = CORE_POLICY.parent
    try:
        if str(parent) not in _mount_points() or not os.statvfs(parent).f_flag & os.ST_RDONLY:
            raise MountPlanError("managed Core policy directory is not a read-only mount")
        with open(CORE_POLICY, "rb", opener=_no_follow) as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise MountPlanError("managed Core policy file is not regular")
            raw = stream.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            raise MountPlanError("managed Core policy exceeds size limit")
        return raw
    except OSError:
        raise MountPlanError("managed Core policy unavailable") from None


def _load_installed_projection() -> tuple[WorkdirRegistry, str, str]:
    raw = _read_installed_projection()
    registry, level = load_core_projection(raw)
    return registry, level, hashlib.sha256(raw).hexdigest()


def load_installed_projection() -> tuple[WorkdirRegistry, str]:
    registry, level, _ = _load_installed_projection()
    return registry, level


def _no_follow(path: str, flags: int) -> int:
    return os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)


def _require_managed_policy_env(settings: Settings, env: Mapping[str, str], *, owned: bool) -> None:
    defaults = Settings()
    policy_fields = (
        "log_level",
        "allow_hidden",
        "disable_default_deny",
        "extra_deny_globs",
        "max_read_bytes",
        "max_read_lines",
        "max_write_bytes",
        "binary_transfer_enabled",
        "max_binary_transfer_bytes",
        "agent_mode",
        "agent_runtimes",
    )
    if (
        settings.agent_bridge_enabled != owned
        or (not owned and settings.linux_v0250_bridge_binding_file)
        or settings.file_ingress_enabled != (env.get("SERVERFS_FILE_INGRESS_ENABLED") == "true")
        or settings.file_ingress_socket
        or any(getattr(settings, key) != getattr(defaults, key) for key in policy_fields)
    ):
        raise MountPlanError("legacy policy or Bridge/sidecar conflicts with managed Core")
    for key, value in env.items():
        if key.startswith("WORKDIR_") and value.strip():
            if not (
                re.fullmatch(r"WORKDIR_[0-9]{2}_READ_ONLY", key) and value.strip().lower() == "true"
            ):
                raise MountPlanError("legacy workdir policy conflicts with managed Core")


def _require_revision(revision: str) -> None:
    from .managed_activation import ActivationError, require_activation

    try:
        require_activation(CORE_POLICY.parent, revision)
    except ActivationError:
        raise MountPlanError("managed Core generation is not authorized") from None


def managed_startup(
    settings: Settings, env: Mapping[str, str]
) -> tuple[Settings, WorkdirRegistry, str]:
    """Opt-in file-only startup, never fall back to a legacy policy on failure."""
    _require_managed_policy_env(settings, env, owned=False)
    registry, log_level, revision = _load_installed_projection()
    _require_revision(revision)
    return replace(settings, log_level=log_level), registry, revision


def managed_owned_startup(
    settings: Settings, env: Mapping[str, str]
) -> tuple[Settings, WorkdirRegistry, str, OwnedCoreIdentity]:
    """Consume a generation-bound Owned Core projection and exact private mounts."""
    _require_managed_policy_env(settings, env, owned=True)
    if (
        settings.linux_v0250_bridge_binding_file != str(OWNED_BINDING)
        or settings.agent_bridge_socket != str(OWNED_SOCKET)
        or settings.agent_lock_dir != str(OWNED_LOCKS)
    ):
        raise MountPlanError("managed owned endpoint differs from installed mount contract")
    try:
        mounts = _mount_points()
        for directory in (OWNED_BINDING.parent, OWNED_SOCKET.parent, OWNED_LOCKS):
            if str(directory) not in mounts or not os.statvfs(directory).f_flag & os.ST_RDONLY:
                raise MountPlanError("managed owned mount is not read-only")
        raw = _read_installed_projection()
        doc = json.loads(raw, object_pairs_hook=_pairs)
        owner = OwnedCoreIdentity(**doc["owner"])
        if owner.core_id != env.get("SERVERFS_LINUX_INSTANCE_ID") or owner.bridge_id != env.get(
            "SERVERFS_LINUX_BRIDGE_ID"
        ):
            raise MountPlanError("managed owned installation identity differs")
        registry, level = load_core_projection(raw, owner=owner)
        revision = hashlib.sha256(raw).hexdigest()
    except (OSError, ValueError, TypeError, KeyError):
        raise MountPlanError("managed owned projection or mounts are unverified") from None
    _require_revision(revision)
    return replace(settings, log_level=level), registry, revision, owner


def render_compose_overlay(plan: CoreMountPlan, policy_dir: Path) -> str:
    """Replace, not merge, legacy placeholder mounts using Compose !override.

    The policy directory is stable across restarts. Publication and validation
    of its contents are the host controller's responsibility. Compose treats
    dollar signs as interpolation even inside quoted scalars; escape them.
    Requires Docker Compose v2.24.4 or later.
    """
    if not policy_dir.is_absolute() or ".." in policy_dir.parts:
        raise MountPlanError("policy directory must be an absolute native path")
    mounts = plan.compose_mounts()
    mounts.append(
        {
            "type": "bind",
            "source": str(policy_dir),
            "target": str(CORE_POLICY.parent),
            "read_only": True,
            "bind": {"create_host_path": False},
        }
    )
    for mount in mounts:
        mount["source"] = mount["source"].replace("$", "$$")
    return (
        "services:\n"
        "  serverfs-mcp:\n"
        "    environment:\n"
        '      SERVERFS_CORE_POLICY_MODE: "managed-file-only"\n'
        "    volumes: !override "
        + json.dumps(mounts, ensure_ascii=True, separators=(",", ":"))
        + "\n"
    )


def _process_start_ticks(pid: int) -> int:
    try:
        # /proc/PID/stat field 22, after the parenthesized comm field.
        text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        return int(text.rsplit(")", 1)[1].split()[19])
    except (OSError, ValueError, IndexError):
        raise MountPlanError("managed Core process identity unavailable") from None


def publish_loaded_revision(revision: str) -> None:
    """Publish a local-only receipt on the Core's ephemeral tmpfs.

    PID 1 is the normal Docker Core entrypoint. A receipt from a prior
    container process cannot certify the next process; no fallback to disk
    policy. This is not proof of the HTTP listener or a completed restart.
    """
    if os.getpid() != 1 or not re.fullmatch(r"[0-9a-f]{64}", revision):
        raise MountPlanError("managed Core entrypoint identity invalid")
    try:
        lines = Path("/proc/self/mountinfo").read_text(encoding="utf-8").splitlines()
        tmpfs = any(
            line.split()[4] == "/tmp" and line.split(" - ", 1)[1].split()[0] == "tmpfs"
            for line in lines
        )
        if not tmpfs:
            raise MountPlanError("managed Core receipt requires private lifecycle tmpfs")
        record = {
            "schema": 1,
            "pid": 1,
            "start_ticks": _process_start_ticks(1),
            "revision": revision,
        }
        fd = os.open(LOADED_RECEIPT, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(record, stream, sort_keys=True, separators=(",", ":"))
            stream.flush()
    except (OSError, IndexError):
        raise MountPlanError("managed Core receipt publication failed") from None


def effective_revision() -> str | None:
    """Read the local receipt only if it still belongs to container PID 1."""
    try:
        with open(LOADED_RECEIPT, "rb", opener=_no_follow) as stream:
            info = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600
                or info.st_nlink != 1
                or not 0 < info.st_size <= 4096
            ):
                return None
            record = json.loads(stream.read(4097))
        if (
            not isinstance(record, dict)
            or set(record) != {"schema", "pid", "start_ticks", "revision"}
            or type(record["schema"]) is not int
            or record["schema"] != 1
            or type(record["pid"]) is not int
            or record["pid"] != 1
            or type(record["start_ticks"]) is not int
            or record["start_ticks"] != _process_start_ticks(1)
            or not isinstance(record["revision"], str)
            or not re.fullmatch(r"[0-9a-f]{64}", record["revision"])
        ):
            return None
        return record["revision"]
    except (OSError, ValueError, TypeError):
        return None
