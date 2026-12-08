"""Read-only legacy Docker attachment discovery and negative evidence cases."""

from __future__ import annotations

import copy
import json
import os
import secrets
from pathlib import Path

import pytest

from serverfs_mcp.instance_operator import LinuxOperator
from serverfs_mcp.linux_legacy_bridge_inventory import (
    capture_stopped_legacy_docker_attachments,
    require_legacy_docker_attachments_inhibited,
)
from serverfs_mcp.linux_legacy_migration import LegacyMigrationError
from serverfs_mcp.workdirs import DISABLED_SENTINEL


@pytest.fixture
def topology(tmp_path, monkeypatch):
    home = tmp_path.resolve()
    monkeypatch.setenv("HOME", str(home))
    root = home / ".config/serverfs-agent-bridge/instances/bridge-one"
    for name in ("bridge/run", "bridge/locks", "core-bindings/core-a", "core-bindings/core-b"):
        (root / name).mkdir(parents=True)
    empty = home / "empty"
    empty.mkdir()
    (empty / DISABLED_SENTINEL).touch()

    def core(name, identifier, slot):
        workdir = home / name
        workdir.mkdir()
        env = [
            "SERVERFS_HTTP_API_KEY=" + "z" * 48,
            "SERVERFS_HTTP_ALLOWED_HOSTS=127.0.0.1:18881",
            "SERVERFS_AGENT_BRIDGE_ENABLED=true",
            "SERVERFS_AGENT_BRIDGE_SOCKET=/run/serverfs-agent-bridge/bridge.sock",
            "SERVERFS_AGENT_LOCK_DIR=/run/serverfs-agent-locks",
            "SERVERFS_LINUX_BRIDGE_ID=bridge-one",
            f"SERVERFS_LINUX_INSTANCE_ID={name}",
            "SERVERFS_LINUX_V25_BRIDGE_BINDING_FILE="
            "/run/serverfs-core-bridge-binding/core-bridge-binding.json",
            f"WORKDIR_{slot:02d}_ALIAS=repo",
            f"WORKDIR_{slot:02d}_READ_ONLY=false",
            f"WORKDIR_{slot:02d}_AGENT_MODE=workspace-write",
            f"WORKDIR_{slot:02d}_AGENT_RUNTIMES=codex",
        ]
        mounts = [
            {
                "Type": "bind",
                "Source": str(workdir if i == slot else empty),
                "Destination": f"/workdirs/{i:02d}",
                "RW": i == slot,
            }
            for i in range(1, 17)
        ]
        for target, path in (
            ("/run/serverfs-agent-bridge", root / "bridge/run"),
            ("/run/serverfs-agent-locks", root / "bridge/locks"),
            ("/run/serverfs-core-bridge-binding", root / "core-bindings" / name),
        ):
            mounts.append(
                {
                    "Type": "bind",
                    "Source": str(path),
                    "Destination": target,
                    "RW": False,
                }
            )
        return {
            "Id": identifier * 64,
            "Image": "sha256:" + "e" * 64,
            "Config": {
                "Env": env,
                "Labels": {
                    "com.docker.compose.service": "serverfs-mcp",
                    "com.docker.compose.project": f"serverfs-{name}",
                },
                "User": f"{os.getuid()}:{os.getgid()}",
                "Cmd": ["python", "-m", "serverfs_mcp"],
                "Entrypoint": None,
            },
            "State": {"Status": "exited", "Running": False, "Pid": 0},
            "HostConfig": {
                "Privileged": False,
                "ReadonlyRootfs": True,
                "CapDrop": ["ALL"],
                "SecurityOpt": ["no-new-privileges:true"],
                "RestartPolicy": {"Name": "no", "MaximumRetryCount": 0},
            },
            "Mounts": mounts,
        }

    records = [core("core-a", "a", 1), core("core-b", "b", 3)]
    records.append(
        {
            "Id": "c" * 64,
            "Config": {"Env": ["UNRELATED=true"]},
            "Mounts": [],
        }
    )
    calls = []
    image = {
        "Id": "sha256:" + "e" * 64,
        "Config": {
            "Labels": {"io.modelcontextprotocol.server.name": "io.github.NTLx/serverfs-mcp"}
        },
    }

    def docker(*args):
        calls.append(args)
        if args == ("ps", "-aq", "--no-trunc"):
            return "\n".join(row["Id"] for row in records)
        if args[:2] == ("container", "inspect"):
            return json.dumps([next(row for row in records if row["Id"] == args[2])])
        if args[:2] == ("image", "inspect"):
            return json.dumps([image])
        raise AssertionError("unexpected native mutation")

    monkeypatch.setattr(LinuxOperator, "_docker", staticmethod(docker))
    return root, records, calls, image


