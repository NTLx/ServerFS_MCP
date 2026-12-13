"""One opt-in macOS SMAppService named-owned Core+Bridge acceptance.

Registers ONLY a random, freshly staged, private signed instance, never the
four default jobs. Uses synthetic credentials, no provider tasks or egress.
Rolls back Core then Bridge and verifies native statuses/PIDs and IPC cleanup.
Never discards state if registration or process ownership remains uncertain.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

import httpx2
from v0250_owned_core_direct_runtime_acceptance import PROTECTED, probe_core, production_baseline

from serverfs_mcp.darwin_instance_bridge_identity import named_owned_bridge_resources
from serverfs_mcp.darwin_instance_owned_lifecycle import (
    start_owned_pair,
    stop_owned_pair,
)
from serverfs_mcp.darwin_instance_owned_runtime import stage_owned_core_bridge
from serverfs_mcp.darwin_instance_runtime import _manager, darwin_service
from serverfs_mcp.darwin_instances import APP_NAME, instance_app_path, instance_service_home
from serverfs_mcp.instance_identity import InstanceIdentity

REPO = Path(__file__).resolve().parents[2]
BRIDGE_PYTHON = REPO / "agent_bridge/.venv/bin/python"
BUILD = REPO / "native/macos/service_manager/build.sh"


def _port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _native_preflight(identity: InstanceIdentity) -> None:
    app = instance_app_path(identity)
    manager = app / "Contents/MacOS/serverfs-service-manager"
    result = subprocess.run(
        [str(manager), "register-preflight", "agent-bridge"],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    try:
        doc = json.loads(result.stdout)
    except ValueError as exc:
        raise RuntimeError("native registration preflight response is invalid") from exc
    if (
        result.returncode != 0
        or doc.get("eligible") is not True
        or doc.get("instance_id") != identity.instance_id
    ):
        raise RuntimeError("native named Bridge registration preflight refused")


def _none_registered(identity: InstanceIdentity) -> bool:
    return all(
        _manager(identity, "status", component) in {"not-registered", "not-found"}
        and darwin_service._launchd_job_pid(
            identity.macos_label("bridge" if component == "agent-bridge" else "core")
        )
        is None
        for component in ("http-origin", "agent-bridge")
    )


def _no_owned_children(identity: InstanceIdentity, bridge_config: Path) -> bool:
    result = subprocess.run(
        ["ps", "-axo", "pid=,command="],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    if result.returncode != 0:
        return False
    # The signed launchers exec processes carrying these exact private
    # markers. An unknown matching process means ownership is not proven.
    return all(
        f"--macos-instance {identity.instance_id}" not in line
        and f"--instance {identity.instance_id}" not in line
        and str(bridge_config) not in line
        for line in result.stdout.splitlines()
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--managed", action="store_true")
    parser.add_argument("--managed-protocol", choices=("v1", "v2"), default="v2")
    args = parser.parse_args()
    protocol = args.managed_protocol if args.managed else "v1"
    if not args.execute:
        print("NOT_EXECUTED: explicit --execute is required")
        return 2
    if sys.platform != "darwin":
        raise RuntimeError("SMAppService acceptance requires macOS")
    baseline = (
        production_baseline()
        if args.managed
        else tuple(darwin_service._launchd_job_pid(label) for label in PROTECTED)
    )
    if not args.managed and any(pid is None for pid in baseline):
        raise RuntimeError("production launchd PID baseline incomplete")
    token = "v25-sm-" + secrets.token_hex(5)
    identity = InstanceIdentity(instance_id=token, bridge_mode="owned", bridge_id=token)
    root = instance_service_home(identity)
    owner = root.parent
    if owner.exists() or owner.is_symlink():
        raise RuntimeError("test owner already exists; no registration attempted")
    started = False
    registered = False
    cleaned = False
    errors: list[str] = []
    with tempfile.TemporaryDirectory(prefix="serverfs-v25-sm-native-") as temp:
        scratch = Path(temp).resolve(strict=True)
        port = _port()
        key = "synthetic-" + secrets.token_hex(16)
        try:
            workspace = scratch / "workdir"
            workspace.mkdir(mode=0o700)
            secrets_dir = scratch / "secrets"
            secrets_dir.mkdir(mode=0o700)
            config = secrets_dir / "serverfs.toml" if args.managed else scratch / "serverfs.toml"
            agent = (
                "[agent]\nenabled=true\n[agent.claude]\nenabled=true\n[agent.qoder]\nenabled=true\n"
                if args.managed
                else "[agent]\nenabled=true\n[agent.codex]\nenabled=true\n"
            )
            config.write_text(
                agent + "[[workdirs]]\nalias='synthetic'\n"
                f"path='{workspace}'\nread_only=false\n"
                "agent_mode='workspace-write'\n"
                + (
                    "agent_runtimes=['claude','qoder']\n"
                    if args.managed
                    else "agent_runtimes=['codex']\n"
                )
            )
            auxiliary = ""
            if args.managed:
                other = scratch / "auxiliary"
                other.mkdir(mode=0o700)
                auxiliary = (
                    "[[workdirs]]\nalias='auxiliary'\n"
                    f"path='{other}'\nread_only=false\n"
                    "agent_mode='workspace-write'\nagent_runtimes=['claude']\n"
                )
                config.write_text(config.read_text() + auxiliary)
            config.chmod(0o600)
            env_file = secrets_dir / "http.env"
            env_file.write_text(
                f"SERVERFS_HTTP_API_KEY={key}\n"
                f"SERVERFS_HTTP_ALLOWED_HOSTS=synthetic.test,127.0.0.1:{port}\n"
            )
            env_file.chmod(0o600)
            template = scratch / "template"
            subprocess.run(
                ["bash", str(BUILD), str(template)],
                check=True,
                capture_output=True,
                timeout=120,
            )
            if args.managed:
                staged = subprocess.run(
                    [
                        sys.executable,
                        "-B",
                        "-m",
                        "serverfs_mcp.darwin_instance_cli",
                        "--instance",
                        token,
                        "owned-stage",
                        "--managed-owned",
                        "--agent-protocol",
                        protocol,
                        "--config",
                        str(config),
                        "--env-file",
                        str(env_file),
                        "--http-port",
                        str(port),
                        "--hostname",
                        "synthetic.test",
                        "--template-app",
                        str(template / APP_NAME),
                        "--bridge-python",
                        str(BRIDGE_PYTHON),
                    ],
                    capture_output=True,
                    text=True,
                    timeout=180,
                )
                if staged.returncode:
                    raise RuntimeError("public managed Owned staging refused")
                assert json.loads(staged.stdout)["state"] == "staged-not-registered"
                config = root / "serverfs.toml"
                print("PUBLIC_MACOS_MANAGED_OWNED_STAGE=PASS", flush=True)
            else:
                stage_owned_core_bridge(
                    identity,
                    config,
                    env_file,
                    port,
                    "synthetic.test",
                    template / APP_NAME,
                    BRIDGE_PYTHON,
                )
            if args.managed and protocol == "v1":
                manifest = root / "services.json"
                original = manifest.read_bytes()
                manager = instance_app_path(identity) / "Contents/MacOS/serverfs-service-manager"
                try:
                    for corrupt in ("legacy-marker", "missing-policy-mode", "conflicting-marker"):
                        document = json.loads(original)
                        if corrupt == "legacy-marker":
                            document["core"].pop("agent_protocol")
                        elif corrupt == "missing-policy-mode":
                            document["core"].pop("policy_mode")
                        else:
                            document["services"]["agent-bridge"]["protocol_mode"] = "v2"
                        manifest.write_text(json.dumps(document))
                        for component in ("agent-bridge", "http-origin"):
                            refused = subprocess.run(
                                [str(manager), "register-preflight", component],
                                capture_output=True,
                                text=True,
                                timeout=20,
                            )
                            assert refused.returncode != 0
                            assert json.loads(refused.stdout)["eligible"] is False
                    print("MANAGED_V1_NATIVE_DOWNGRADE_REFUSED=PASS", flush=True)
                finally:
                    manifest.write_bytes(original)
            _native_preflight(identity)
            if not _none_registered(identity):
                raise RuntimeError("random test labels already registered")
            if args.managed:
                activated = subprocess.run(
                    [
                        sys.executable,
                        "-B",
                        "-m",
                        "serverfs_mcp.darwin_instance_cli",
                        "--instance",
                        token,
                        "owned-start",
                        "--config",
                        str(config),
                        "--http-port",
                        str(port),
                    ],
                    capture_output=True,
                    text=True,
                    timeout=180,
                )
                if activated.returncode:
                    # Only report known fixed refusal categories and synthetic
                    # log frame locations. Never print private paths or raw logs.
                    import re

                    for line in activated.stderr.splitlines():
                        match = re.fullmatch(
                            r"ServerFS macOS instance refused: managed initial activation "
                            r"(?:failed at|recovery is unverified at) ([a-z-]+)"
                            r"(?:; explicit recovery required)?",
                            line,
                        )
                        if match:
                            print("MANAGED_INITIAL_FAILURE_PHASE", match.group(1), flush=True)
                    for component in ("core", "bridge"):
                        path = root / "logs" / f"{component}.stderr.log"
                        if not path.is_file() or path.is_symlink():
                            continue
                        with path.open("rb") as log:
                            log.seek(max(0, path.stat().st_size - 32768))
                            tail = log.read(32768).decode("utf-8", errors="replace")
                        categories = (
                            "named Core Bridge binding refused",
                            "managed v1 owner activation is unverified",
                            "managed v1 loaded configuration differs",
                            "managed v1 policy scope differs",
                            "managed owner requires a generation",
                            "Streamable HTTP configuration error",
                            "Core policy generation is not authorized",
                            "invalid service manifest",
                            "owned Bridge policy or executable identity failed",
                            "owner activation is not authorized",
                            "owned Bridge policy or admission is unverified",
                        )
                        for category in categories:
                            if category in tail:
                                print(
                                    "MANAGED_INITIAL_LOG_CATEGORY", component, category, flush=True
                                )
                        reason = re.search(
                            r"named Core Bridge binding refused: owned Bridge policy or admission "
                            r"is unverified at ([A-Za-z0-9_.-]+:\d+)"
                            r"(?: \(([A-Za-z][A-Za-z0-9_]*) at ([A-Za-z0-9_.-]+:\d+)\))?"
                            r"(?: \(overlapping workdirs '([^'\r\n]{1,64})' and "
                            r"'([^'\r\n]{1,64})'\))?",
                            tail,
                        )
                        if reason:
                            print(
                                "MANAGED_INITIAL_BINDING_FAILURE",
                                reason.group(1),
                                reason.group(2) or "unknown",
                                reason.group(3) or "unknown",
                                reason.group(4) or "unknown",
                                reason.group(5) or "unknown",
                                flush=True,
                            )
                        frames = re.findall(r'File "[^"\n]*/([^/"\n]+)", line (\d+)', tail)
                        if frames:
                            print("MANAGED_INITIAL_LOG_FRAMES", component, frames[-8:], flush=True)
                    raise RuntimeError("public managed Owned activation refused")
                result = json.loads(activated.stdout)
                print("PUBLIC_MACOS_MANAGED_OWNED_START=PASS", flush=True)
            else:
                result = start_owned_pair(identity, config, port)
            registered = result["state"] == "enabled"
            if not registered:
                raise RuntimeError("owned pair was not enabled")
            url = f"http://127.0.0.1:{port}/mcp"
            with httpx2.Client(trust_env=False, timeout=2) as http:
                if http.get(url).status_code != 401:
                    raise RuntimeError("named Core anonymous authentication failed")
                if (
                    http.get(
                        url, headers={"Authorization": "Bearer intentionally-wrong"}
                    ).status_code
                    != 401
                ):
                    raise RuntimeError("named Core accepted foreign bearer credential")
            asyncio.run(
                probe_core(
                    port,
                    key,
                    agent_protocol=protocol,
                    expected_aliases={"synthetic", "auxiliary"} if args.managed else None,
                )
            )
            if args.managed:
                from serverfs_mcp import darwin_managed_readiness as readiness
                from serverfs_mcp.darwin_instance_owned_lifecycle import owned_instance_status

                def identities():
                    pids = [
                        darwin_service._launchd_job_pid(identity.macos_label(component))
                        for component in ("core", "bridge")
                    ]
                    assert all(pid is not None for pid in pids)
                    measured = tuple((pid, readiness.process_birth(pid)) for pid in pids)
                    assert all(birth is not None for _, birth in measured)
                    return measured

                def operator(verb):
                    process = subprocess.run(
                        [
                            sys.executable,
                            "-B",
                            "-m",
                            "serverfs_mcp.instance_operator",
                            verb,
                            "--instance",
                            identity.instance_id,
                            "--json",
                        ],
                        capture_output=True,
                        text=True,
                        timeout=180,
                    )
                    observed = json.loads(process.stdout)
                    if process.returncode:
                        print(
                            "MANAGED_OPERATOR_REFUSED",
                            verb,
                            process.returncode,
                            observed.get("reason_code"),
                            observed.get("configuration_state"),
                            flush=True,
                        )
                        for line in process.stderr.splitlines():
                            if line.startswith("managed pair failed at "):
                                print(line, flush=True)
                        raise RuntimeError("managed operator refused")
                    return observed

                resources = named_owned_bridge_resources(identity)
                binding_path = (
                    root / "owned-bridge-v2-binding.json"
                    if protocol == "v2"
                    else resources.config_path.parent / "owner-scope.json"
                )
                binding = json.loads(binding_path.read_bytes())
                generation_key = "generation" if protocol == "v2" else "prepared_generation"

                def aliases(document):
                    rows = document["workdirs" if protocol == "v2" else "prepared_scope"]
                    return {row["alias"] for row in rows}

                def retained_identity(document):
                    if protocol == "v2":
                        return {
                            row["alias"]: (row["key_id"], row["secret_hex"])
                            for row in document["workdirs"]
                        }
                    assert not (root / "owned-bridge-v2-binding.json").exists()
                    assert not (resources.state_dir / "core-grants.json").exists()
                    return {row["alias"]: row["root_sha256"] for row in document["retained_scope"]}

                ledger = resources.config_path.parent / "owner-installation.json"
                initial_ledger = ledger.read_bytes()
                first = identities()
                marker = "SIGNED" if protocol == "v2" else "V1"
                print(f"OWNED_INITIAL_{marker}_TASK_DISCOVERY=PASS", flush=True)
                config.write_text(config.read_text() + "description='metadata'\n")
                assert operator("restart")["configuration_state"] == "applied"
                second = identities()
                assert second[0] != first[0] and second[1] == first[1]
                print("OWNED_CORE_ONLY_RESTART=PASS", flush=True)
                config.write_text(config.read_text().replace("['claude','qoder']", "['claude']"))
                assert operator("validate")["configuration_state"] == "pending", (
                    "narrowing must be pending"
                )
                assert operator("restart")["configuration_state"] == "applied", (
                    "joint restart must apply"
                )
                third = identities()
                assert third[0] != second[0], "joint restart did not replace Core"
                assert third[1] != second[1], "joint restart did not replace Bridge"
                asyncio.run(
                    probe_core(
                        port,
                        key,
                        agent_protocol=protocol,
                        expected_aliases={"synthetic", "auxiliary"},
                    )
                )
                observed = owned_instance_status(identity)
                assert observed["configuration_state"] == "applied", "joint status must be applied"
                updated = json.loads(binding_path.read_bytes())
                assert updated[generation_key] != binding[generation_key], "generation unchanged"
                assert retained_identity(updated) == retained_identity(binding), (
                    "retained alias identity changed"
                )
                assert ledger.read_bytes() == initial_ledger, "installation ledger changed"
                print("OWNED_JOINT_RESTART_RUNTIME_NARROWING=PASS", flush=True)
                original = config.read_text()
                # Remove only the second alias, then restore its original root and credential.
                assert auxiliary in original
                config.write_text(original.replace(auxiliary, ""))
                assert operator("restart")["configuration_state"] == "applied"
                asyncio.run(
                    probe_core(
                        port,
                        key,
                        agent_protocol=protocol,
                        expected_aliases={"synthetic"},
                    )
                )
                removed = json.loads(binding_path.read_bytes())
                assert aliases(removed) == {"synthetic"}
                config.write_text(original)
                assert operator("restart")["configuration_state"] == "applied"
                asyncio.run(
                    probe_core(
                        port,
                        key,
                        agent_protocol=protocol,
                        expected_aliases={"synthetic", "auxiliary"},
                    )
                )
                restored = json.loads(binding_path.read_bytes())
                assert restored[generation_key] != removed[generation_key]
                assert aliases(restored) == {"synthetic", "auxiliary"}
                assert retained_identity(restored) == retained_identity(binding)
                assert ledger.read_bytes() == initial_ledger
                print("OWNED_JOINT_RESTART_RESTORES_ALIAS=PASS", flush=True)
            started = True
        except Exception as exc:
            # Do not expose private environment content or logs. For nested
            # async probe failures retain only leaf type and source locations,
            # not exception text, locals, file paths, or source lines.
            errors.append(type(exc).__name__ + ": " + str(exc))
            if isinstance(exc, BaseExceptionGroup):
                leaves = list(exc.exceptions)
                while leaves:
                    leaf = leaves.pop()
                    if isinstance(leaf, BaseExceptionGroup):
                        leaves.extend(leaf.exceptions)
                        continue
                    frames = []
                    tb = leaf.__traceback__
                    while tb is not None:
                        code = tb.tb_frame.f_code
                        frames.append(f"{Path(code.co_filename).name}:{tb.tb_lineno}")
                        tb = tb.tb_next
                    errors.append(type(leaf).__name__ + " at " + " -> ".join(frames[-8:]))
        finally:
            if owner.is_dir() and not owner.is_symlink():
                try:
                    stop_owned_pair(identity)
                except Exception as exc:
                    errors.append("scoped unregister failed: " + type(exc).__name__)

            # An application must never be deleted while registration,
            # launchd ownership or the supervised child is uncertain.
            resource = named_owned_bridge_resources(identity)
            sock_parent = resource.socket_path.parent
            if sock_parent.is_dir() and not sock_parent.is_symlink():
                try:
                    sock_parent.rmdir()
                except OSError:
                    errors.append("named Bridge socket namespace retained")
            try:
                inactive = _none_registered(identity) if owner.exists() else True
            except Exception:
                inactive = False
            no_children = _no_owned_children(identity, resource.config_path)
            if not inactive or not no_children or sock_parent.exists():
                errors.append("owned service state is not proven inactive; preserve instance")
            elif owner.is_dir() and not owner.is_symlink():
                if owner.name != token or owner.parent.name != "instances":
                    errors.append("synthetic owner cleanup identity mismatch")
                else:
                    try:
                        # Only this random test instance, absent before this
                        # function, can be discarded after native unregister
                        # and child-process proof. Never delete other state.
                        shutil.rmtree(owner)
                    except OSError:
                        errors.append("synthetic test owner cleanup refused")
            cleaned = not owner.exists()
    unchanged = (
        production_baseline()
        if args.managed
        else tuple(darwin_service._launchd_job_pid(label) for label in PROTECTED)
    ) == baseline
    if not unchanged:
        errors.append("production launchd PID baseline changed")
    payload = {
        "result": "PASS" if started and cleaned and not errors else "NOT_ACCEPTED",
        "smappservice_pair_usable": started,
        "scope": "unique-named-owned",
        "test_instance_removed": cleaned,
        "production_pids_unchanged": unchanged,
        "errors": errors,
        "retained_test_instance": token if not cleaned else None,
    }
    print(json.dumps(payload, sort_keys=True))
    return 0 if payload["result"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
