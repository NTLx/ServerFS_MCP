"""Read-only Docker inventory for the named legacy signed-v2 attachment.

This is not an authorization, historical root or provider stop proof. A
migration coordinator must additionally prove owner registration, method
authority and quiescence, and repeat this snapshot under its lifecycle fence.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from .config import settings_from_env
from .instance_identity import InstanceIdentity, valid_id
from .instance_operator import LinuxOperator
from .linux_legacy_migration import LegacyMigrationError
from .managed_policy_input import _root_chain
from .workdirs import (
    ALIAS_RE,
    DISABLED_SENTINEL,
    SLOT_COUNT,
    _is_sentinel,
    _policy_for_slot,
    _validate_disabled_slot_overrides,
    parse_read_only,
)

_ID = re.compile(r"[0-9a-f]{64}\Z")
_SLOT = re.compile(r"/workdirs/(0[1-9]|1[0-6])\Z")
_SOCKET = "/run/serverfs-agent-bridge"
_LOCKS = "/run/serverfs-agent-locks"
_BINDING = "/run/serverfs-core-bridge-binding"


@dataclass(frozen=True)
class LegacyDockerAttachment:
    core_id: str
    container_id: str
    image_id: str
    mounts: tuple[tuple[str, Path, str], ...] = field(repr=False)
    record: dict = field(repr=False)
    root_identities: tuple[tuple[tuple[int, int], ...], ...] = field(repr=False)
    connectors: tuple[dict, ...] = field(repr=False)


def _env(record):
    pairs = [item.split("=", 1) for item in record["Config"]["Env"] or ()]
    env = dict(pairs)
    if len(env) != len(pairs):
        raise ValueError
    return env


def _overlaps(a: Path, b: Path) -> bool:
    return a == b or a in b.parents or b in a.parents


def _select(records, root, bridge_id):
    selected = {}
    for record in records:
        env = _env(record)
        mounts = record["Mounts"]
        related = env.get("SERVERFS_LINUX_BRIDGE_ID") == bridge_id
        related |= any(
            mount.get("Type") == "bind"
            and (
                _overlaps(Path(mount["Source"]), root)
                or _overlaps(Path(mount["Source"]).resolve(strict=False), root)
            )
            for mount in mounts
        )
        if not related:
            continue
        core = valid_id(env["SERVERFS_LINUX_INSTANCE_ID"])
        if core in {"default", bridge_id} or core in selected:
            raise ValueError
        labels = record["Config"]["Labels"]
        host, state = record["HostConfig"], record["State"]
        if (
            env.get("SERVERFS_LINUX_BRIDGE_ID") != bridge_id
            or env.get("SERVERFS_AGENT_BRIDGE_ENABLED") != "true"
            or env.get("SERVERFS_LINUX_V25_BRIDGE_BINDING_FILE")
            != _BINDING + "/core-bridge-binding.json"
            or env.get("SERVERFS_AGENT_BRIDGE_SOCKET") != _SOCKET + "/bridge.sock"
            or env.get("SERVERFS_AGENT_LOCK_DIR") != _LOCKS
            or "SERVERFS_CORE_POLICY_MODE" in env
            or labels.get("io.github.ntlx.serverfs.installation") is not None
            or labels.get("com.docker.compose.service") != "serverfs-mcp"
            or labels.get("com.docker.compose.project")
            != InstanceIdentity(core).linux_compose_project()
            or record["Config"]["User"] != f"{os.getuid()}:{os.getgid()}"
            or record["Config"]["Cmd"] != ["python", "-m", "serverfs_mcp"]
            or record["Config"].get("Entrypoint") not in (None, [])
            or host.get("Privileged") is not False
            or host.get("ReadonlyRootfs") is not True
            or host.get("CapAdd")
            or "ALL" not in (host.get("CapDrop") or [])
            or not {
                "no-new-privileges",
                "no-new-privileges:true",
                "no-new-privileges=true",
            }.intersection(host.get("SecurityOpt") or [])
            or host.get("Devices")
            or host.get("DeviceRequests")
            or host.get("DeviceCgroupRules")
            or host.get("VolumesFrom")
            or host.get("GroupAdd")
            or host.get("PidMode") not in (None, "")
            or host.get("IpcMode") not in (None, "", "private", "shareable")
            or host.get("NetworkMode") == "host"
            or (host.get("NetworkMode") or "").startswith("container:")
            or state.get("Status") != "exited"
            or state.get("Running") is not False
            or state.get("Pid") != 0
            or not _ID.fullmatch(record["Id"])
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", record["Image"])
        ):
            raise ValueError
        required = {
            _SOCKET: root / "bridge/run",
            _LOCKS: root / "bridge/locks",
            _BINDING: root / "core-bindings" / core,
        }
        slots = {}
        seen = set()
        identities = []
        private = _root_chain(root)
        # Docker may enumerate the same mounts in a different order per inspect.
        mounts = sorted(mounts, key=lambda mount: mount["Destination"])
        for mount in mounts:
            target = mount["Destination"]
            source = Path(mount["Source"])
            if target in seen or mount["Type"] != "bind" or type(mount["RW"]) is not bool:
                raise ValueError
            seen.add(target)
            if target in required:
                if mount["RW"] or source != required[target]:
                    raise ValueError
                identities.append(_root_chain(source))
            elif (match := _SLOT.fullmatch(target)) is not None:
                chain = _root_chain(source)
                if private[-1] in chain or chain[-1] in private:
                    raise ValueError
                slots[int(match.group(1))] = (source, mount["RW"])
                identities.append(chain)
            else:
                raise ValueError
        if not set(required) <= seen or set(slots) != set(range(1, SLOT_COUNT + 1)):
            raise ValueError
        settings = settings_from_env(env)
        aliases = set()
        attachments = []
        for slot, (source, writable) in sorted(slots.items()):
            prefix = f"WORKDIR_{slot:02d}_"
            alias = env.get(prefix + "ALIAS", "").strip()
            ro = parse_read_only(slot, env.get(prefix + "READ_ONLY", ""))
            sentinel = _is_sentinel(slot, source, source / DISABLED_SENTINEL, alias)
            if writable == ro:
                raise ValueError
            if not alias:
                if not sentinel or not ro:
                    raise ValueError
                _validate_disabled_slot_overrides(slot, env)
                continue
            if sentinel or alias in aliases or not ALIAS_RE.fullmatch(alias):
                raise ValueError
            aliases.add(alias)
            policy = _policy_for_slot(slot, env, settings)
            if policy.agent_mode != "disabled" or policy.repo_ops_enabled:
                attachments.append((alias, source, f"/workdirs/{slot:02d}"))
        if not attachments:
            raise ValueError
        # Include same-project Connectors even when they do not mount the
        # Bridge tree. A stopped Core alone does not prove its project idle.
        connectors = {}
        project = labels["com.docker.compose.project"]
        for peer in records:
            peer_labels = peer["Config"].get("Labels") or {}
            peer_project = peer_labels.get("com.docker.compose.project")
            if peer_project != project or peer["Id"] == record["Id"]:
                continue
            service = peer_labels.get("com.docker.compose.service")
            peer_state = peer["State"]
            if (
                service not in {"cloudflared", "openai-tunnel"}
                or service in connectors
                or peer_state.get("Status") != "exited"
                or peer_state.get("Running") is not False
                or peer_state.get("Pid") != 0
            ):
                raise ValueError
            connectors[service] = dict(
                peer, Mounts=sorted(peer["Mounts"], key=lambda mount: mount["Destination"])
            )
        selected[core] = LegacyDockerAttachment(
            core,
            record["Id"],
            record["Image"],
            tuple(attachments),
            dict(record, Mounts=mounts),
            tuple(identities),
            tuple(connectors[name] for name in sorted(connectors)),
        )
    if not 1 <= len(selected) <= 32:
        raise ValueError
    return tuple(selected[core] for core in sorted(selected))


def capture_stopped_legacy_docker_attachments(bridge_id: str) -> tuple[LegacyDockerAttachment, ...]:
    """Inspect every container on the existing local daemon, not a caller's Core list.

    Refuse ambiguous consumers of the owner tree, require stopped same-project
    Connectors, and repeat the inventory before returning. The snapshot is not
    a guarantee against later Docker mutations, other daemons, host processes,
    or automatic service-manager starts.
    """
    try:
        if valid_id(bridge_id) == "default" or os.getuid() == 0:
            raise ValueError
        root = Path.home() / ".config/serverfs-agent-bridge/instances" / bridge_id
        owner_identity = _root_chain(root)
        docker = LinuxOperator._docker

        def capture():
            ids = docker("ps", "-aq", "--no-trunc").splitlines()
            if (
                not 1 <= len(ids) <= 512
                or len(set(ids)) != len(ids)
                or any(not _ID.fullmatch(i) for i in ids)
            ):
                raise ValueError
            records = []
            for i in sorted(ids):
                rows = json.loads(docker("container", "inspect", i))
                if not isinstance(rows, list) or len(rows) != 1 or rows[0]["Id"] != i:
                    raise ValueError
                records.append(rows[0])
            selected = _select(records, root, bridge_id)
            for image in sorted({entry.image_id for entry in selected}):
                rows = json.loads(docker("image", "inspect", image))
                if (
                    not isinstance(rows, list)
                    or len(rows) != 1
                    or rows[0].get("Id") != image
                    or rows[0]
                    .get("Config", {})
                    .get("Labels", {})
                    .get("io.modelcontextprotocol.server.name")
                    != "io.github.NTLx/serverfs-mcp"
                ):
                    raise ValueError
            if _root_chain(root) != owner_identity:
                raise ValueError
            return selected

        first = capture()
        if capture() != first:
            raise ValueError
        return first
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError):
        raise LegacyMigrationError("legacy Docker attachment inventory is unverified") from None


def require_legacy_docker_attachments_inhibited(
    bridge_id: str, expected: tuple[LegacyDockerAttachment, ...]
) -> None:
    """Recheck the same stopped Docker topology during blocked publication.

    The local coordinator must hold its lifecycle exclusion and independently
    prove the old owner exited. Disable automatic Docker restart before
    capturing the publication snapshot; an exited container with a restart
    policy is not a durable inhibition witness. No Docker mutation here.
    """
    observed = capture_stopped_legacy_docker_attachments(bridge_id)
    if observed != expected:
        raise LegacyMigrationError("legacy Docker attachment inventory changed")
    for entry in observed:
        for record in (entry.record, *entry.connectors):
            if record.get("HostConfig", {}).get("RestartPolicy") != {
                "Name": "no",
                "MaximumRetryCount": 0,
            }:
                raise LegacyMigrationError("legacy Docker automatic restart is not inhibited")