@pytest.mark.parametrize(
    "case", ["ok", "file-permission", "runtime", "alias", "root", "auth", "extra-option"]
)
def test_legacy_bridge_core_projection(topology, case):
    from serverfs_mcp.instance_operator import _publish
    from serverfs_mcp.linux_legacy_migration import plan_legacy_bridge_core
    from serverfs_mcp.managed_activation import (
        ActivationError,
        ActivationRecord,
        hold_activation,
        read_record,
        require_activation,
    )
    from serverfs_mcp.managed_policy_input import capture_candidate

    root, records, _, _ = topology
    for record in records[:2]:
        record["HostConfig"]["PortBindings"] = {
            "8000/tcp": [{"HostIp": "127.0.0.1", "HostPort": "18881"}]
        }
    if case == "auth":
        records[0]["Config"]["Env"][0] = "SERVERFS_HTTP_API_KEY=short"
    if case == "extra-option":
        records[0]["Config"]["Env"].append("SERVERFS_MAX_LIST_ENTRIES=123")
    attachments = capture_stopped_legacy_docker_attachments("bridge-one")
    require_legacy_docker_attachments_inhibited("bridge-one", attachments)
    entry = attachments[0]
    alias, source, _ = entry.mounts[0]
    directory = Path.home() / "candidate"
    directory.mkdir(mode=0o700)
    raw = (
        "[agent]\nenabled = true\n[agent.codex]\nenabled = true\n"
        "[[workdirs]]\n"
        f"alias = '{'other' if case == 'alias' else alias}'\n"
        f"path = '{source}'\n"
        "read_only = false\nagent_mode = 'workspace-write'\n"
        "agent_runtimes = ['codex']\n"
    ).encode()
    if case == "file-permission":
        raw += b"allow_hidden = true\n"
    if case == "runtime":
        raw = raw.replace(b"agent_runtimes = ['codex']", b"agent_runtimes = ['claude']").replace(
            b"[agent.codex]", b"[agent.claude]"
        )
    if case == "root":
        source.rename(source.with_name("original-root"))
        source.mkdir()
    _publish(directory, "serverfs.toml", raw)
    candidate = capture_candidate(directory, protected_directories=(root,))
    if case != "ok":
        with pytest.raises(LegacyMigrationError, match="not equivalent"):
            plan_legacy_bridge_core(entry, candidate, bridge_id="bridge-one", generation="a" * 32)
        assert not (directory / "core.json").exists()
        return
    legacy, plan = plan_legacy_bridge_core(
        entry, candidate, bridge_id="bridge-one", generation="a" * 32
    )
    assert legacy.toml == raw and legacy.bearer == "z" * 48
    assert not plan.recreate_core and plan.bindings[0].slot == 1
    doc = json.loads(plan.payload)
    assert doc["owner"] == {
        "core_id": "core-a",
        "bridge_id": "bridge-one",
        "generation": "a" * 32,
    }
    assert doc["slots"][0]["scope"]["agent_runtimes"] == ["codex"]
    derived = directory / "derived"
    derived.mkdir(mode=0o700)
    with hold_activation(derived) as write:
        gate = ActivationRecord("blocked", plan.revision, "a" * 32)
        write(gate)
        _publish(derived, "core.json", plan.payload)
        assert read_record(derived) == gate
        assert (derived / "core.json").read_bytes() == plan.payload
        with pytest.raises(ActivationError, match="not authorized"):
            require_activation(derived, plan.revision)
    assert not (directory / ".env").exists()
    require_legacy_docker_attachments_inhibited("bridge-one", attachments)


