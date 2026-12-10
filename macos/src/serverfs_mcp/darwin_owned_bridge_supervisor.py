"""macOS launchd-owned supervisor for a named independent Agent Bridge.

This is the only Bridge process entry point for named owned instances.
Never mutates another instance or invokes SMAppService. The service launcher
execs this supervisor, which holds the private bootstrap pipe to a child
Bridge and closes it on shutdown. The LaunchAgent explicitly asks launchd to
terminate the job's ordinary process group when this supervisor exits; detached
provider groups are not covered, so previous-generation recovery is not claimed.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import threading
from pathlib import Path

from .agent_lifecycle import bootstrap_frame_bytes, bridge_child_environment
from .darwin_instance_bridge_identity import named_owned_bridge_resources
from .darwin_instance_owned_binding import resolve_owned_core_binding
from .darwin_instance_runtime import _check_private_file
from .darwin_instances import instance_service_home
from .instance_identity import InstanceIdentity


class OwnedBridgeSupervisorError(ValueError):
    """An owned Bridge cannot be supervised with verified identity."""


def verified_bridge_command(
    identity: InstanceIdentity,
    *,
    home: Path | None = None,
    default_bridge_config: Path | None = None,
    environ: dict[str, str] | None = None,
) -> tuple[str, ...]:
    """Read-only validation of the exact owner, policy and Bridge child argv."""
    root = instance_service_home(identity, home=home)
    path = root / "services.json"
    try:
        _check_private_file(path)
        document = json.loads(path.read_text(encoding="utf-8"))
        if document.get("owner") == "v0.28-named-shared-owner":
            return _verified_shared_owner_command(identity, document, home=home)
        core = document["core"]
        port = core["port"]
        config = core["config"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise OwnedBridgeSupervisorError("owned Bridge manifest is not trustworthy") from exc
    try:
        from .darwin_owned_v2_bootstrap import load_owned_v2_clients, owned_protocol_marker

        protocol, verified_manifest = owned_protocol_marker(identity, home=home)
        if verified_manifest != document:
            raise ValueError("owned Bridge manifest changed during verification")
        if protocol == "v2" or core.get("policy_mode") == "managed-owned":
            if type(port) is not int:
                raise ValueError("invalid owned Core port")
            if core.get("policy_mode") == "managed-owned":
                # launchd owns this component independently. Do not depend on
                # the mutable Core TOML or its activation journal to start it.
                # The Bridge itself verifies the private grants, pinned roots
                # and Owner ledger before opening its Signed-v2 endpoint.
                from .darwin_owned_v2_bootstrap import _read_private_json

                resources = named_owned_bridge_resources(identity, home=home)
                owner = _read_private_json(resources.config_path, max_bytes=1_048_576)
                spec = document["services"]["agent-bridge"]
                if (
                    spec.get("bridge_config") != str(resources.config_path)
                    or spec.get("origin_owner") != "independent-bridge"
                    or spec.get("environment_file") is not None
                    or spec.get("working_directory") != str(root / "data")
                    or spec.get("arguments")
                    != [
                        "-B",
                        "-m",
                        "serverfs_mcp.darwin_owned_bridge_supervisor",
                        "--instance",
                        identity.instance_id,
                    ]
                    or owner.get("bridge_id")
                    != (identity.instance_id if protocol == "v2" else None)
                    or owner.get("protocol_mode", "v1") != protocol
                    # owned_protocol_marker already verifies the explicit selection.
                    or (protocol == "v2") != (spec.get("protocol_mode") == "v2")
                    or owner.get("socket_path") != str(resources.socket_path)
                    or owner.get("state_dir") != str(resources.state_dir)
                    or owner.get("lock_dir") != str(resources.lock_dir)
                    or owner.get("managed_generation") is None
                ):
                    raise ValueError("managed Bridge installation differs")
                managed_owner_gate(identity, home=home)()
            else:
                load_owned_v2_clients(identity, Path(config), home=home)
        else:
            resolve_owned_core_binding(
                identity,
                Path(config),
                port,
                home=home,
                default_bridge_config=default_bridge_config,
                environ=environ,
            )
        bridge_spec = document["services"]["agent-bridge"]
        python = bridge_spec["bridge_python"]
        if (
            not isinstance(python, str)
            or not Path(python).is_absolute()
            or not Path(python).is_file()
            or not os.access(python, os.X_OK)
            or (protocol == "v2") != (bridge_spec.get("protocol_mode") == "v2")
        ):
            raise ValueError("invalid Bridge interpreter")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise OwnedBridgeSupervisorError(
            "owned Bridge policy or executable identity failed"
        ) from exc
    resources = named_owned_bridge_resources(identity, home=home)
    return (
        python,
        "-B",
        "-m",
        "serverfs_agent_bridge.main",
        "--config",
        str(resources.config_path),
        "--supervised",
    )


def _verified_shared_owner_command(identity, document, *, home=None):
    """An independent Shared owner has no synthetic Core or mutable Core input."""
    from .darwin_owned_v2_bootstrap import _read_private_json

    root = instance_service_home(identity, home=home)
    resources = named_owned_bridge_resources(identity, home=home)
    owner = _read_private_json(resources.config_path, max_bytes=1_048_576)
    installation = _read_private_json(
        resources.config_path.parent / "owner-installation.json", max_bytes=1_048_576, mode=0o400
    )
    spec = document["services"]["agent-bridge"]
    python = spec["bridge_python"]
    if (
        set(document)
        != {"schema_version", "owner", "instance_id", "bridge_mode", "bridge_id", "services"}
        or document["schema_version"] != 1
        or document["instance_id"] != identity.instance_id
        or document["bridge_mode"] != "shared"
        or document["bridge_id"] != identity.instance_id
        or set(document["services"]) != {"agent-bridge"}
        or spec.get("protocol_mode") != "v2"
        or spec.get("bridge_config") != str(resources.config_path)
        or spec.get("origin_owner") != "independent-bridge"
        or spec.get("environment_file") is not None
        or spec.get("working_directory") != str(root / "data")
        or spec.get("arguments")
        != [
            "-B",
            "-m",
            "serverfs_mcp.darwin_owned_bridge_supervisor",
            "--instance",
            identity.instance_id,
        ]
        or owner.get("bridge_id") != identity.instance_id
        or owner.get("protocol_mode") != "v2"
        or owner.get("socket_path") != str(resources.socket_path)
        or owner.get("state_dir") != str(resources.state_dir)
        or owner.get("lock_dir") != str(resources.lock_dir)
        or owner.get("managed_generation") is None
        or installation.get("bridge_mode") != "shared"
        or installation.get("bridge_id") != identity.instance_id
        or not isinstance(python, str)
        or not Path(python).is_absolute()
        or not Path(python).is_file()
        or not os.access(python, os.X_OK)
        or _read_private_json(root / "services.json", max_bytes=1_048_576) != document
    ):
        raise OwnedBridgeSupervisorError("managed Shared owner installation differs")
    managed_owner_gate(identity, home=home)()
    return (
        python,
        "-B",
        "-m",
        "serverfs_agent_bridge.main",
        "--config",
        str(resources.config_path),
        "--supervised",
    )


def _graceful_stop(child: subprocess.Popen[bytes]) -> None:
    if child.stdin is not None and not child.stdin.closed:
        try:
            child.stdin.close()
        except OSError:
            pass
    try:
        child.wait(timeout=10)
    except subprocess.TimeoutExpired:
        child.terminate()
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=5)


def managed_owner_gate(identity: InstanceIdentity, *, home: Path | None = None):
    """Capture the admitted generation before spawning the named Bridge."""
    import hashlib
    import re

    from .darwin_instance_bridge_identity import named_owned_bridge_resources
    from .darwin_owned_v2_bootstrap import _read_private_json
    from .managed_activation import require_activation

    resources = named_owned_bridge_resources(identity, home=home)
    config = _read_private_json(resources.config_path, max_bytes=1_048_576)
    generation = config.get("managed_generation")
    if generation is None:
        journal = resources.state_dir / "activation.json"
        if journal.exists() or journal.is_symlink():
            raise OwnedBridgeSupervisorError("managed owner cannot use legacy startup")
        return lambda: None
    if not isinstance(generation, str) or not re.fullmatch(r"[0-9a-f]{32}", generation):
        raise OwnedBridgeSupervisorError("invalid managed owner generation")
    revision = hashlib.sha256(
        b"serverfs-owner-generation-v1\0" + bytes.fromhex(generation)
    ).hexdigest()
    admitted = require_activation(resources.state_dir, revision)

    def check():
        current = require_activation(resources.state_dir, revision)
        if current.transaction != admitted.transaction:
            raise OwnedBridgeSupervisorError("managed owner transaction changed")

    return check


def supervise(identity: InstanceIdentity) -> int:
    if sys.platform != "darwin":
        raise OwnedBridgeSupervisorError("owned Bridge launchd supervisor requires macOS")
    argv = verified_bridge_command(identity)
    check_activation = managed_owner_gate(identity)
    check_activation()
    # Copy only the already established sanitized child environment. The
    # Bridge's proxy credentials never travel through inherited env fields.
    environment = bridge_child_environment(None)
    try:
        child = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=None,
            stderr=None,
            env=environment,
            close_fds=True,
        )
    except OSError as exc:
        raise OwnedBridgeSupervisorError("owned Bridge child could not be started") from exc
    stop_event = threading.Event()

    def signal_stop(_sig: int, _frame: object) -> None:
        stop_event.set()

    old_term = signal.signal(signal.SIGTERM, signal_stop)
    old_int = signal.signal(signal.SIGINT, signal_stop)
    try:
        assert child.stdin is not None
        # Keep prior-generation recovery fail-closed. The current config cannot
        # establish which provider modes belonged to the previous generation.
        child.stdin.write(bootstrap_frame_bytes(None, prior_bridge_execution_stopped=False))
        child.stdin.flush()
        while child.poll() is None and not stop_event.wait(0.2):
            check_activation()
        if stop_event.is_set():
            return 0
        # Unsolicited Bridge exit is not a successful supervised lifecycle.
        return child.returncode if child.returncode not in (None, 0) else 1
    finally:
        _graceful_stop(child)
        signal.signal(signal.SIGTERM, old_term)
        signal.signal(signal.SIGINT, old_int)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="serverfs-owned-bridge-supervisor")
    parser.add_argument("--instance", required=True)
    args = parser.parse_args(argv)
    try:
        identity = InstanceIdentity(
            instance_id=args.instance, bridge_mode="owned", bridge_id=args.instance
        )
        return supervise(identity)
    except (OSError, ValueError, BrokenPipeError):
        # Never leak paths, command parameters, private config or credentials.
        print("owned Bridge supervision refused", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
