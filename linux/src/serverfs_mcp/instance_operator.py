"""Host-only lifecycle of explicitly staged named managed file-only Cores.

The fixed per-user installation directory contains deployment-only .env,
administrator serverfs.toml, private derived/ and generated compose.json.
No adoption of legacy projects, arbitrary Compose input, image pulls/builds,
Bridge/Connector/sidecar changes or remote management endpoints.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import secrets
import stat
import subprocess
import time
import urllib.error
import urllib.request
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path

from .agent_lifecycle import render_request_from_config
from .instance_identity import InstanceIdentity
from .linux_managed_connector import DEPLOYMENT_KEYS, installed_connectors, validate_deployment
from .linux_managed_core import (
    CoreMountPlan,
    MountBinding,
    MountPlanError,
    OwnedCoreIdentity,
    plan_file_core,
    plan_owned_core,
)
from .managed_activation import (
    ActivationChanged,
    ActivationError,
    apply_activation,
    apply_owned_activation,
    hold_activation,
    lock_active,
    owner_generation_revision,
    read_record,
    read_shared_probe_token,
    require_shared_owner_commit_admission,
    require_shared_topology,
)
from .managed_http_probe import verify_file_core
from .managed_operator import (
    OperatorRefusal,
    _error,
    capability_diff_result,
    preview_result,
    run_operator,
)
from .managed_policy_input import _directory, _stamp, capture_candidate
from .native_config import NativeConfigError

_SERVICE = "serverfs-mcp"
_INGRESS = "serverfs-file-ingress"
_OWNER = "io.github.ntlx.serverfs.installation"
_SLOTS = "io.github.ntlx.serverfs.mount-identities"
_PROJECT = "com.docker.compose.project"
_SOCKET = Path("/run/docker.sock")
_LIMIT = 1024 * 1024


def _private_bytes(directory: Path, name: str, *, mode: int = 0o600) -> bytes:
    with _directory(directory) as parent:
        return _private_bytes_at(parent, name, mode=mode)


def _private_bytes_at(parent: int, name: str, *, mode: int = 0o600) -> bytes:
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_uid != os.getuid()
            or stat.S_IMODE(before.st_mode) != mode
            or before.st_nlink != 1
            or not 0 < before.st_size <= _LIMIT
        ):
            raise OperatorRefusal("PRIVATE_INPUT_UNSAFE")
        raw = stream.read(_LIMIT + 1)
        after = os.fstat(stream.fileno())
        named = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if (
            len(raw) != before.st_size
            or _stamp(before) != _stamp(after)
            or _stamp(after) != _stamp(named)
        ):
            raise OperatorRefusal("CONFIG_CHANGED", 5)
        return raw


def _publish(directory: Path, name: str, raw: bytes) -> None:
    if not 0 < len(raw) <= _LIMIT:
        raise OperatorRefusal("PRIVATE_INPUT_UNSAFE")
    with _directory(directory) as parent:

        def current_directory():
            with _directory(directory) as current:
                a, b = os.fstat(parent), os.fstat(current)
                if (a.st_dev, a.st_ino) != (b.st_dev, b.st_ino):
                    raise OperatorRefusal("CONFIG_CHANGED", 5)

        def previous_bytes():
            try:
                return _private_bytes_at(parent, name)
            except FileNotFoundError:
                return None

        previous = previous_bytes()
        temporary = ".derived-" + secrets.token_hex(16)
        fd = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=parent,
        )
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            current_directory()
            if previous_bytes() != previous or _private_bytes_at(parent, temporary) != raw:
                raise OperatorRefusal("CONFIG_CHANGED", 5)
            os.replace(temporary, name, src_dir_fd=parent, dst_dir_fd=parent)
            os.fsync(parent)
            current_directory()
            if _private_bytes_at(parent, name) != raw:
                raise ActivationError("derived publication not verified")
        finally:
            try:
                os.unlink(temporary, dir_fd=parent)
            except FileNotFoundError:
                pass


def _deployment(raw: bytes) -> dict[str, str]:
    """Strict non-interpolating deployment input; credentials never printed."""
    keys = {
        "SERVERFS_INSTALLATION_ID": r"[0-9a-f]{32}",
        "SERVERFS_IMAGE_ID": r"sha256:[0-9a-f]{64}",
        "SERVERFS_HTTP_PUBLISH_PORT": r"[1-9][0-9]{0,4}",
        "SERVERFS_HTTP_API_KEY": r"[A-Za-z0-9_-]{32,128}",
        "SERVERFS_HTTP_INTERNAL_ORIGIN_ENABLED": r"true",
        "SERVERFS_BRIDGE_ID": r"[a-z0-9](?:[a-z0-9-]{0,30}[a-z0-9])?",
        "SERVERFS_BRIDGE_MODE": r"owned|shared",
        "SERVERFS_FILE_INGRESS_ENABLED": r"true|false",
        "SERVERFS_FILE_INGRESS_ALLOWED_HOSTS": r"[A-Za-z0-9.-]+(?:,[A-Za-z0-9.-]+)*",
        "SERVERFS_FILE_INGRESS_ALLOW_OPENAI_BLOB_HOSTS": r"true|false",
        "SERVERFS_FILE_INGRESS_MAX_BYTES": r"[1-9][0-9]{0,9}",
        "SERVERFS_FILE_INGRESS_FETCH_TIMEOUT_SECONDS": r"[1-9][0-9]{0,2}",
        "SERVERFS_FILE_INGRESS_MAX_REDIRECTS": r"[1-9][0-9]?",
        **DEPLOYMENT_KEYS,
    }
    ingress_keys = {key for key in keys if key.startswith("SERVERFS_FILE_INGRESS_")}
    result = {}
    try:
        for line in raw.decode("utf-8").splitlines():
            if not line or line.startswith("#"):
                continue
            key, value = line.split("=", 1)
            if key not in keys or key in result or not re.fullmatch(keys[key], value):
                raise ValueError
            result[key] = value
        if (
            not (
                set(keys)
                - {
                    "SERVERFS_BRIDGE_ID",
                    "SERVERFS_BRIDGE_MODE",
                    "SERVERFS_HTTP_INTERNAL_ORIGIN_ENABLED",
                }
                - set(DEPLOYMENT_KEYS)
                - ingress_keys
            )
            <= set(result)
            or ("SERVERFS_BRIDGE_MODE" in result and "SERVERFS_BRIDGE_ID" not in result)
            or int(result["SERVERFS_HTTP_PUBLISH_PORT"]) > 65535
        ):
            raise ValueError
        if result.get("SERVERFS_FILE_INGRESS_ENABLED") == "true":
            from .file_ingress import settings_from_env

            settings_from_env(result)
        elif (ingress_keys - {"SERVERFS_FILE_INGRESS_ENABLED"}) & result.keys():
            raise ValueError
        validate_deployment(result)
    except (UnicodeError, ValueError):
        raise OperatorRefusal("PRIVATE_INPUT_UNSAFE") from None
    return result


def _slots(plan: CoreMountPlan) -> str:
    return json.dumps(
        {str(item.slot): list(item.root_id) for item in plan.bindings},
        sort_keys=True,
        separators=(",", ":"),
    )


def _owner_release(bridge_id, name=None):
    """Pin an existing private release; never resolve a supplied arbitrary path."""
    from .instance_identity import valid_id

    valid_id(bridge_id)
    if bridge_id == "default":
        raise OperatorRefusal("OWNER_AUTH_REQUIRED")
    app = Path.home() / ".local/share/serverfs-agent-bridge/instances" / bridge_id
    with _directory(app), _directory(app / "releases"):
        pass
    current = app / "current"
    if not current.is_symlink():
        raise ValueError
    if name is None:
        release = current.resolve(strict=True)
    else:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}", name):
            raise ValueError
        release = app / "releases" / name
    if release.parent != app / "releases" or release.resolve(strict=True) != release:
        raise ValueError
    with _directory(release):
        pass
    marker = release / ".serverfs-release-ready"
    info = marker.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_nlink != 1
        or stat.S_IMODE(info.st_mode) != 0o400
        or not 0 < info.st_size <= 4096
        or json.loads(marker.read_text()) != {"bridge_id": bridge_id, "release": release.name}
    ):
        raise ValueError
    worker = release / ".venv/bin/python"
    if not worker.is_file() or not os.access(worker, os.X_OK):
        raise ValueError
    return release


def _installed_owner_worker(
    bridge_id, module, arguments, payload, *, timeout=25, forward_release=None
):
    """Invoke the selected release, or the exact staged Shared upgrade worker."""
    if module not in {
        "serverfs_agent_bridge.linux_managed_owner_update",
        "serverfs_agent_bridge.linux_managed_shared_update",
    }:
        raise OperatorRefusal("OWNER_AUTH_REQUIRED")
    selected = _owner_release(bridge_id)
    release = selected
    if forward_release is not None:
        action = arguments[0] if arguments else None
        shared = module == "serverfs_agent_bridge.linux_managed_shared_update"
        if (
            action not in {"inspect-upgrade", "apply-upgrade"}
            or (shared and len(arguments) != 1)
            or (not shared and (len(arguments) != 3 or arguments[1] != "--core-id"))
            or payload.get("previous_release") != selected.name
            or payload.get("release") != forward_release
        ):
            raise OperatorRefusal("OWNER_AUTH_REQUIRED")
        release = _owner_release(bridge_id, forward_release)
        if release == selected:
            raise OperatorRefusal("OWNER_AUTH_REQUIRED")
    worker = release / ".venv/bin/python"
    env = {
        k: os.environ[k]
        for k in ("PATH", "HOME", "USER", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")
        if k in os.environ
    }
    proc = subprocess.run(
        [
            str(worker),
            "-I",
            "-B",
            "-m",
            module,
            *arguments,
            "--bridge-id",
            bridge_id,
        ],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
        cwd=release,
        check=False,
    )
    # A failed upgrade may have selected the candidate before failing;
    # the manager must fence the topology, never restore the old pointer.
    expected = selected if arguments and arguments[0] == "inspect-upgrade" else release
    if _owner_release(bridge_id) != expected:
        raise ValueError
    if (
        module == "serverfs_agent_bridge.linux_managed_owner_update"
        and arguments
        and arguments[0] == "preview"
    ):
        from .managed_operator import preview_task_state_refusal

        refusal = preview_task_state_refusal(proc.returncode, proc.stdout)
        if refusal is not None:
            raise refusal
    if proc.returncode or not 0 < len(proc.stdout) <= 16384:
        raise ValueError
    return json.loads(proc.stdout)


class LinuxOperator:
    def __init__(self, target: str, *, base: Path | None = None):
        self.identity = InstanceIdentity(instance_id=target)
        self.project = self.identity.linux_compose_project()
        self.base = base if base is not None else Path.home() / ".config/serverfs/instances"
        self.root = self.base / target
        self.derived = self.root / "derived"
        if os.getuid() == 0:
            raise OperatorRefusal("PRIVATE_INPUT_UNSAFE")
        try:
            self.raw = _private_bytes(self.root, ".env")
            self.deployment = _deployment(self.raw)
            with _directory(self.derived):
                pass
        except FileNotFoundError:
            raise OperatorRefusal("COMPONENT_NOT_INSTALLED") from None
        self.owner = self.deployment["SERVERFS_INSTALLATION_ID"]
        self.image = self.deployment["SERVERFS_IMAGE_ID"]
        self.port = int(self.deployment["SERVERFS_HTTP_PUBLISH_PORT"])
        self.user = f"{os.getuid()}:{os.getgid()}"
        self.ingress = self.deployment.get("SERVERFS_FILE_INGRESS_ENABLED") == "true"
        self.connectors = installed_connectors(self.deployment, self.root)
        self.bridge_id = self.deployment.get("SERVERFS_BRIDGE_ID")
        self.bridge_mode = self.deployment.get("SERVERFS_BRIDGE_MODE", "owned")
        if self.bridge_id in (target, "default"):
            raise OperatorRefusal("OWNER_AUTH_REQUIRED")
        self.bridge_root = (
            Path.home() / ".config/serverfs-agent-bridge/instances" / self.bridge_id
            if self.bridge_id is not None
            else None
        )

    def _bridge_mounts(self, *, enabled=True):
        if self.bridge_root is None or not enabled:
            return {}
        return {
            "/run/serverfs-agent-bridge": self.bridge_root / "bridge/run",
            "/run/serverfs-agent-locks": self.bridge_root / "bridge/locks",
            "/run/serverfs-core-bridge-binding": self.bridge_root
            / "core-bindings"
            / self.identity.instance_id,
        }

    def _bridge_environment(self, *, enabled=True):
        if self.bridge_id is None or not enabled:
            return {}
        return {
            "SERVERFS_AGENT_BRIDGE_ENABLED": "true",
            "SERVERFS_LINUX_INSTANCE_ID": self.identity.instance_id,
            "SERVERFS_LINUX_BRIDGE_ID": self.bridge_id,
            "SERVERFS_LINUX_V25_BRIDGE_BINDING_FILE": (
                "/run/serverfs-core-bridge-binding/core-bridge-binding.json"
            ),
            "SERVERFS_AGENT_BRIDGE_SOCKET": "/run/serverfs-agent-bridge/bridge.sock",
            "SERVERFS_AGENT_LOCK_DIR": "/run/serverfs-agent-locks",
        }

    def _plan_mode(self, plan):
        return (
            "managed-" + self.bridge_mode
            if json.loads(plan.payload)["schema"] == 2
            else "managed-file-only"
        )

    def _record_mode(self, record):
        env = dict(item.split("=", 1) for item in record["Config"].get("Env", []) if "=" in item)
        mode = env.get("SERVERFS_CORE_POLICY_MODE")
        if mode == "managed-file-only" and self.bridge_mode != "shared":
            return mode
        if mode == "managed-" + self.bridge_mode and self.bridge_id is not None:
            return mode
        raise OperatorRefusal("OWNER_AUTH_REQUIRED")

    def _attachment(self, candidate, *, observation_only=False, previous=None):
        if self.bridge_id is None:
            return None
        if self.bridge_mode == "shared" and (
            not candidate.settings.bridge_required
            or not any(
                workdir.agent_mode != "disabled" or workdir.policy.repo_ops_enabled
                for workdir in candidate.workdirs
            )
        ):
            raise OperatorRefusal("OWNER_AUTH_REQUIRED")
        if previous is None:
            previous = self._previous(self._container())
        # Slot assignment is owned by the Core mount planner, not by the
        # Bridge. A placeholder generation changes no mount allocation.
        if candidate.settings.bridge_required:
            plan = plan_owned_core(
                candidate,
                previous,
                owner=OwnedCoreIdentity(self.identity.instance_id, self.bridge_id, "0" * 32),
            )
            request = render_request_from_config(candidate.workdirs, candidate.settings)
        else:
            plan = plan_file_core(candidate, previous)
            request = None
        receipt = self._owner_worker(
            "inspect-shared"
            if self.bridge_mode == "shared"
            else "preview"
            if observation_only
            else "prepare",
            {"request": request, "slots": self._owner_slots(candidate, plan)},
        )
        if self.bridge_mode == "shared" and (
            "next_generation" in receipt
            or not receipt["slots"]
            or not self._signed_owner_ready(receipt["generation"], receipt["slots"])
        ):
            raise OperatorRefusal("OWNER_AUTH_REQUIRED")
        if self.bridge_mode == "shared":
            revision = owner_generation_revision(receipt["generation"])
            try:
                marker = require_shared_topology(
                    self.bridge_root / "bridge/run", self.identity.instance_id, revision
                )
                if (
                    require_shared_owner_commit_admission(
                        self.bridge_root / "bridge/run",
                        self.bridge_root / "bridge/state",
                        revision,
                    )
                    != marker
                ):
                    raise ActivationError("Shared topology changed")
            except (ActivationError, OSError):
                raise OperatorRefusal("OWNER_AUTH_REQUIRED") from None
        return receipt

    @staticmethod
    def _owner_slots(candidate, plan):
        enabled = {
            w.alias
            for w in candidate.workdirs
            if w.agent_mode != "disabled" or w.policy.repo_ops_enabled
        }
        return {item.alias: item.target for item in plan.bindings if item.alias in enabled}

    def _owner_worker(self, action, payload):
        """Ask the selected installed Bridge interpreter, never the source checkout."""
        if (
            self.bridge_id is None
            or (self.bridge_mode == "shared" and action != "inspect-shared")
            or (self.bridge_mode != "shared" and action == "inspect-shared")
        ):
            raise OperatorRefusal("OWNER_AUTH_REQUIRED")
        try:
            receipt = _installed_owner_worker(
                self.bridge_id,
                "serverfs_agent_bridge.linux_managed_owner_update",
                [action, "--core-id", self.identity.instance_id],
                payload,
                timeout=100 if action in {"apply", "start", "start-staged", "stop"} else 25,
            )
            if action in {"apply", "start", "start-staged", "stop"}:
                if receipt != {"state": "published" if action == "apply" else action}:
                    raise ValueError
                return receipt
            fields = {"generation", "slots", "revision", "invocation"}
            if action in {"prepare", "preview"} and "next_generation" in receipt:
                fields.add("next_generation")
                if "next_slots" in receipt:
                    fields.add("next_slots")
                if not re.fullmatch(r"[0-9a-f]{32}", receipt["next_generation"]):
                    raise ValueError
            if (
                set(receipt) != fields
                or not isinstance(receipt["slots"], dict)
                or not re.fullmatch(r"[0-9a-f]{32}", receipt["generation"])
                or not re.fullmatch(r"[0-9a-f]{64}", receipt["revision"])
                or (
                    bool(receipt["slots"])
                    and action != "inspect-staged"
                    and (
                        not isinstance(receipt["invocation"], str)
                        or not re.fullmatch(r"[0-9a-f]{32}", receipt["invocation"])
                    )
                )
                or (
                    (not receipt["slots"] or action == "inspect-staged")
                    and receipt["invocation"] is not None
                )
            ):
                raise ValueError
            if "next_slots" in receipt:
                slots = receipt["next_slots"]
                if (
                    action not in {"prepare", "preview"}
                    or "next_generation" not in receipt
                    or not isinstance(slots, dict)
                    or slots == receipt["slots"]
                    or any(
                        not isinstance(alias, str)
                        or not isinstance(target, str)
                        or not re.fullmatch(r"/workdirs/(0[1-9]|1[0-6])", target)
                        for alias, target in slots.items()
                    )
                    or len(set(slots.values())) != len(slots)
                    or any(
                        slots[alias] != receipt["slots"][alias]
                        for alias in slots.keys() & receipt["slots"].keys()
                    )
                ):
                    raise ValueError
            return receipt
        except OperatorRefusal as exc:
            if action == "preview" and exc.reason in {
                "ACTIVE_TASK_CONFLICT",
                "DURABLE_TASK_STATE_BLOCKED",
            }:
                raise
            raise OperatorRefusal("OWNER_AUTH_REQUIRED") from None
        except Exception:  # noqa: BLE001 - no native or private policy diagnostics
            raise OperatorRefusal("OWNER_AUTH_REQUIRED") from None

    def _signed_owner_clients(self, generation, slots, *, verify_rpc=True):
        from .core_bridge_client_v2 import CoreBridgeClientV2
        from .linux_v0250_core_binding import verify_linux_core_client

        try:
            directory = self.bridge_root / "core-bindings" / self.identity.instance_id
            raw = _private_bytes(directory, "core-bridge-binding.json", mode=0o400)
            binding = json.loads(raw)
            if (
                binding["schema_version"] != 3
                or binding["generation"] != generation
                or binding["core_id"] != self.identity.instance_id
                or binding["instance_id"] != self.identity.instance_id
                or binding["bridge_id"] != self.bridge_id
                or {entry["alias"]: entry["workdir_path"] for entry in binding["workdirs"]} != slots
            ):
                return None
            socket = self.bridge_root / "bridge/run/bridge.sock"
            clients = {
                entry["alias"]: CoreBridgeClientV2(
                    socket,
                    bridge_id=self.bridge_id,
                    core_id=self.identity.instance_id,
                    key_id=binding["key_id"],
                    secret=bytes.fromhex(binding["secret_hex"]),
                    workdir_alias=entry["alias"],
                    policy_revision=entry["policy_revision"],
                    managed_generation=generation,
                    timeout_seconds=3,
                )
                for entry in binding["workdirs"]
            }
            if verify_rpc:
                asyncio.run(verify_linux_core_client(clients, socket, timeout_seconds=10))
            if _private_bytes(directory, "core-bridge-binding.json", mode=0o400) != raw:
                return None
            return clients
        except Exception:  # noqa: BLE001 - signed IPC failure is private
            return None

    def _signed_owner_ready(self, generation, slots):
        return self._signed_owner_clients(generation, slots) is not None

    def _plan_candidate(self, candidate, previous, attachment):
        if attachment is None:
            return plan_file_core(candidate, previous)
        old_slots = attachment["slots"]
        next_slots = attachment.get("next_slots", old_slots)
        if next_slots:
            owner = OwnedCoreIdentity(
                self.identity.instance_id,
                self.bridge_id,
                attachment.get("next_generation", attachment["generation"]),
            )
            plan = plan_owned_core(candidate, previous, owner=owner)
        else:
            plan = plan_file_core(candidate, previous)
        if bool(old_slots) != bool(next_slots):
            plan = replace(plan, recreate_core=True)
        expected = self._owner_slots(candidate, plan)
        if (
            not previous
            or expected != next_slots
            or any(
                old_slots[alias] != next_slots[alias]
                for alias in old_slots.keys() & next_slots.keys()
            )
            or (next_slots != old_slots and "next_generation" not in attachment)
        ):
            raise OperatorRefusal("OWNER_AUTH_REQUIRED")
        old = {x.alias: x for x in previous}
        new = {x.alias: x for x in plan.bindings}
        if len(old) != len(previous) or len(new) != len(plan.bindings):
            raise OperatorRefusal("OWNER_AUTH_REQUIRED")

        def identity(binding):
            return binding.slot, binding.source, binding.root_id

        # Every Bridge-owned alias stays on the same native object and slot.
        # A Core-only change must not create another path to that writer,
        # even through a parent, child, or another name for the same root.
        for alias, target in old_slots.items():
            if alias not in old or old[alias].target != target:
                raise OperatorRefusal("OWNER_AUTH_REQUIRED")
            if alias not in next_slots:
                # Revocation may remove the mount, or leave the same root
                # exposed as an ordinary read-only file directory.
                if alias in new and (
                    (old[alias].read_only and not new[alias].read_only)
                    or identity(old[alias]) != identity(new[alias])
                ):
                    raise OperatorRefusal("OWNER_AUTH_REQUIRED")
                continue
            if (
                alias not in new
                or identity(old[alias]) != identity(new[alias])
                or (old[alias].read_only and not new[alias].read_only)
                or (
                    "next_generation" not in attachment
                    and old[alias].read_only != new[alias].read_only
                )
            ):
                raise OperatorRefusal("OWNER_AUTH_REQUIRED")
        for alias in next_slots.keys() - old_slots.keys():
            wd = next(w for w in candidate.workdirs if w.alias == alias)
            if not wd.read_only or wd.agent_runtimes or wd.policy.repo_ops_enabled:
                raise OperatorRefusal("OWNER_AUTH_REQUIRED")
        chains = {
            wd.alias: chain
            for wd, chain in zip(candidate.workdirs, candidate.root_chains, strict=True)
        }
        for alias in next_slots:
            for other, chain in chains.items():
                if other != alias and (chains[alias][-1] in chain or chain[-1] in chains[alias]):
                    raise OperatorRefusal("ROOT_CONFLICT")

        # Independent file-only slots can be added, removed, renamed or
        # replaced read-only without interrupting the owner. New writers
        # still require an independently verified cross-instance inventory.
        for alias, binding in new.items():
            if alias not in next_slots and not binding.read_only:
                prior = old.get(alias)
                if prior is None or prior.read_only or identity(prior) != identity(binding):
                    raise OperatorRefusal("OWNER_AUTH_REQUIRED")
        return plan

    def config_path(self):
        return self.root / "serverfs.toml"

    @staticmethod
    def _docker(*args: str, timeout: int = 45, input_text: str | None = None) -> str:
        if not stat.S_ISSOCK(_SOCKET.stat().st_mode):
            raise OperatorRefusal("NOT_VERIFIED")
        env = {key: os.environ[key] for key in ("PATH", "HOME", "USER") if key in os.environ}
        try:
            result = subprocess.run(
                ["docker", "--host", f"unix://{_SOCKET}", *args],
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
                input=input_text,
            )
        except (OSError, subprocess.SubprocessError):
            raise OperatorRefusal("NOT_VERIFIED") from None
        if result.returncode != 0:
            raise OperatorRefusal("NOT_VERIFIED")
        return result.stdout.strip()

    def _one(self, *args: str) -> dict:
        records = json.loads(self._docker(*args))
        if not isinstance(records, list) or len(records) != 1 or not isinstance(records[0], dict):
            raise OperatorRefusal("NOT_VERIFIED")
        return records[0]

    def _image_check(self):
        info = self._one("image", "inspect", self.image)
        if (
            info.get("Id") != self.image
            or info.get("Config", {}).get("Labels", {}).get("io.modelcontextprotocol.server.name")
            != "io.github.NTLx/serverfs-mcp"
        ):
            raise OperatorRefusal("NOT_VERIFIED")

    def _core_networks(self):
        return (
            {"default"}
            | ({"file_ingress"} if self.ingress else set())
            | {connector.origin for connector in self.connectors.values()}
        )

    def _allowed_hosts(self):
        hosts = [f"127.0.0.1:{self.port}"]
        if (
            self.connectors
            or self.deployment.get("SERVERFS_HTTP_INTERNAL_ORIGIN_ENABLED") == "true"
        ):
            hosts.append("serverfs-mcp:8000")
        for connector in self.connectors.values():
            hosts.extend(connector.hosts)
        return ",".join(hosts)

    def _connector_identity(self, records=None):
        if not self.connectors:
            return {}
        records = self._project_records() if records is None else records
        result = {}
        for service, connector in self.connectors.items():
            inputs = connector.private_inputs(
                _private_bytes, self.deployment["SERVERFS_HTTP_API_KEY"]
            )
            image = self._one("image", "inspect", connector.image)
            if image.get("Id") != connector.image:
                raise OperatorRefusal("NOT_VERIFIED")
            record = records.get(service)
            identity = (
                None
                if record is None
                else connector.check_record(
                    record,
                    project=self.project,
                    user=self.user,
                    image_environment=image.get("Config", {}).get("Env") or [],
                )
            )
            # Compare private inputs without retaining credential bytes.
            result[service] = identity, tuple(hashlib.sha256(raw).digest() for raw in inputs)
        return result

    def _network_check(self):
        if self.ingress or self.connectors:
            expected = {"default": False}
            if self.ingress:
                expected.update({"file_ingress": True, "ingress_egress": False})
            for connector in self.connectors.values():
                expected.update({connector.origin: True, connector.egress: False})
            names = set(self._docker("network", "ls", "--format", "{{.Name}}").splitlines())
            ids = self._docker(
                "network", "ls", "-q", "--filter", f"label={_PROJECT}={self.project}"
            ).splitlines()
            seen = set()
            records = self._project_records()
            membership = {
                _SERVICE: self._core_networks(),
                _INGRESS: {"file_ingress", "ingress_egress"},
                **{
                    service: {connector.origin, connector.egress}
                    for service, connector in self.connectors.items()
                },
            }
            for network_id in ids:
                record = self._one("network", "inspect", network_id)
                labels = record.get("Labels", {})
                key = labels.get("com.docker.compose.network")
                if (
                    key not in expected
                    or key in seen
                    or record.get("Name") != f"{self.project}_{key}"
                    or labels.get(_OWNER) != self.owner
                    or labels.get(_PROJECT) != self.project
                    or record.get("Internal") is not expected[key]
                    or record.get("Driver") != "bridge"
                    or set(record.get("Containers") or {})
                    - {row["Id"] for service, row in records.items() if key in membership[service]}
                ):
                    raise OperatorRefusal("OWNER_AUTH_REQUIRED")
                seen.add(key)
            if seen != {key for key in expected if f"{self.project}_{key}" in names}:
                raise OperatorRefusal("OWNER_AUTH_REQUIRED")
            return
        expected = self.project + "_default"
        names = self._docker("network", "ls", "--format", "{{.Name}}").splitlines()
        ids = self._docker(
            "network", "ls", "-q", "--filter", f"label={_PROJECT}={self.project}"
        ).splitlines()
        if len(ids) > 1 or (expected in names) != bool(ids):
            raise OperatorRefusal("OWNER_AUTH_REQUIRED")
        if ids:
            network = self._one("network", "inspect", ids[0])
            labels = network.get("Labels", {})
            if (
                network.get("Name") != expected
                or labels.get(_OWNER) != self.owner
                or labels.get(_PROJECT) != self.project
            ):
                raise OperatorRefusal("OWNER_AUTH_REQUIRED")

    def _project_records(self):
        ids = self._docker("ps", "-aq", "--filter", f"label={_PROJECT}={self.project}").splitlines()
        allowed = {_SERVICE, _INGRESS} if self.ingress else {_SERVICE}
        allowed.update(self.connectors)
        if len(ids) > len(allowed):
            raise OperatorRefusal("OWNER_AUTH_REQUIRED")
        records = {}
        for container_id in ids:
            record = self._one("inspect", container_id)
            labels = record["Config"]["Labels"]
            service = labels.get("com.docker.compose.service")
            if (
                service not in allowed
                or service in records
                or labels.get(_PROJECT) != self.project
                or labels.get(_OWNER) != self.owner
            ):
                raise OperatorRefusal("OWNER_AUTH_REQUIRED")
            records[service] = record
        return records

    def _ingress_environment(self):
        return {
            key: value
            for key, value in self.deployment.items()
            if key.startswith("SERVERFS_FILE_INGRESS_") and key != "SERVERFS_FILE_INGRESS_ENABLED"
        } | {"SERVERFS_FILE_INGRESS_PORT": "8081"}

    def _ingress_record(self, records=None):
        if not self.ingress:
            return None
        record = (self._project_records() if records is None else records).get(_INGRESS)
        if record is None:
            return None
        from .file_ingress import settings_from_env

        cfg, host = record["Config"], record["HostConfig"]
        env = dict(item.split("=", 1) for item in cfg["Env"] if "=" in item)
        try:
            if settings_from_env(env) != settings_from_env(self._ingress_environment()):
                raise ValueError
        except ValueError:
            raise OperatorRefusal("OWNER_AUTH_REQUIRED") from None
        networks = {f"{self.project}_{name}" for name in ("file_ingress", "ingress_egress")}
        if (
            record.get("Image") != self.image
            or cfg.get("User") != self.user
            or cfg.get("Cmd") != ["python", "-m", "serverfs_mcp.file_ingress"]
            or cfg.get("Entrypoint") not in (None, [])
            or host.get("Privileged") is not False
            or host.get("ReadonlyRootfs") is not True
            or host.get("CapAdd")
            or "ALL" not in (host.get("CapDrop") or [])
            or not any(v.startswith("no-new-privileges") for v in host.get("SecurityOpt") or [])
            or host.get("PortBindings")
            or record.get("Mounts")
            or host.get("Devices")
            or host.get("DeviceRequests")
            or host.get("PidMode") not in (None, "")
            or host.get("IpcMode") == "host"
            or host.get("RestartPolicy", {}).get("Name") != "unless-stopped"
            or host.get("NetworkMode") not in networks
            or set(record["NetworkSettings"]["Networks"]) != networks
            or any(env.get(key) != value for key, value in self._ingress_environment().items())
            or any(
                value
                and (
                    key.startswith(("WORKDIR_", "SERVERFS_AGENT_", "CONTROL_PLANE_"))
                    or key == "SERVERFS_HTTP_API_KEY"
                )
                for key, value in env.items()
            )
        ):
            raise OperatorRefusal("OWNER_AUTH_REQUIRED")
        return record

    def _container(self) -> dict | None:
        records = self._project_records()
        self._ingress_record(records)
        self._connector_identity(records)
        return self._core_record(records)

    def _core_record(self, records) -> dict | None:
        """Verify the selected Core independently of its peer images.

        Normal lifecycle inspection uses _container; the fenced upgrade
        transaction needs to verify each member of a mixed-version pair.
        """
        record = records.get(_SERVICE)
        if record is None:
            return None
        config, host = record["Config"], record["HostConfig"]
        labels = config["Labels"]
        if (
            labels.get(_PROJECT) != self.project
            or labels.get("com.docker.compose.service") != _SERVICE
            or labels.get(_OWNER) != self.owner
            or record.get("Image") != self.image
            or config.get("User") != self.user
            or config.get("Cmd") != ["python", "-m", "serverfs_mcp"]
            or config.get("Entrypoint") not in (None, [])
            or host.get("Privileged") is not False
            or host.get("ReadonlyRootfs") is not True
            or host.get("CapAdd")
            or "ALL" not in (host.get("CapDrop") or [])
            or not any(
                value.startswith("no-new-privileges") for value in host.get("SecurityOpt") or []
            )
            or host.get("PortBindings")
            != {"8000/tcp": [{"HostIp": "127.0.0.1", "HostPort": str(self.port)}]}
            or host.get("NetworkMode")
            not in {f"{self.project}_{name}" for name in self._core_networks()}
            or host.get("Devices")
            or host.get("DeviceRequests")
            or host.get("PidMode") not in (None, "")
            or host.get("IpcMode") == "host"
            or host.get("RestartPolicy", {}).get("Name") != "unless-stopped"
        ):
            raise OperatorRefusal("OWNER_AUTH_REQUIRED")
        env = dict(item.split("=", 1) for item in config["Env"] if "=" in item)
        active = self._record_mode(record) != "managed-file-only"
        bridge_env = self._bridge_environment()
        if (
            (active and any(env.get(key) != value for key, value in bridge_env.items()))
            or (not active and any(key in env for key in bridge_env))
            or env.get("SERVERFS_HTTP_API_KEY") != self.deployment["SERVERFS_HTTP_API_KEY"]
            or env.get("SERVERFS_HTTP_ALLOWED_HOSTS") != self._allowed_hosts()
            or any(key.startswith("WORKDIR_") for key in env)
            or (env.get("SERVERFS_FILE_INGRESS_ENABLED") == "true") != self.ingress
            or (
                (self.ingress or self.connectors)
                and set(record["NetworkSettings"]["Networks"])
                != {f"{self.project}_{name}" for name in self._core_networks()}
            )
        ):
            raise OperatorRefusal("OWNER_AUTH_REQUIRED")
        return record

    def _missing_previous(self):
        from .linux_legacy_migration import LegacyMigrationError, read_migration_slots

        try:
            return read_migration_slots(self.root, bridge_id=self.bridge_id, image=self.image), None
        except LegacyMigrationError:
            from .linux_managed_upgrade import recover_migrated_file_slots

            recovery = recover_migrated_file_slots(self)
            return recovery.bindings, recovery

    def _previous(self, record: dict | None) -> tuple[MountBinding, ...]:
        if record is None:
            return self._missing_previous()[0]
        try:
            identities = json.loads(record["Config"]["Labels"][_SLOTS])
            mounts = {item["Destination"]: item for item in record["Mounts"]}
            if len(mounts) != len(record["Mounts"]):
                raise ValueError
            policy = mounts.pop("/run/serverfs-policy")
            if policy["Type"] != "bind" or policy["RW"] or policy["Source"] != str(self.derived):
                raise ValueError
            active = self._record_mode(record) != "managed-file-only"
            for target, source in self._bridge_mounts(enabled=active).items():
                mount = mounts.pop(target)
                if (
                    mount["Type"] != "bind"
                    or mount["RW"] is not False
                    or mount["Source"] != str(source)
                ):
                    raise ValueError
            aliases = {}
            try:
                projection = json.loads(_private_bytes(self.derived, "core.json"))
                aliases = {item["slot"]: item["policy"]["alias"] for item in projection["slots"]}
            except (OSError, ValueError, KeyError, TypeError):
                pass
            bindings = []
            for target, mount in mounts.items():
                match = re.fullmatch(r"/workdirs/(0[1-9]|1[0-6])", target)
                if match is None or mount["Type"] != "bind" or type(mount["RW"]) is not bool:
                    raise ValueError
                slot = int(match.group(1))
                identity = identities.pop(str(slot))
                source = Path(mount["Source"])
                if (
                    not source.is_absolute()
                    or ".." in source.parts
                    or not isinstance(identity, list)
                    or len(identity) != 2
                    or any(type(n) is not int or n < 0 for n in identity)
                ):
                    raise ValueError
                bindings.append(
                    MountBinding(
                        slot,
                        aliases.get(slot, f"slot{slot}"),
                        source,
                        tuple(identity),
                        not mount["RW"],
                    )
                )
            if identities or not bindings:
                raise ValueError
            return tuple(sorted(bindings, key=lambda item: item.slot))
        except (ValueError, KeyError, TypeError, AttributeError):
            raise OperatorRefusal("NOT_VERIFIED") from None

    def _capture(self):
        if _private_bytes(self.root, ".env") != self.raw:
            raise OperatorRefusal("CONFIG_CHANGED", 5)
        candidate = capture_candidate(
            self.root,
            protected_directories=(
                self.base,
                Path(__file__).resolve().parents[2],
                Path("/run"),
                *((self.bridge_root.parent.parent,) if self.bridge_root is not None else ()),
            ),
        )
        return candidate

    def _plan_with_candidate(self, previous, candidate=None, *, observation_only=False):
        try:
            candidate = self._capture() if candidate is None else candidate
            if self._capture() != candidate:
                raise OperatorRefusal("CONFIG_CHANGED", 5)
            attachment = self._attachment(candidate, observation_only=observation_only)
            plan = self._plan_candidate(candidate, previous, attachment)
            return candidate, plan
        except MountPlanError:
            raise OperatorRefusal("OWNER_AUTH_REQUIRED") from None

    def _plan(self, previous):
        return self._plan_with_candidate(previous)[1]

    def _compose_document(self, plan):
        mounts = plan.compose_mounts()
        mounts.append(
            {
                "type": "bind",
                "source": str(self.derived),
                "target": "/run/serverfs-policy",
                "read_only": True,
                "bind": {"create_host_path": False},
            }
        )
        mode = self._plan_mode(plan)
        active = mode != "managed-file-only"
        for target, source in self._bridge_mounts(enabled=active).items():
            mounts.append(
                {
                    "type": "bind",
                    "source": str(source),
                    "target": target,
                    "read_only": True,
                    "bind": {"create_host_path": False},
                }
            )
        for mount in mounts:
            mount["source"] = mount["source"].replace("$", "$$")
        document = {
            "services": {
                _SERVICE: {
                    "image": self.image,
                    "command": ["python", "-m", "serverfs_mcp"],
                    "user": self.user,
                    "restart": "unless-stopped",
                    "labels": {_OWNER: self.owner, _SLOTS: _slots(plan)},
                    "environment": {
                        "SERVERFS_CORE_POLICY_MODE": mode,
                        **self._bridge_environment(enabled=active),
                        "SERVERFS_HTTP_API_KEY": "${SERVERFS_HTTP_API_KEY:?required}",
                        "SERVERFS_HTTP_ALLOWED_HOSTS": self._allowed_hosts(),
                        "SERVERFS_HTTP_HOST": "0.0.0.0",
                        "SERVERFS_HTTP_PORT": "8000",
                    },
                    "ports": [
                        {
                            "target": 8000,
                            "published": str(self.port),
                            "host_ip": "127.0.0.1",
                            "protocol": "tcp",
                        }
                    ],
                    "volumes": mounts,
                    "read_only": True,
                    "tmpfs": ["/tmp"],
                    "cap_drop": ["ALL"],
                    "security_opt": ["no-new-privileges:true"],
                }
            },
            "networks": {"default": {"labels": {_OWNER: self.owner}}},
        }
        if self.ingress:
            core = document["services"][_SERVICE]
            core["environment"]["SERVERFS_FILE_INGRESS_ENABLED"] = "true"
            core["networks"] = ["default", "file_ingress"]
            document["services"][_INGRESS] = {
                "image": self.image,
                "command": ["python", "-m", "serverfs_mcp.file_ingress"],
                "user": self.user,
                "restart": "unless-stopped",
                "labels": {_OWNER: self.owner},
                "environment": self._ingress_environment(),
                "networks": ["file_ingress", "ingress_egress"],
                "read_only": True,
                "tmpfs": ["/tmp"],
                "cap_drop": ["ALL"],
                "security_opt": ["no-new-privileges:true"],
                "healthcheck": {
                    "test": [
                        "CMD",
                        "python",
                        "-c",
                        "import urllib.request; "
                        "urllib.request.urlopen('http://127.0.0.1:8081/healthz', timeout=2).read()",
                    ],
                    "interval": "3s",
                    "timeout": "3s",
                    "retries": 5,
                    "start_period": "2s",
                },
            }
            document["networks"].update(
                {
                    "file_ingress": {"internal": True, "labels": {_OWNER: self.owner}},
                    "ingress_egress": {"labels": {_OWNER: self.owner}},
                }
            )
        if self.connectors:
            document["services"][_SERVICE]["networks"] = sorted(self._core_networks())
            for service, connector in self.connectors.items():
                document["services"][service] = connector.spec(
                    owner=self.owner, user=self.user, owner_label=_OWNER
                )
                document["networks"].update(
                    {
                        connector.origin: {"internal": True, "labels": {_OWNER: self.owner}},
                        connector.egress: {"labels": {_OWNER: self.owner}},
                    }
                )
        return document

    def _ensure_ingress(self, document):
        if not self.ingress:
            return None
        record = self._ingress_record()
        if record is None:
            self._compose(
                "up",
                "-d",
                "--no-deps",
                "--no-build",
                "--pull",
                "never",
                _INGRESS,
                document=document,
            )
        elif not record["State"]["Running"]:
            self._docker("start", record["Id"])
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            current = self._ingress_record()
            if (
                current is not None
                and (record is None or current["Id"] == record["Id"])
                and current["State"].get("Health", {}).get("Status") == "healthy"
            ):
                self._network_check()
                return (current["Id"], current["State"]["StartedAt"])
            time.sleep(0.25)
        raise ActivationError("installed File Ingress readiness is unverified")

    def _ingress_identity(self):
        if not self.ingress:
            return None
        self._network_check()
        record = self._ingress_record()
        if (
            record is None
            or record["State"]["Running"] is not True
            or record["State"].get("Health", {}).get("Status") != "healthy"
        ):
            raise OperatorRefusal("NOT_VERIFIED")
        return (record["Id"], record["State"]["StartedAt"])

    def _ingress_ready(self, identity):
        return self._ingress_identity() == identity

    def _compose(self, *args: str, document: str | None = None):
        return self._docker(
            "compose",
            "--project-name",
            self.project,
            "--project-directory",
            str(self.root),
            "--env-file",
            str(self.root / ".env"),
            "-f",
            "-" if document is not None else str(self.root / "compose.json"),
            *(
                part
                for connector in self.connectors.values()
                for part in ("--profile", connector.profile)
            ),
            *args,
            input_text=document,
        )

    def _validate_compose(self, plan):
        document = json.dumps(self._compose_document(plan))
        resolved = json.loads(self._compose("config", "--format", "json", document=document))
        allowed = {_SERVICE, _INGRESS} if self.ingress else {_SERVICE}
        allowed.update(self.connectors)
        if set(resolved["services"]) != allowed:
            raise OperatorRefusal("OWNER_AUTH_REQUIRED")
        service = resolved["services"][_SERVICE]
        for name, connector in self.connectors.items():
            connector.check_resolved(
                resolved["services"][name],
                owner=self.owner,
                user=self.user,
                owner_label=_OWNER,
            )
            if (
                set(service["networks"]) != self._core_networks()
                or resolved["networks"][connector.origin].get("internal") is not True
                or resolved["networks"][connector.egress].get("internal", False)
                or service["environment"].get("SERVERFS_HTTP_ALLOWED_HOSTS")
                != self._allowed_hosts()
            ):
                raise OperatorRefusal("NOT_VERIFIED")
        if self.ingress:
            ingress = resolved["services"][_INGRESS]
            if (
                ingress["image"] != self.image
                or ingress["environment"] != self._ingress_environment()
                or ingress["labels"][_OWNER] != self.owner
                or set(ingress["networks"]) != {"file_ingress", "ingress_egress"}
                or ingress.get("ports")
                or ingress.get("volumes")
                or set(service["networks"]) != self._core_networks()
                or service["environment"].get("SERVERFS_FILE_INGRESS_ENABLED") != "true"
                or resolved["networks"]["file_ingress"].get("internal") is not True
            ):
                raise OperatorRefusal("NOT_VERIFIED")
        mode = self._plan_mode(plan)
        active = mode != "managed-file-only"
        if (
            service["image"] != self.image
            or service["environment"]["SERVERFS_HTTP_API_KEY"]
            != self.deployment["SERVERFS_HTTP_API_KEY"]
            or service["labels"][_OWNER] != self.owner
            or service["labels"][_SLOTS] != _slots(plan)
            or service["environment"].get("SERVERFS_CORE_POLICY_MODE") != mode
            or any(
                service["environment"].get(k) != v
                for k, v in self._bridge_environment(enabled=active).items()
            )
            or (not active and any(k in service["environment"] for k in self._bridge_environment()))
        ):
            raise OperatorRefusal("NOT_VERIFIED")
        # Compose config serializes literal dollar signs back to escaped
        # scalars and omits false fields. Check the serialized form, then
        # separately check the literal engine mount sources after startup.
        expected = {
            x.target: (str(x.source).replace("$", "$$"), x.read_only) for x in plan.bindings
        }
        expected["/run/serverfs-policy"] = (str(self.derived).replace("$", "$$"), True)
        expected.update(
            {
                target: (str(source).replace("$", "$$"), True)
                for target, source in self._bridge_mounts(enabled=active).items()
            }
        )
        actual = {
            x["target"]: (x["source"], x.get("read_only", False))
            for x in service["volumes"]
            if x.get("type") == "bind" and x.get("bind") in ({}, {"create_host_path": False})
        }
        if actual != expected or len(service["volumes"]) != len(expected):
            raise OperatorRefusal("NOT_VERIFIED")
        return document

    def _receipt(self, record):
        if record is None or record["State"]["Running"] is not True:
            return None
        output = self._docker(
            "exec",
            record["Id"],
            "python",
            "-B",
            "-c",
            "from serverfs_mcp.linux_managed_core import effective_revision; "
            "print(effective_revision())",
        )
        return output if re.fullmatch(r"[0-9a-f]{64}", output) else None

    def _anonymous_401(self):
        request = urllib.request.Request(f"http://127.0.0.1:{self.port}/mcp")
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(request, timeout=0.5):
                return False
        except urllib.error.HTTPError as exc:
            return exc.code == 401
        except OSError:
            return False

    def _fresh_owned_staged(self):
        if (
            self.bridge_id is None
            or self.bridge_mode != "owned"
            or os.path.lexists(self.root / "legacy-v0270.json")
        ):
            return False
        try:
            return read_record(self.derived).phase == "blocked"
        except (ActivationError, OSError):
            return False

    def _fresh_owned_status(self, *, observation_only=False):
        from .linux_managed_install import inspect_fresh_owned

        _, plan, *_ = inspect_fresh_owned(self, observation_only=observation_only)
        return {
            "configuration_state": "pending",
            "configured_revision": plan.revision,
            "effective_revision": None,
            "component_state": "stopped",
        }

    def status(self, *, observation_only=False):
        if self._fresh_owned_staged():
            try:
                return self._fresh_owned_status(observation_only=observation_only)
            except (ActivationError, OperatorRefusal, NativeConfigError, ValueError, OSError):
                return {
                    "configuration_state": "failed",
                    "configured_revision": None,
                    "effective_revision": None,
                    "component_state": "unknown",
                }
        self._network_check()
        record = self._container()
        previous = self._previous(record)
        try:
            if observation_only:
                _, plan = self._plan_with_candidate(previous, observation_only=True)
            else:
                plan = self._plan(previous)
            configured = plan.revision
            invalid = False
        except (NativeConfigError, ValueError, OSError):
            configured, invalid = None, True
        effective = self._receipt(record) if self._anonymous_401() else None
        if effective is not None:
            # Inspect contains changing health data: compare only process identity.
            after = self._container()
            if (
                after is None
                or not after["State"]["Running"]
                or (after["Id"], after["State"]["StartedAt"])
                != (record["Id"], record["State"]["StartedAt"])
                or self._receipt(after) != effective
            ):
                effective = None
        try:
            gate = read_record(self.derived)
        except ActivationError:
            gate = None
        if gate is not None and gate.phase == "failed":
            state = "failed"
        elif invalid:
            state = "invalid"
        elif gate is not None and gate.phase in {"blocked", "authorized"}:
            state = (
                "applying"
                if lock_active(self.derived, admission=gate.phase == "authorized")
                else "failed"
            )
        elif effective is None:
            state = "unknown" if record and record["State"]["Running"] else "pending"
        elif gate is None or gate.revision != effective:
            state = "unknown"
        else:
            state = "applied" if configured == effective else "pending"
        return {
            "configuration_state": state,
            "configured_revision": configured,
            "effective_revision": effective,
            "component_state": "ready"
            if effective
            else "unknown"
            if record and record["State"]["Running"]
            else "stopped",
        }

    def validate(self):
        if self._fresh_owned_staged():
            return self._fresh_owned_status()
        self._image_check()
        self._network_check()
        plan = self._plan(self._previous(self._container()))
        self._validate_compose(plan)
        observed = self.status()
        if observed["configured_revision"] != plan.revision:
            raise OperatorRefusal("CONFIG_CHANGED", 5)
        return observed

    def _capability_diff(self, candidate, observed):
        if observed.get("component_state") != "ready":
            return None
        revision = observed.get("effective_revision")
        if not revision:
            return None
        try:
            from .managed_http_probe import read_effective_capabilities

            def identity():
                self._network_check()
                record = self._container()
                if (
                    record is None
                    or not record["State"]["Running"]
                    or self._receipt(record) != revision
                    or not self._anonymous_401()
                ):
                    return None
                return record["Id"], record["State"]["StartedAt"]

            before = identity()
            if before is None or self._capture() != candidate:
                return None
            effective = read_effective_capabilities(
                self.port, self.deployment["SERVERFS_HTTP_API_KEY"]
            )
            if effective is None or identity() != before or self._capture() != candidate:
                return None
            return capability_diff_result(candidate, effective)
        except Exception:  # noqa: BLE001 - unavailable evidence remains unknown
            return None

    def support_observations(self):
        from .agent_leases import observe_guard_presence, observe_owner_guard_inventory
        from .managed_operator import (
            observe_active_tasks,
            observe_runtime_readiness,
            observe_task_diagnostics,
        )

        result = {
            "source": "linux_managed",
            "bridge_process": "disabled" if self.bridge_root is None else "not_checked",
            "bridge_admission": "not_checked",
            "bridge_rpc": "not_applicable" if self.bridge_root is None else "not_verified",
            "connector_inventory": "not_verified",
            "connectors": [],
            "agent_tasks": {
                "availability": "not_applicable" if self.bridge_root is None else "not_verified"
            },
            "agent_diagnostics": {
                "availability": "not_applicable" if self.bridge_root is None else "not_verified"
            },
            "runtime_readiness": {
                "availability": "not_applicable" if self.bridge_root is None else "not_verified",
                "runtimes": [],
            },
            "guard_presence": {
                "availability": "not_applicable" if self.bridge_root is None else "not_verified"
            },
            "owner_guard_inventory": {
                "availability": "not_applicable" if self.bridge_root is None else "not_verified"
            },
        }
        if self.bridge_root is not None:
            directory = self.bridge_root / "bridge/state"
            try:
                gate = read_record(directory)
                result["bridge_admission"] = gate.phase
            except (ActivationError, OSError):
                result["bridge_admission"] = "not_verified"
            else:
                try:
                    if gate.phase == "applied":
                        candidate = self._capture()
                        if self.bridge_mode == "shared":
                            receipt = self._attachment(candidate, observation_only=True)
                            clients = (
                                self._signed_owner_clients(
                                    receipt["generation"], receipt["slots"], verify_rpc=False
                                )
                                if receipt["slots"]
                                else {}
                            )
                            ready = bool(receipt["slots"]) and clients is not None
                        else:
                            payload = {"request": None, "transaction": None}
                            receipt = self._owner_worker("verify", payload)
                            clients = (
                                self._signed_owner_clients(receipt["generation"], receipt["slots"])
                                if receipt["slots"]
                                else {}
                            )
                            ready = bool(receipt["slots"]) and clients is not None
                        if (
                            read_record(directory) != gate
                            or owner_generation_revision(receipt["generation"]) != gate.revision
                        ):
                            raise ValueError("Owner activation changed")
                        task_scope_verified = self.bridge_mode == "shared"
                        owner_guard_aliases = None
                        if receipt["slots"] and self.bridge_mode == "owned":
                            try:
                                request = render_request_from_config(
                                    candidate.workdirs, candidate.settings
                                )
                                task_scope_verified = (
                                    self._owner_worker(
                                        "verify", {"request": request, "transaction": None}
                                    )
                                    == receipt
                                )
                                if task_scope_verified:
                                    # _policy_matches verifies the complete installed Owner
                                    # workdir list, including Agent-disabled aliases. Only then
                                    # may this Core candidate supply the inventory scope.
                                    owner_guard_aliases = tuple(
                                        workdir.alias for workdir in candidate.workdirs
                                    )
                            except Exception:  # noqa: BLE001 - keep Owner scope evidence independent
                                task_scope_verified = False
                        if receipt["slots"]:
                            result["bridge_process"] = "owner_alive"
                            if ready:
                                result["bridge_rpc"] = "ready"
                                if task_scope_verified:
                                    aliases = [
                                        workdir.alias
                                        for workdir in candidate.workdirs
                                        if workdir.agent_mode != "disabled"
                                    ]
                                    result["agent_tasks"] = observe_active_tasks(clients, aliases)
                                    result["agent_diagnostics"] = observe_task_diagnostics(
                                        clients, aliases
                                    )
                                    result["runtime_readiness"] = observe_runtime_readiness(
                                        clients, aliases
                                    )
                                result["guard_presence"] = observe_guard_presence(
                                    self.bridge_root / "bridge/locks", receipt["slots"]
                                )
                        else:
                            result["bridge_rpc"] = "not_applicable"
                            result["agent_tasks"] = observe_active_tasks({}, [])
                            result["agent_diagnostics"] = {"availability": "not_applicable"}
                            result["runtime_readiness"] = {
                                "availability": "not_applicable",
                                "runtimes": [],
                            }
                            result["guard_presence"] = {"availability": "not_applicable"}
                        try:
                            if self.bridge_mode == "shared":
                                from .linux_shared_owner_operator import (
                                    LinuxSharedOwnerOperator,
                                )

                                owner_operator = LinuxSharedOwnerOperator(self.bridge_root.name)
                                owner_snapshot = owner_operator.guard_inventory()
                                inventory = observe_owner_guard_inventory(
                                    self.bridge_root / "bridge/locks",
                                    owner_snapshot["aliases"],
                                )
                                if owner_operator.guard_inventory() != owner_snapshot:
                                    inventory = {"availability": "not_verified"}
                            elif owner_guard_aliases is None:
                                inventory = {"availability": "not_verified"}
                            else:
                                inventory = observe_owner_guard_inventory(
                                    self.bridge_root / "bridge/locks", owner_guard_aliases
                                )
                            result["owner_guard_inventory"] = inventory
                        except Exception:  # noqa: BLE001 - independent Owner evidence
                            result["owner_guard_inventory"] = {"availability": "not_verified"}
                        if self._capture() != candidate:
                            raise ValueError("Core candidate changed")
                        if self.bridge_mode == "shared":
                            if self._attachment(candidate, observation_only=True) != receipt:
                                raise ValueError("Shared attachment changed")
                        elif (
                            self._owner_worker(
                                "verify",
                                {"request": request, "transaction": None}
                                if owner_guard_aliases is not None
                                else payload,
                            )
                            != receipt
                        ):
                            raise ValueError("Owner attachment changed")
                        if read_record(directory) != gate:
                            raise ValueError("Owner activation changed")
                except Exception:  # noqa: BLE001 - never expose private attachment evidence
                    result["bridge_rpc"] = "not_verified"
                    result["agent_tasks"] = {"availability": "not_verified"}
                    result["agent_diagnostics"] = {"availability": "not_verified"}
                    result["runtime_readiness"] = {
                        "availability": "not_verified",
                        "runtimes": [],
                    }
                    result["guard_presence"] = {"availability": "not_verified"}
                    result["owner_guard_inventory"] = {"availability": "not_verified"}
        try:
            self._network_check()
            records = self._connector_identity()
            for service, (identity, _) in sorted(records.items()):
                provider = (
                    "cloudflare" if self.connectors[service].profile == "cloudflare" else "openai"
                )
                state = (
                    "not_registered"
                    if identity is None
                    else "running"
                    if identity[1]
                    else "offline"
                )
                result["connectors"].append({"provider": provider, "state": state})
            result["connector_inventory"] = "known"
        except Exception:  # noqa: BLE001 - retain independent Bridge evidence
            result["connector_inventory"] = "not_verified"
        return result

    def preview(self):
        observed = {}
        candidate = None
        capability_diff = None
        container_action = "unknown"
        reason = None
        try:
            if self._fresh_owned_staged():
                observed = self._fresh_owned_status(observation_only=True)
                container_action = "create"
            else:
                self._image_check()
                self._network_check()
                record = self._container()
                previous = self._previous(record)
                candidate = self._capture()
                candidate, plan = self._plan_with_candidate(
                    previous, candidate, observation_only=True
                )
                self._validate_compose(plan)
                observed = self.status(observation_only=True)
                if observed.get("configured_revision") != plan.revision:
                    raise OperatorRefusal("CONFIG_CHANGED", 5)
                if record is None:
                    container_action = "create"
                elif plan.recreate_core:
                    container_action = "recreate"
                elif (
                    observed.get("configuration_state") != "applied"
                    or observed.get("component_state") != "ready"
                ):
                    container_action = "restart"
                else:
                    container_action = "none"
                capability_diff = self._capability_diff(candidate, observed)
        except Exception as exc:  # noqa: BLE001 - expose only stable reason codes
            _, reason = _error(exc)
            try:
                observed = self.status(observation_only=True)
            except Exception:  # noqa: BLE001 - missing evidence stays unknown
                observed = {}
            if candidate is not None and reason == "OWNER_AUTH_REQUIRED":
                capability_diff = self._capability_diff(candidate, observed)
        return preview_result(
            self.identity.instance_id,
            observed,
            container_action=container_action,
            reason_code=reason,
            capability_diff=capability_diff,
        )

    def upgrade_owned(self, release):
        """Switch only the installed dedicated Bridge, with its Core fenced."""
        from . import SERVER_VERSION

        if (
            SERVER_VERSION != "0.29.0"
            or self.bridge_id is None
            or self.bridge_mode != "owned"
        ):
            raise OperatorRefusal("OWNER_AUTH_REQUIRED")
        previous = _owner_release(self.bridge_id)
        target = _owner_release(self.bridge_id, release)
        if previous == target:
            raise OperatorRefusal("NOT_VERIFIED")
        with hold_activation(previous.parent.parent, _lock_name=".deployment.lock"):
            if _owner_release(self.bridge_id) != previous:
                raise ActivationChanged("Owner release changed")
            return self.restart(forward=(previous, target))

    def _forward_owned_worker(self, forward, action, payload):
        previous, target = forward
        try:
            return _installed_owner_worker(
                self.bridge_id,
                "serverfs_agent_bridge.linux_managed_owner_update",
                [action, "--core-id", self.identity.instance_id],
                {**payload, "previous_release": previous.name, "release": target.name},
                timeout=180,
                forward_release=target.name,
            )
        except Exception:  # noqa: BLE001 - redact private worker evidence
            raise OperatorRefusal("OWNER_AUTH_REQUIRED") from None

    def restart(self, *, forward=None):
        if forward is not None and (
            self.bridge_id is None
            or self.bridge_mode != "owned"
            or self._fresh_owned_staged()
        ):
            raise OperatorRefusal("OWNER_AUTH_REQUIRED")
        migration = None
        if forward is not None:
            from .linux_managed_upgrade import capture_bridge_migration

            migration = capture_bridge_migration(self)
            if migration is not None and read_record(self.derived).phase != "applied":
                raise OperatorRefusal("OWNER_AUTH_REQUIRED")
        # A published legacy Owned pair is still blocked. This is not the
        # normal restart transaction (which requires an applied owner).
        if (
            self.bridge_id is not None
            and self.bridge_mode == "owned"
            and os.path.lexists(self.root / "legacy-v0270.json")
            and read_record(self.derived).phase == "blocked"
        ):
            from .linux_legacy_migration import activate_migrated_owned_core

            return activate_migrated_owned_core(self)
        if self._fresh_owned_staged():
            from .linux_managed_install import activate_fresh_owned

            return activate_fresh_owned(self)
        self.validate()
        previous = None
        plan = None
        old_id = None
        captured_attachment = None
        initial = self._capture()
        initial_attachment = self._attachment(initial)
        coordinated = initial_attachment is not None and "next_generation" in initial_attachment
        forward_record = forward_ingress = forward_document = forward_plan = None
        if forward is not None:
            # Do not apply any pending policy with a version change.
            if coordinated or not initial_attachment or not initial_attachment["slots"]:
                raise OperatorRefusal("OWNER_AUTH_REQUIRED")
            forward_record = self._container()
            if forward_record is None or not forward_record["State"]["Running"]:
                raise OperatorRefusal("NOT_VERIFIED")
            forward_plan = self._plan_candidate(
                initial, self._previous(forward_record), initial_attachment
            )
            forward_document = self._validate_compose(forward_plan).encode()
            # The v0.28 selected worker has prepare, not the v0.29
            # observation-only preview operation. The unchanged attachment
            # has already been established; use its supported status path.
            observed = self.status()
            if (
                forward_plan.recreate_core
                or observed.get("configuration_state") != "applied"
                or observed.get("component_state") != "ready"
                or observed.get("effective_revision") != forward_plan.revision
                or _private_bytes(self.derived, "core.json") != forward_plan.payload
                or _private_bytes(self.root, "compose.json") != forward_document
            ):
                raise OperatorRefusal("NOT_VERIFIED")
            forward_ingress = self._ingress_identity()
            request = render_request_from_config(initial.workdirs, initial.settings)
            if self._forward_owned_worker(
                forward, "inspect-upgrade", {"request": request, "expected": initial_attachment}
            ) != {"from_version": "0.28.0", "to_version": "0.29.0"}:
                raise OperatorRefusal("NOT_VERIFIED")
            coordinated = True
        if coordinated and self.bridge_mode == "shared":
            raise OperatorRefusal("OWNER_AUTH_REQUIRED")
        verified_owner = None
        transaction = None
        initial_capture = None
        ingress_identity = None
        recovery = None
        connector_identity = self._connector_identity()
        owner_directory = self.bridge_root / "bridge/state" if self.bridge_root else None

        def capture():
            nonlocal previous, old_id, captured_attachment, initial_capture, recovery
            self._image_check()
            self._network_check()
            if self._connector_identity() != connector_identity:
                raise ActivationChanged("Connector identity changed")
            if previous is None:
                record = self._container()
                if record is None:
                    previous, recovery = self._missing_previous()
                    if recovery is not None:
                        # Version probing starts a disposable isolated image.
                        # Never perform that operation in status or preview.
                        from .linux_managed_upgrade import _image_version

                        if _image_version(self) != "0.29.0":
                            raise OperatorRefusal("NOT_VERIFIED")
                else:
                    previous = self._previous(record)
                old_id = record["Id"] if record else None
            if recovery is not None:
                recovery.check(self)
            candidate = self._capture()
            # Once both journals are fenced, applied-owner preflight cannot
            # run again. apply_request independently revalidates the entire
            # old attachment before stopping/publishing. Capture TOML anew.
            attachment = (
                captured_attachment
                if coordinated and initial_capture is not None
                else self._attachment(candidate)
            )
            if forward is not None:
                if capture_bridge_migration(self) != migration:
                    raise ActivationChanged("Owned migration evidence changed")
                record = self._container()
                if (
                    record is None
                    or record["Id"] != forward_record["Id"]
                    or (
                        initial_capture is None
                        and (
                            record["State"]["Running"] is not True
                            or record["State"]["StartedAt"] != forward_record["State"]["StartedAt"]
                            or _owner_release(self.bridge_id) != forward[0]
                            or read_record(self.derived).phase != "applied"
                            or read_record(self.derived).revision != forward_plan.revision
                        )
                    )
                    or _private_bytes(self.derived, "core.json") != forward_plan.payload
                    or _private_bytes(self.root, "compose.json") != forward_document
                    or not self._ingress_ready(forward_ingress)
                    or _owner_release(self.bridge_id) not in forward
                ):
                    raise ActivationChanged("Owned upgrade identity changed")
            if initial_capture is None:
                if candidate != initial or attachment != initial_attachment:
                    raise ActivationChanged("owner preflight changed")
                captured_attachment = attachment
                initial_capture = (candidate, attachment)
            self._validate_compose(self._plan_candidate(candidate, previous, attachment))
            return candidate, attachment

        def stop():
            record = self._container()
            # Missing-container recovery was preflighted under the manager
            # lock before the journal was blocked. It has no process to stop.
            if record is not None or recovery is None:
                self._previous(record)
            if forward is not None and (record is None or record["Id"] != forward_record["Id"]):
                raise ActivationError("Core stop identity changed")
            if record is not None and record["State"]["Running"]:
                self._docker("stop", "-t", "10", record["Id"])
            record = self._container()
            if (record is not None and record["State"]["Running"]) or (
                forward is not None and (record is None or record["Id"] != forward_record["Id"])
            ):
                raise ActivationError("Core stop unverified")

        def publish(candidate):
            nonlocal plan
            policy, attachment = candidate
            plan = self._plan_candidate(policy, previous, attachment)
            if forward is None:
                _publish(self.derived, "core.json", plan.payload)
                _publish(self.root, "compose.json", self._validate_compose(plan).encode())
            elif plan != forward_plan or capture() != initial_capture:
                raise ActivationChanged("Owned policy changed")

        def start():
            nonlocal ingress_identity
            assert plan is not None
            self._network_check()
            record = self._container()
            if (record["Id"] if record else None) != old_id:
                raise ActivationError("installed Core identity changed")
            if _private_bytes(self.root, ".env") != self.raw:
                raise ActivationError("deployment input changed")
            document = self._validate_compose(plan)
            if _private_bytes(self.root, "compose.json") != document.encode():
                raise ActivationError("derived Compose declaration changed")
            if self._connector_identity() != connector_identity:
                raise ActivationChanged("Connector identity changed")
            if forward is None:
                ingress_identity = self._ensure_ingress(document)
            else:
                if not self._ingress_ready(forward_ingress):
                    raise ActivationChanged("File Ingress identity changed")
                ingress_identity = forward_ingress
            if recovery is not None:
                recovery.check(self)
            if record is not None and not plan.recreate_core:
                self._docker("start", old_id)
            else:
                self._compose(
                    "up",
                    "-d",
                    "--no-deps",
                    "--no-build",
                    "--pull",
                    "never",
                    "--force-recreate",
                    _SERVICE,
                    document=document,
                )

        def verify(revision):
            assert plan is not None
            deadline = time.monotonic() + 25
            while time.monotonic() < deadline:
                record = self._container()
                if record is not None and record["State"]["Running"] and self._anonymous_401():
                    actual = self._previous(record)
                    if [(x.slot, x.source, x.root_id, x.read_only) for x in actual] != [
                        (x.slot, x.source, x.root_id, x.read_only) for x in plan.bindings
                    ] or self._receipt(record) != revision:
                        return False
                    if old_id is not None and (record["Id"] == old_id) == plan.recreate_core:
                        return False
                    expected = tuple(
                        sorted(
                            (x.alias, "read-only" if x.read_only else "read-write")
                            for x in plan.bindings
                        )
                    )
                    policy = self._capture()
                    if policy != initial or self._record_mode(record) != self._plan_mode(plan):
                        return False
                    if self._plan_mode(plan) != "managed-file-only":
                        from .managed_http_probe import verify_owned_core

                        probe_token = (
                            read_shared_probe_token(self.derived)[1]
                            if self.bridge_mode == "shared"
                            else None
                        )
                        if not verify_owned_core(
                            self.port,
                            self.deployment["SERVERFS_HTTP_API_KEY"],
                            policy.workdirs,
                            **({"probe_token": probe_token} if probe_token is not None else {}),
                        ):
                            return False
                    elif not verify_file_core(
                        self.port, self.deployment["SERVERFS_HTTP_API_KEY"], expected
                    ):
                        return False
                    if coordinated:
                        if not verify_owner(owner_revision):
                            return False
                    elif (
                        self.bridge_id is not None
                        and self._attachment(policy) != captured_attachment
                    ):
                        return False
                    after = self._container()
                    if recovery is not None:
                        recovery.check(self)
                    if forward is not None and capture_bridge_migration(self) != migration:
                        return False
                    if (
                        not self._ingress_ready(ingress_identity)
                        or self._connector_identity() != connector_identity
                    ):
                        return False
                    return (
                        after is not None
                        and after["State"]["Running"] is True
                        and (after["Id"], after["State"]["StartedAt"])
                        == (record["Id"], record["State"]["StartedAt"])
                        and self._receipt(after) == revision
                    )
                time.sleep(0.25)
            return False

        if coordinated:
            assert owner_directory is not None and self.bridge_id is not None
            generation = (
                initial_attachment["generation"]
                if forward is not None
                else initial_attachment["next_generation"]
            )
            owner_revision = hashlib.sha256(
                b"serverfs-owner-generation-v1\0" + bytes.fromhex(generation)
            ).hexdigest()
            next_slots = initial_attachment.get("next_slots", initial_attachment["slots"])
            request = (
                render_request_from_config(initial.workdirs, initial.settings)
                if next_slots
                else None
            )

            def stop_owner():
                nonlocal transaction
                gate = read_record(owner_directory)
                transaction = gate.transaction
                if gate.phase == "failed":
                    self._owner_worker(
                        "stop", {"generation": generation, "transaction": transaction}
                    )
                    if forward is not None:
                        # Inactive observation alone cannot certify an interrupted
                        # version switch; do not report a proven safe recovery.
                        raise ActivationError("Owned upgrade recovery requires native proof")
                    return
                if capture() != initial_capture:
                    raise ActivationChanged("configuration changed before owner publication")
                payload = {
                    "request": request,
                    "expected": captured_attachment,
                    "transaction": transaction,
                }
                if forward is None:
                    self._owner_worker("apply", payload)
                elif self._forward_owned_worker(forward, "apply-upgrade", payload) != {
                    "state": "published"
                }:
                    raise ActivationError("Owned release selection unverified")

            def start_owner():
                if forward is not None and _owner_release(self.bridge_id) != forward[1]:
                    raise ActivationError("Owned release selection changed")
                if next_slots:
                    self._owner_worker(
                        "start", {"generation": generation, "transaction": transaction}
                    )

            def verify_owner(revision):
                nonlocal verified_owner
                if revision != owner_revision or (
                    forward is not None and _owner_release(self.bridge_id) != forward[1]
                ):
                    return False
                payload = {"request": request, "transaction": transaction}
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline:
                    try:
                        receipt = self._owner_worker("verify", payload)
                        if (
                            receipt["generation"] != generation
                            or receipt["slots"]
                            != captured_attachment.get("next_slots", captured_attachment["slots"])
                            or (
                                next_slots
                                and receipt["invocation"] == captured_attachment["invocation"]
                            )
                            or (not next_slots and receipt["invocation"] is not None)
                            or (verified_owner is not None and receipt != verified_owner)
                            or (
                                forward is not None
                                and receipt["revision"] != captured_attachment["revision"]
                            )
                        ):
                            return False
                        if not next_slots or self._signed_owner_ready(generation, receipt["slots"]):
                            if self._owner_worker("verify", payload) != receipt:
                                return False
                            verified_owner = receipt
                            return True
                    except (OperatorRefusal, OSError, ValueError):
                        pass
                    time.sleep(0.25)
                return False

            app = Path.home() / ".local/share/serverfs-agent-bridge/instances" / self.bridge_id
            with (
                hold_activation(app, _lock_name=".deployment.lock")
                if forward is None
                else nullcontext()
            ):
                result = apply_owned_activation(
                    self.derived,
                    owner_directory,
                    capture=capture,
                    revisions_of=lambda value: (
                        self._plan_candidate(value[0], previous, value[1]).revision,
                        owner_revision,
                    ),
                    stop_core=stop,
                    stop_owner=stop_owner,
                    publish=lambda value, txn: publish(value),
                    start_owner=start_owner,
                    verify_owner=verify_owner,
                    start_core=start,
                    verify_core=verify,
                )
        else:
            result = apply_activation(
                self.derived,
                capture=capture,
                revision_of=lambda value: (
                    self._plan_candidate(value[0], previous, value[1]).revision
                ),
                stop=stop,
                publish=publish,
                start=start,
                verify=verify,
                unchanged_owner_directory=owner_directory,
                shared_probe=self.bridge_mode == "shared",
            )
        if forward is not None:
            if result.configuration_changed or _owner_release(self.bridge_id) != forward[1]:
                raise ActivationChanged("Owned upgrade configuration changed")
            observed = self.status(observation_only=True)
            if (
                observed.get("configuration_state") != "applied"
                or observed.get("effective_revision") != result.revision
            ):
                raise ActivationError("Owned applied upgrade unverified")
        return {
            "effective_revision": result.revision,
            "configuration_changed": result.configuration_changed,
        }


def main(argv: list[str] | None = None) -> int:
    return run_operator(LinuxOperator, argv)


if __name__ == "__main__":
    raise SystemExit(main())