@pytest.mark.parametrize(
    "case",
    [
        "ok",
        "unlocked",
        "generation",
        "tamper",
        "drift",
        "publish",
        "publish-tamper",
        "publish-network",
        "publish-image",
        "connector-stage",
        "connector-drift",
        "connector-publish",
        "connector-publish-drift",
        "connector-publish-seal",
        "connector-publish-occupied",
    ],
)
def test_blocked_owner_core_stage(topology, case, monkeypatch):
    import hashlib
    from contextlib import ExitStack
    from types import SimpleNamespace

    from serverfs_mcp.instance_operator import _publish
    from serverfs_mcp.linux_legacy_migration import (
        _capture_legacy_bridge_connector_plan,
        _capture_legacy_core_policy,
        plan_legacy_bridge_core,
        publish_blocked_legacy_bridge_cores,
        stage_blocked_legacy_bridge_cores,
    )
    from serverfs_mcp.managed_activation import (
        ActivationError,
        ActivationRecord,
        hold_activation,
        read_record,
        require_activation,
    )

    root, records, _, image = topology
    records.pop(0)
    project = "serverfs-core-b"
    network_id = "9" * 64
    record = records[0]
    record["HostConfig"]["NetworkMode"] = project + "_default"
    record["NetworkSettings"] = {"Networks": {project + "_default": {"NetworkID": network_id}}}
    network = {
        "Id": network_id,
        "Name": project + "_default",
        "Driver": "bridge",
        "Internal": False,
        "Containers": {},
        "Labels": {"com.docker.compose.project": project, "com.docker.compose.network": "default"},
    }
    target_image = "sha256:" + "d" * 64
    docker = LinuxOperator._docker
    networks = {network_id: network}
    connector_case = case.startswith("connector-")
    if connector_case:
        from serverfs_mcp.linux_managed_connector import COMMAND, ENTRYPOINT, TOKEN_TARGET

        credential_dir = Path.home() / "old-connector"
        credential_dir.mkdir(mode=0o700)
        token = credential_dir / "token"
        token.write_bytes(b"fixture-" + b"a" * 32)
        token.chmod(0o600)
        cf_image = "sha256:" + "f" * 64
        cf_id = "f" * 64
        layout = {
            "serverfs_internal": True,
            "serverfs_file_ingress": True,
            "serverfs_http_ingress": False,
            "tunnel_egress": False,
        }
        identifiers = {name: str(i) * 64 for i, name in enumerate(layout, 1)}
        networks = {
            identifier: {
                "Id": identifier,
                "Name": f"{project}_{name}",
                "Driver": "bridge",
                "Internal": layout[name],
                "Containers": {},
                "Labels": {
                    "com.docker.compose.project": project,
                    "com.docker.compose.network": name,
                },
            }
            for name, identifier in identifiers.items()
        }
        record["HostConfig"]["NetworkMode"] = project + "_serverfs_internal"
        record["NetworkSettings"]["Networks"] = {
            f"{project}_{name}": {"NetworkID": identifier}
            for name, identifier in identifiers.items()
            if name != "tunnel_egress"
        }
        record["Config"]["Env"][1] = (
            "SERVERFS_HTTP_ALLOWED_HOSTS=127.0.0.1:18881,serverfs-mcp:8000,fixture.invalid"
        )
        records.append(
            {
                "Id": cf_id,
                "Created": "fixture",
                "Name": "/fixture-cloudflared",
                "Image": cf_image,
                "Config": {
                    "Labels": {
                        "com.docker.compose.project": project,
                        "com.docker.compose.service": "cloudflared",
                    },
                    "User": record["Config"]["User"],
                    "Entrypoint": ENTRYPOINT,
                    "Cmd": COMMAND,
                    "Env": [],
                },
                "HostConfig": {
                    **record["HostConfig"],
                    "NetworkMode": project + "_serverfs_internal",
                    "PortBindings": {},
                },
                "Mounts": [
                    {"Type": "bind", "Source": str(token), "Destination": TOKEN_TARGET, "RW": False}
                ],
                "State": {
                    "Status": "exited",
                    "Running": False,
                    "Pid": 0,
                    "StartedAt": "fixture-start",
                    "FinishedAt": "fixture-stop",
                },
                "NetworkSettings": {
                    "Networks": {
                        f"{project}_{name}": {"NetworkID": identifiers[name]}
                        for name in ("serverfs_internal", "tunnel_egress")
                    }
                },
            }
        )

    def native(*args):
        if args[:2] == ("network", "ls"):
            return "\n".join(networks)
        if args[:2] == ("network", "inspect"):
            return json.dumps([networks[args[2]]])
        if connector_case and args == ("image", "inspect", cf_image):
            return json.dumps([{"Id": cf_image, "Config": {"Entrypoint": ENTRYPOINT, "Env": []}}])
        if args == ("image", "inspect", target_image):
            return json.dumps([{**image, "Id": target_image}])
        return docker(*args)

    monkeypatch.setattr(LinuxOperator, "_docker", staticmethod(native))
    records[0]["HostConfig"]["PortBindings"] = {
        "8000/tcp": [{"HostIp": "127.0.0.1", "HostPort": "18881"}]
    }
    expected = capture_stopped_legacy_docker_attachments("bridge-one")
    generation = "a" * 32
    state = root / "bridge/state"
    stage = root / "legacy-v027-migration"
    for path in (root, *root.rglob("*"), *root.parents):
        if path == Path.home().parent:
            break
        if path.is_dir():
            path.chmod(0o700)

    def ensure_directory(path):
        path.mkdir(parents=True, exist_ok=True)
        for parent in (path, *path.parents):
            if parent == root:
                break
            parent.chmod(0o700)

    def file(path, raw, mode=0o600):
        ensure_directory(path.parent)
        _publish(path.parent, path.name, raw)
        path.chmod(mode)

    policies, bindings = {}, []
    for entry in expected:
        alias, source, target = entry.mounts[0]
        directory = Path.home() / "core-policies" / entry.core_id
        directory.parent.mkdir(mode=0o700, exist_ok=True)
        directory.mkdir(mode=0o700)
        raw = (
            "[agent]\nenabled = true\n[agent.codex]\nenabled = true\n"
            "[[workdirs]]\n"
            f"alias = '{alias}'\npath = '{source}'\nread_only = false\n"
            "agent_mode = 'workspace-write'\nagent_runtimes = ['codex']\n"
        ).encode()
        _publish(directory, "serverfs.toml", raw)
        policies[entry.core_id] = (directory, _capture_legacy_core_policy(directory, root))
        old = {
            "schema_version": 2,
            "instance_id": entry.core_id,
            "core_id": entry.core_id,
            "bridge_id": "bridge-one",
            "key_id": "fixture",
            "secret_hex": "a" * 64,
            "socket_path": "/run/serverfs-agent-bridge/bridge.sock",
            "workdirs": [{"alias": alias, "workdir_path": target, "policy_revision": "f" * 64}],
        }
        new = {**old, "schema_version": 3, "generation": generation}
        bindings.append((entry.core_id, new))
        name = "core-bridge-binding.json"
        file(stage / "backup/core-bindings" / entry.core_id / name, json.dumps(old).encode(), 0o400)
        raw = json.dumps(new).encode()
        file(stage / "prepared/core-bindings" / entry.core_id / name, raw, 0o400)
        file(root / "core-bindings" / entry.core_id / name, raw, 0o400)
    config = json.dumps({"managed_generation": generation}).encode()
    file(root / "config.json", config)
    file(stage / "prepared/config.json", config)
    file(state / "core-grants.json", b"{}")
    file(stage / "prepared/bridge/state/core-grants.json", b"{}")
    fence = ActivationRecord(
        "blocked",
        hashlib.sha256(b"serverfs-owner-generation-v1\0" + bytes.fromhex(generation)).hexdigest(),
        generation,
    )
    with hold_activation(stage / "prepared/bridge/state") as write:
        write(fence)
    checks = 0

    def inhibited():
        nonlocal checks
        checks += 1
        if case == "drift" and checks == 3:
            records[0]["State"]["Running"] = True
        if case == "connector-drift" and checks == 3:
            token.write_bytes(b"fixture-" + b"b" * 32)

    kwargs = dict(
        expected=expected,
        policies=policies,
        generation=generation,
        owner_candidate=SimpleNamespace(bindings=tuple(bindings)),
        verify_inhibited=inhibited,
    )
    with ExitStack() as stack:
        if case != "unlocked":
            for directory, _ in policies.values():
                stack.enter_context(hold_activation(directory))
        write = stack.enter_context(hold_activation(state))
        write(fence)
        if case == "generation":
            kwargs["generation"] = "b" * 32
        if case == "tamper":
            path = stage / "backup/core-bindings" / expected[0].core_id
            binding = path / "core-bridge-binding.json"
            binding.chmod(0o600)
            raw = json.loads(binding.read_bytes())
            raw["key_id"] = "changed"
            binding.write_text(json.dumps(raw))
            binding.chmod(0o400)
        if connector_case:
            entry = expected[0]
            directory, policy = policies[entry.core_id]
            legacy, _ = plan_legacy_bridge_core(
                entry, policy, bridge_id="bridge-one", generation=generation
            )
            connector_plan = _capture_legacy_bridge_connector_plan(entry, legacy, directory, root)
            kwargs["connector_plans"] = {entry.core_id: connector_plan}
        if case not in {
            "ok",
            "publish",
            "publish-tamper",
            "publish-network",
            "publish-image",
            "connector-stage",
            "connector-publish",
            "connector-publish-drift",
            "connector-publish-seal",
            "connector-publish-occupied",
        }:
            with pytest.raises(LegacyMigrationError):
                stage_blocked_legacy_bridge_cores("bridge-one", **kwargs)
        else:
            stage_blocked_legacy_bridge_cores("bridge-one", **kwargs)
            for entry in expected:
                prepared = stage / "prepared/core-bindings" / entry.core_id
                backup = stage / "backup/core-bindings" / entry.core_id
                assert json.loads((backup / "container.json").read_bytes()) == entry.record
                if connector_case:
                    assert json.loads((backup / "connector-plan.json").read_bytes()) == (
                        connector_plan
                    )
                    assert connector_plan["credential_sha256"]["cloudflare.token"] == (
                        hashlib.sha256(token.read_bytes()).hexdigest()
                    )
                    assert not (backup / "cloudflare.token").exists()
                assert (prepared / "serverfs.toml").read_bytes() == policies[entry.core_id][
                    1
                ].snapshot.raw
                gate = read_record(prepared)
                assert gate.transaction == generation
                projection = (prepared / "core.json").read_bytes()
                assert gate.revision == hashlib.sha256(projection).hexdigest()
                with pytest.raises(ActivationError, match="not authorized"):
                    require_activation(prepared, gate.revision)
            with pytest.raises(LegacyMigrationError, match="already exists"):
                stage_blocked_legacy_bridge_cores("bridge-one", **kwargs)
            if case.startswith(("publish", "connector-publish")):
                if case == "publish-tamper":
                    path = stage / "prepared/core-bindings" / expected[0].core_id / "core.json"
                    path.write_bytes(path.read_bytes() + b"\n")
                if case == "publish-network":
                    network["Containers"]["f" * 64] = {}
                publication = dict(
                    **kwargs,
                    mode="owned",
                    image=target_image if case != "publish-image" else image["Id"],
                )
                if case == "publish-image":
                    image["Config"]["Labels"] = {}
                if case == "connector-publish-drift":
                    token.write_bytes(b"fixture-" + b"c" * 32)
                if case == "connector-publish-seal":
                    seal_path = backup / "connector-plan.json"
                    seal_path.write_bytes(b"{}")
                if case == "connector-publish-occupied":
                    _publish(directory, "cloudflare.token", b"unrelated-existing-input")
                if case in {"publish", "connector-publish"}:
                    publish_blocked_legacy_bridge_cores("bridge-one", **publication)
                else:
                    with pytest.raises(LegacyMigrationError):
                        publish_blocked_legacy_bridge_cores("bridge-one", **publication)
    for entry in expected:
        directory, _ = policies[entry.core_id]
        if case in {"publish", "connector-publish"}:
            operator = LinuxOperator(entry.core_id, base=directory.parent)
            assert operator.image == target_image and operator.bridge_id == "bridge-one"
            assert operator._previous(None)[0].slot == 3
            if connector_case:
                assert set(operator.connectors) == {"cloudflared"}
                assert (directory / "cloudflare.token").read_bytes() == token.read_bytes()
                assert json.loads((directory / "legacy-v0270.json").read_bytes())["schema"] == 3
                assert operator._allowed_hosts().split(",") == [
                    "127.0.0.1:18881",
                    "serverfs-mcp:8000",
                    "fixture.invalid",
                ]
            assert read_record(directory / "derived").phase == "blocked"
            with pytest.raises(ActivationError, match="not authorized"):
                require_activation(
                    directory / "derived", read_record(directory / "derived").revision
                )
        else:
            assert not (directory / ".env").exists()
            if case == "connector-publish-occupied":
                assert (directory / "cloudflare.token").read_bytes() == b"unrelated-existing-input"
            elif connector_case:
                assert not (directory / "cloudflare.token").exists()


