"""Historical v0.27 Owner/Core migration fixture using the released v0.29 packages.

Only called from the empty-installation, disposable hosted-runner fixture.
Retain original synthetic scope before startup; never manufacture receipts.
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import time

from serverfs_mcp.instance_identity import InstanceIdentity
from serverfs_mcp.instance_operator import LinuxOperator
from test_linux_v0250_http_e2e import _http_status, _tool


def capture_old_scope(python, owner, run):
    script = """
import json, sys
from dataclasses import asdict
from pathlib import Path
from serverfs_agent_bridge.config import BridgeConfig
from serverfs_agent_bridge.managed_reconciliation import capture_scope
config = BridgeConfig.load(Path(sys.argv[1]))
print(json.dumps([asdict(row) for row in capture_scope(tuple(config.policies._by_alias.values()))]))
"""
    return json.loads(run([str(python), "-I", "-B", "-c", script, str(owner / "config.json")]))


def start_legacy_core(data, owner, bridge_id, entry, port, image, policy, directory):
    i = entry["instance_id"]
    token = secrets.token_urlsafe(32)
    project = InstanceIdentity(i).linux_compose_project()
    directory.mkdir(mode=0o700)
    (directory / "serverfs.toml").write_bytes(policy.read_bytes())
    (directory / "serverfs.toml").chmod(0o600)
    empty = data / "disabled"
    if not empty.exists():
        empty.mkdir(mode=0o700)
        (empty / ".serverfs-disabled").touch()
    env = {
        "SERVERFS_HTTP_API_KEY": token,
        "SERVERFS_HTTP_HOST": "0.0.0.0",
        "SERVERFS_HTTP_PORT": "8000",
        "SERVERFS_HTTP_ALLOWED_HOSTS": f"127.0.0.1:{port}",
        "SERVERFS_AGENT_BRIDGE_ENABLED": "true",
        "SERVERFS_LINUX_INSTANCE_ID": i,
        "SERVERFS_LINUX_BRIDGE_ID": bridge_id,
        "SERVERFS_LINUX_V25_BRIDGE_BINDING_FILE": (
            "/run/serverfs-core-bridge-binding/core-bridge-binding.json"
        ),
        "SERVERFS_AGENT_BRIDGE_SOCKET": "/run/serverfs-agent-bridge/bridge.sock",
        "SERVERFS_AGENT_LOCK_DIR": "/run/serverfs-agent-locks",
        "WORKDIR_01_ALIAS": entry["alias"],
        "WORKDIR_01_REPO_OPS_ENABLED": "true",
    }
    mounts = []
    for slot in range(1, 17):
        env[f"WORKDIR_{slot:02d}_READ_ONLY"] = "true"
        mounts.append(
            {
                "type": "bind",
                "source": entry["host_path"] if slot == 1 else str(empty),
                "target": f"/workdirs/{slot:02d}",
                "read_only": True,
            }
        )
    for target, source in (
        ("/run/serverfs-agent-bridge", owner / "bridge/run"),
        ("/run/serverfs-agent-locks", owner / "bridge/locks"),
        ("/run/serverfs-core-bridge-binding", owner / "core-bindings" / i),
    ):
        mounts.append({"type": "bind", "source": str(source), "target": target, "read_only": True})
    document = {
        "services": {
            "serverfs-mcp": {
                "image": image,
                "command": ["python", "-m", "serverfs_mcp"],
                "user": f"{os.getuid()}:{os.getgid()}",
                "restart": "no",
                "read_only": True,
                "tmpfs": ["/tmp"],
                "cap_drop": ["ALL"],
                "security_opt": ["no-new-privileges:true"],
                "environment": env,
                "ports": [f"127.0.0.1:{port}:8000"],
                "volumes": mounts,
            }
        }
    }
    path = data / (i + ".json")
    path.write_text(json.dumps(document))
    path.chmod(0o600)
    compose = ("compose", "-p", project, "-f", str(path))
    docker = LinuxOperator._docker
    docker(*compose, "up", "-d", "--no-build", "--pull", "never")
    identifier = docker(
        "ps", "-q", "--no-trunc", "--filter", f"label=com.docker.compose.project={project}"
    )
    assert len(identifier) == 64
    deadline = time.monotonic() + 25
    while time.monotonic() < deadline:
        if _http_status(port) == 401:
            break
        time.sleep(0.25)
    else:
        raise AssertionError("historical Core did not become ready")
    response = asyncio.run(
        _tool(port, token, "read_text_file", {"workdir": entry["alias"], "path": "marker.txt"})
    )
    assert not response.is_error and entry["alias"] in str(response.content)
    docker(*compose, "stop")
    return identifier, token


def publish_migration(
    baseline_python, bridge_python, bridge_source, run, bridge, mode, image, entries, scope, paths
):
    # Execute the two exact predecessor packages, not candidate modules.
    # Exercise the internal coordinator with independently retained old
    # scope rather than claim acceptance of the production migration CLI.
    script = """
import json, site, sys, traceback
from pathlib import Path
sys.path.append(sys.argv[1])
site.addsitedir(sys.argv[2])
from serverfs_mcp import SERVER_VERSION
from serverfs_agent_bridge.managed_reconciliation import ScopeEntry
from serverfs_mcp.linux_legacy_migration import coordinate_legacy_bridge_publication
from importlib.metadata import version
assert SERVER_VERSION == version("serverfs-agent-bridge") == "0.29.0"
bridge, mode, generation, image, methods, scope, paths = json.load(sys.stdin)
try:
    result = coordinate_legacy_bridge_publication(
        bridge, mode=mode, methods_by_core={i: frozenset(v) for i,v in methods.items()},
        verified_old_scope=tuple(ScopeEntry(**row) for row in scope),
        generation=generation, core_policy_directories={i: Path(v) for i,v in paths.items()},
        target_image=image,
    )
    assert result["phase"] == "blocked"
except Exception as exc:
    print(type(exc).__name__, getattr(exc, "reason", ""),
          [(Path(f.filename).name, f.name, f.lineno) for f in
           traceback.extract_tb(exc.__traceback__)], file=sys.stderr)
    raise SystemExit(2)
"""
    bridge_site = run(
        [
            str(bridge_python),
            "-I",
            "-B",
            "-c",
            "import sysconfig; print(sysconfig.get_path('purelib'))",
        ]
    )
    run(
        [str(baseline_python), "-I", "-B", "-c", script, str(bridge_source / "src"), bridge_site],
        input_text=json.dumps(
            [
                bridge,
                mode,
                secrets.token_hex(16),
                image,
                {entry["instance_id"]: entry["methods"] for entry in entries},
                scope,
                {i: str(path) for i, path in paths.items()},
            ]
        ),
        timeout=180,
    )