def test_complete_local_inventory_uses_native_mounts_without_returning_secrets(topology):
    _, records, calls, _ = topology
    before = copy.deepcopy(records)
    attachments = capture_stopped_legacy_docker_attachments("bridge-one")
    assert [entry.core_id for entry in attachments] == ["core-a", "core-b"]
    assert [entry.mounts[0][2] for entry in attachments] == ["/workdirs/01", "/workdirs/03"]
    assert "z" * 48 not in repr(attachments)
    assert all(len(entry.root_identities) == 19 for entry in attachments)
    assert records == before
    assert calls.count(("ps", "-aq", "--no-trunc")) == 2


@pytest.mark.parametrize(
    "case",
    [
        "running",
        "extra",
        "wrong-bind",
        "rw-bind",
        "duplicate-core",
        "wrong-project",
        "managed",
        "foreign-consumer",
        "symlink-consumer",
        "image",
        "missing-slot",
        "wrong-permission",
        "writable-rootfs",
        "added-capability",
        "missing-cap-drop",
        "missing-no-new-privileges",
        "host-network",
        "shared-pid",
        "shared-ipc",
        "volumes-from",
    ],
)
def test_legacy_inventory_refuses_ambiguous_native_consumers(topology, case):
    root, records, _, image = topology
    first = records[0]
    if case == "running":
        first["State"]["Running"] = True
    elif case == "extra":
        first["Mounts"].append(
            {
                "Type": "bind",
                "Source": str(root),
                "Destination": "/extra",
                "RW": False,
            }
        )
    elif case == "wrong-bind":
        first["Mounts"][-1]["Source"] = str(root / "core-bindings/core-b")
    elif case == "rw-bind":
        first["Mounts"][-1]["RW"] = True
    elif case == "duplicate-core":
        duplicate = copy.deepcopy(first)
        duplicate["Id"] = "d" * 64
        records.append(duplicate)
    elif case == "wrong-project":
        first["Config"]["Labels"]["com.docker.compose.project"] = "wrong"
    elif case == "managed":
        first["Config"]["Env"].append("SERVERFS_CORE_POLICY_MODE=managed-shared")
    elif case in {"foreign-consumer", "symlink-consumer"}:
        source = root
        if case == "symlink-consumer":
            source = root.parent / "alias"
            source.symlink_to(root, target_is_directory=True)
        records[-1]["Mounts"].append(
            {
                "Type": "bind",
                "Source": str(source),
                "Destination": "/elsewhere",
                "RW": True,
            }
        )
    elif case == "image":
        image["Config"]["Labels"].clear()
    elif case == "missing-slot":
        first["Mounts"].pop(4)
    elif case == "wrong-permission":
        first["Mounts"][0]["RW"] = False
    elif case == "writable-rootfs":
        first["HostConfig"]["ReadonlyRootfs"] = False
    elif case == "added-capability":
        first["HostConfig"]["CapAdd"] = ["SYS_ADMIN"]
    elif case == "missing-cap-drop":
        first["HostConfig"]["CapDrop"] = []
    elif case == "missing-no-new-privileges":
        first["HostConfig"]["SecurityOpt"] = []
    elif case == "host-network":
        first["HostConfig"]["NetworkMode"] = "host"
    elif case == "shared-pid":
        first["HostConfig"]["PidMode"] = "host"
    elif case == "shared-ipc":
        first["HostConfig"]["IpcMode"] = "container:other"
    elif case == "volumes-from":
        first["HostConfig"]["VolumesFrom"] = ["other"]
    with pytest.raises(LegacyMigrationError, match="inventory is unverified"):
        capture_stopped_legacy_docker_attachments("bridge-one")


def _connector(project="serverfs-core-a", service="cloudflared", identifier="f"):
    return {
        "Id": identifier * 64,
        "Config": {
            "Env": ["TOKEN=" + "q" * 48],
            "Labels": {
                "com.docker.compose.project": project,
                "com.docker.compose.service": service,
            },
        },
        "State": {"Status": "exited", "Running": False, "Pid": 0},
        "HostConfig": {"RestartPolicy": {"Name": "no", "MaximumRetryCount": 0}},
        "Mounts": [],
    }


def test_stopped_project_connectors_are_included_without_leaking_secrets(topology):
    _, records, _, _ = topology
    records.extend([_connector(), _connector(service="openai-tunnel", identifier="9")])
    result = capture_stopped_legacy_docker_attachments("bridge-one")
    assert result[0].connectors == (records[-2], records[-1])
    assert result[1].connectors == ()
    assert "q" * 48 not in repr(result)


@pytest.mark.parametrize("target", ["core", "connector"])
def test_publication_requires_native_restart_inhibition(topology, target):
    _, records, _, _ = topology
    peer = _connector()
    records.append(peer)
    observed = capture_stopped_legacy_docker_attachments("bridge-one")
    require_legacy_docker_attachments_inhibited("bridge-one", observed)
    affected = records[0] if target == "core" else peer
    affected["HostConfig"]["RestartPolicy"]["Name"] = "always"
    with pytest.raises(LegacyMigrationError, match="inventory changed"):
        require_legacy_docker_attachments_inhibited("bridge-one", observed)
    changed = capture_stopped_legacy_docker_attachments("bridge-one")
    with pytest.raises(LegacyMigrationError, match="automatic restart"):
        require_legacy_docker_attachments_inhibited("bridge-one", changed)


def test_publication_refuses_new_attachment_project_peer(topology):
    _, records, _, _ = topology
    observed = capture_stopped_legacy_docker_attachments("bridge-one")
    records.append(_connector())
    with pytest.raises(LegacyMigrationError, match="inventory changed"):
        require_legacy_docker_attachments_inhibited("bridge-one", observed)


@pytest.mark.parametrize("case", ["running", "unknown-service", "duplicate", "changed"])
def test_project_connector_inventory_refuses_ambiguous_state(topology, monkeypatch, case):
    _, records, _, _ = topology
    connector = _connector()
    records.append(connector)
    if case == "running":
        connector["State"].update(Status="running", Running=True, Pid=123)
    elif case == "unknown-service":
        connector["Config"]["Labels"]["com.docker.compose.service"] = "unknown"
    elif case == "duplicate":
        records.append(_connector(identifier="9"))
    else:
        original = LinuxOperator._docker
        count = 0

        def docker(*args):
            nonlocal count
            if args == ("ps", "-aq", "--no-trunc"):
                count += 1
                if count == 2:
                    connector["Config"]["Env"] = ["TOKEN=changed"]
            return original(*args)

        monkeypatch.setattr(LinuxOperator, "_docker", staticmethod(docker))
    with pytest.raises(LegacyMigrationError, match="inventory is unverified"):
        capture_stopped_legacy_docker_attachments("bridge-one")


def test_native_mount_enumeration_order_is_not_identity(topology, monkeypatch):
    _, records, _, _ = topology
    original = LinuxOperator._docker
    count = 0

    def docker(*args):
        nonlocal count
        if args == ("ps", "-aq", "--no-trunc"):
            count += 1
            if count == 2:
                records[0]["Mounts"].reverse()
                records[1]["Mounts"].reverse()
        return original(*args)

    monkeypatch.setattr(LinuxOperator, "_docker", staticmethod(docker))
    result = capture_stopped_legacy_docker_attachments("bridge-one")
    assert [entry.core_id for entry in result] == ["core-a", "core-b"]


def test_same_path_replacement_between_native_snapshots_refuses(topology, monkeypatch):
    _, records, _, _ = topology
    original = LinuxOperator._docker
    count = 0

    def docker(*args):
        nonlocal count
        if args == ("ps", "-aq", "--no-trunc"):
            count += 1
            if count == 2:
                path = Path(records[0]["Mounts"][0]["Source"])
                path.rename(path.with_name("old-root"))
                path.mkdir()
        return original(*args)

    monkeypatch.setattr(LinuxOperator, "_docker", staticmethod(docker))
    with pytest.raises(LegacyMigrationError):
        capture_stopped_legacy_docker_attachments("bridge-one")


def test_native_docker_stopped_attachment_inventory(tmp_path, monkeypatch):
    base = os.environ.get("SERVERFS_LEGACY_INVENTORY_ACCEPTANCE_BASE")
    if not base:
        pytest.skip("explicit isolated native Docker inventory opt-in required")
    assert os.getuid() != 0
    docker = LinuxOperator._docker
    image = json.loads(docker("image", "inspect", base))[0]
    image_id = image["Id"]
    assert image["Config"]["Labels"]["io.modelcontextprotocol.server.name"] == (
        "io.github.NTLx/serverfs-mcp"
    )
    suffix = secrets.token_hex(5)
    bridge, core = f"v28i-owner-{suffix}", f"v28i-core-{suffix}"
    project = f"serverfs-{core}"
    home = tmp_path.resolve()
    root = home / ".config/serverfs-agent-bridge/instances" / bridge
    workdir, empty = home / "workspace", home / "empty"
    for directory in (
        root / "bridge/run",
        root / "bridge/locks",
        root / "core-bindings" / core,
        workdir,
        empty,
    ):
        directory.mkdir(mode=0o700, parents=True)
    (empty / DISABLED_SENTINEL).touch()
    before = set(docker("ps", "-aq", "--no-trunc").splitlines())
    running = set(docker("ps", "-q", "--no-trunc").splitlines())
    assert not docker("ps", "-aq", "--filter", f"label=com.docker.compose.project={project}")
    args = [
        "create",
        "--pull=never",
        "--network=none",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges:true",
        "--tmpfs",
        "/tmp",
        "--name",
        core,
        "--user",
        f"{os.getuid()}:{os.getgid()}",
        "--label",
        "com.docker.compose.service=serverfs-mcp",
        "--label",
        f"com.docker.compose.project={project}",
    ]
    binding_file = "/run/serverfs-core-bridge-binding/core-bridge-binding.json"
    env = {
        "SERVERFS_HTTP_API_KEY": secrets.token_hex(24),
        "SERVERFS_HTTP_ALLOWED_HOSTS": "127.0.0.1:8000",
        "SERVERFS_AGENT_BRIDGE_ENABLED": "true",
        "SERVERFS_AGENT_BRIDGE_SOCKET": "/run/serverfs-agent-bridge/bridge.sock",
        "SERVERFS_AGENT_LOCK_DIR": "/run/serverfs-agent-locks",
        "SERVERFS_LINUX_BRIDGE_ID": bridge,
        "SERVERFS_LINUX_INSTANCE_ID": core,
        "SERVERFS_LINUX_V25_BRIDGE_BINDING_FILE": binding_file,
        "WORKDIR_01_ALIAS": "repo",
        "WORKDIR_01_READ_ONLY": "false",
        "WORKDIR_01_AGENT_MODE": "workspace-write",
        "WORKDIR_01_AGENT_RUNTIMES": "codex",
    }
    for key, value in env.items():
        args.extend(("--env", f"{key}={value}"))
    for i in range(1, 17):
        source = workdir if i == 1 else empty
        access = "" if i == 1 else ",readonly"
        args.extend(("--mount", f"type=bind,src={source},dst=/workdirs/{i:02d}{access}"))
    for source, target in (
        (root / "bridge/run", "/run/serverfs-agent-bridge"),
        (root / "bridge/locks", "/run/serverfs-agent-locks"),
        (root / "core-bindings" / core, "/run/serverfs-core-bridge-binding"),
    ):
        args.extend(("--mount", f"type=bind,src={source},dst={target},readonly"))
    identifier = docker(*args, image_id, "python", "-m", "serverfs_mcp")
    try:
        assert identifier not in before
        record = json.loads(docker("container", "inspect", identifier))[0]
        assert record["Config"]["Labels"]["com.docker.compose.project"] == project
        monkeypatch.setenv("HOME", str(home))
        with pytest.raises(LegacyMigrationError):
            capture_stopped_legacy_docker_attachments(bridge)
        # The fixture has no binding, Bridge, network access or published ports.
        # Native Core can fail closed; in either event stop only this exact ID.
        docker("start", identifier)
        if json.loads(docker("container", "inspect", identifier))[0]["State"]["Running"]:
            docker("stop", "--time", "2", identifier)
        attachments = capture_stopped_legacy_docker_attachments(bridge)
        assert len(attachments) == 1
        entry = attachments[0]
        assert (entry.core_id, entry.container_id, entry.image_id) == (core, identifier, image_id)
        assert entry.mounts == (("repo", workdir, "/workdirs/01"),)
        assert env["SERVERFS_HTTP_API_KEY"] not in repr(attachments)
        print("NATIVE_DOCKER_STOPPED_ATTACHMENT_INVENTORY_PASS", flush=True)
    finally:
        # No broad compose down/prune or production mutation.
        docker("rm", "-f", identifier)
        assert set(docker("ps", "-aq", "--no-trunc").splitlines()) == before
        assert set(docker("ps", "-q", "--no-trunc").splitlines()) == running
        assert json.loads(docker("image", "inspect", base))[0]["Id"] == image_id
        print("NATIVE_DOCKER_INVENTORY_FIXTURE_CLEANUP_PASS", flush=True)
