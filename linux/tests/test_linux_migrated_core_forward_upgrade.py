"""Completed v0.27 -> v0.28 migration followed by same-instance v0.29 upgrade."""

from __future__ import annotations

import asyncio
import json
import os
import secrets

import pytest

from serverfs_mcp.instance_identity import InstanceIdentity
from serverfs_mcp.instance_operator import LinuxOperator
from serverfs_mcp.linux_managed_upgrade import upgrade_core
from serverfs_mcp.managed_activation import read_record
from serverfs_mcp.managed_operator import OperatorRefusal
from test_linux_v0250_http_e2e import _port, _tool


def exercise_migrated_core_upgrade(
    tmp_path,
    legacy_image,
    images,
    baseline_python,
    suffix,
    run,
    *,
    published_source=None,
    providers=None,
):
    published = published_source is not None
    providers = providers or {}
    assert not providers or published
    cf = "cloudflared" in providers
    oa = "openai-tunnel" in providers
    mode = "http" if published else "direct"
    if cf and oa:
        mode = "dual"
    elif cf:
        mode = "cf"
    elif oa:
        mode = "oa"
    root = tmp_path / ("migrated-" + mode)
    root.mkdir(mode=0o700)
    base = root / "instances"
    base.mkdir(mode=0o700)
    workspace = root / "workspace"
    workspace.mkdir(mode=0o700)
    (workspace / "marker.txt").write_text("historical-migrated-content")
    empty = root / "empty"
    empty.mkdir(mode=0o700)
    (empty / ".serverfs-disabled").touch()
    instance = f"v29mig-{mode}-{suffix}"
    project = InstanceIdentity(instance).linux_compose_project()
    label = f"label=com.docker.compose.project={project}"
    docker = LinuxOperator._docker
    assert not docker("ps", "-aq", "--filter", label)
    assert not docker("network", "ls", "-q", "--filter", label)
    port = _port()
    token = secrets.token_urlsafe(32)
    env = {
        "SERVERFS_HTTP_API_KEY": token,
        "SERVERFS_HTTP_HOST": "0.0.0.0",
        "SERVERFS_HTTP_PORT": "8000",
        "SERVERFS_HTTP_ALLOWED_HOSTS": f"127.0.0.1:{port}",
        "WORKDIR_03_ALIAS": "archive",
    }
    mounts = []
    for slot in range(1, 17):
        env[f"WORKDIR_{slot:02d}_READ_ONLY"] = "true"
        mounts.append(
            {
                "type": "bind",
                "source": str(workspace if slot == 3 else empty),
                "target": f"/workdirs/{slot:02d}",
                "read_only": True,
            }
        )
    document = {
        "services": {
            "serverfs-mcp": {
                "image": legacy_image,
                "user": f"{os.getuid()}:{os.getgid()}",
                "command": ["python", "-m", "serverfs_mcp"],
                "environment": env,
                "ports": [f"127.0.0.1:{port}:8000"],
                "volumes": mounts,
            }
        }
    }
    compose_file = root / "legacy.json"
    compose_file.write_text(json.dumps(document))
    compose_file.chmod(0o600)
    compose = ("compose", "-p", project, "-f", str(compose_file))
    credential_dir = root / "legacy-credentials"
    credential_dir.mkdir(mode=0o700)
    # The predecessor refuses credential directories containing a workdir
    # or installation root, even when the credential file itself is separate.
    for protected in (workspace, base):
        assert not protected.is_relative_to(credential_dir)
        assert not credential_dir.is_relative_to(protected)
    if published:
        # Use the actual v0.27 Git archive, not a reconstructed network layout.
        env.update(
            SERVERFS_IMAGE=legacy_image,
            SERVERFS_UID=str(os.getuid()),
            SERVERFS_GID=str(os.getgid()),
            SERVERFS_HTTP_PATH="/mcp",
            SERVERFS_HTTP_PUBLISH_HOST="127.0.0.1",
            SERVERFS_HTTP_PUBLISH_PORT=str(port),
            SERVERFS_HTTP_ALLOWED_HOSTS=f"serverfs-mcp:8000,127.0.0.1:{port}",
            SERVERFS_AGENT_BRIDGE_ENABLED="false",
            SERVERFS_AGENT_MODE="disabled",
            SERVERFS_AGENT_RUNTIMES="",
            SERVERFS_OAUTH_ENABLED="false",
            CONTROL_PLANE_API_KEY="",
            CONTROL_PLANE_TUNNEL_ID="",
        )
        for slot in range(1, 17):
            env[f"WORKDIR_{slot:02d}_PATH"] = mounts[slot - 1]["source"]
        credentials = {}
        overlays = (
            "compose.yml",
            "compose.http.yml",
            "deployment/linux/compose.publish-http.yml",
            "deployment/linux/compose.bridge-disabled.yml",
        )
        if cf:
            credentials["cloudflare.token"] = secrets.token_urlsafe(32)
            env.update(
                CLOUDFLARED_IMAGE=providers["cloudflared"],
                CLOUDFLARED_UID=str(os.getuid()),
                CLOUDFLARED_GID=str(os.getgid()),
                CLOUDFLARE_TUNNEL_TOKEN_FILE=str(credential_dir / "cloudflare.token"),
            )
            env["SERVERFS_HTTP_ALLOWED_HOSTS"] += ",fixture.invalid"
            overlays += (
                "compose.cloudflare.yml",
                "deployment/linux/compose.cloudflare-profile.yml",
            )
        if oa:
            credentials["openai-control-plane.key"] = secrets.token_urlsafe(32)
            credentials["openai-core-bearer.key"] = f"Bearer {token}"
            env.update(
                OPENAI_TUNNEL_IMAGE=providers["openai-tunnel"],
                CONTROL_PLANE_TUNNEL_ID="tunnel_" + secrets.token_hex(16),
                OPENAI_CONTROL_PLANE_KEY_FILE=str(credential_dir / "openai-control-plane.key"),
                SERVERFS_CORE_BEARER_FILE=str(credential_dir / "openai-core-bearer.key"),
            )
            overlays += ("deployment/linux/compose.openai-http.yml",)
        for name, value in credentials.items():
            path = credential_dir / name
            path.write_text(value)
            path.chmod(0o600)
        env_file = root / "legacy.env"
        env_file.write_text("".join(f"{key}={value}\n" for key, value in env.items()))
        env_file.chmod(0o600)
        compose = (
            "compose",
            "-p",
            project,
            "--env-file",
            str(env_file),
            *(item for path in overlays for item in ("-f", str(published_source / path))),
            *(("--profile", "cloudflare") if cf else ()),
            *(("--profile", "openai-http") if oa else ()),
        )
    services = ("serverfs-mcp", *providers)
    try:
        docker(*compose, "up", "-d", "--no-build", "--pull", "never", *services)
        legacy_rows = {}
        for service in services:
            identifier = docker(
                "ps",
                "-aq",
                "--no-trunc",
                "--filter",
                label,
                "--filter",
                f"label=com.docker.compose.service={service}",
            )
            assert len(identifier) == 64
            row = json.loads(docker("inspect", identifier))[0]
            assert row["State"]["Running"] is True, f"legacy {service} failed to start"
            legacy_rows[service] = identifier
        docker(*compose, "stop", *services)
        for service, identifier in legacy_rows.items():
            row = json.loads(docker("inspect", identifier))[0]
            assert row["State"]["Status"] == "exited", f"legacy {service} not stopped"
        old_id = docker(
            "ps",
            "-aq",
            "--no-trunc",
            "--filter",
            label,
            "--filter",
            "label=com.docker.compose.service=serverfs-mcp",
        )
        assert len(old_id) == 64
        run(
            [
                str(baseline_python),
                "-I",
                "-B",
                "-c",
                "import sys; from pathlib import Path; "
                "from serverfs_mcp.linux_legacy_migration import stage_legacy_file_core; "
                "i, image, base = sys.argv[1:]; "
                "stage_legacy_file_core(i, image, base=Path(base))",
                instance,
                images[0],
                str(base),
            ],
            timeout=120,
        )
        installed = base / instance
        receipt = installed / "legacy-v0270.json"
        historical = receipt.read_bytes()
        assert json.loads(historical)["legacy"]["Id"] == old_id
        schema = 4 if oa else 3 if cf else 2 if published else 1
        assert json.loads(historical)["schema"] == schema
        docker(*compose, "down")
        assert not docker("ps", "-aq", "--filter", label)
        assert not docker("network", "ls", "-q", "--filter", label)
        run(
            [
                str(baseline_python),
                "-I",
                "-B",
                "-c",
                "import sys; from pathlib import Path; "
                "from serverfs_mcp.instance_operator import LinuxOperator; "
                "LinuxOperator(sys.argv[1], base=Path(sys.argv[2])).restart()",
                instance,
                str(base),
            ],
            timeout=120,
        )
        before = LinuxOperator(instance, base=base)
        assert before.status()["configuration_state"] == "applied"
        record = before._container()
        assert record["Id"] != old_id and record["Image"] == images[0]
        bindings = before._previous(record)
        assert [(b.slot, b.alias) for b in bindings] == [(3, "archive")]
        assert set(before.connectors) == set(providers)
        for service in providers:
            before._compose("up", "-d", "--no-deps", "--no-build", "--pull", "never", service)
        if cf and oa:
            docker("stop", "-t", "2", before._connector_identity()["openai-tunnel"][0][0])
        connector_receipt = before._connector_identity()
        private_credentials = {
            name: (installed / name).read_bytes()
            for connector in before.connectors.values()
            for name, _ in connector.mounts
        }

        for service, (identity, _) in connector_receipt.items():
            assert identity[1] is (not (cf and oa and service == "openai-tunnel"))
        for name, raw in private_credentials.items():
            assert raw == (credential_dir / name).read_bytes()

        def route():
            for service, (identity, _) in connector_receipt.items():
                if not identity[1]:
                    continue
                host = "fixture.invalid" if service == "cloudflared" else "serverfs-mcp:8000"
                assert (
                    docker(
                        "exec",
                        identity[0],
                        "python",
                        "-c",
                        "import urllib.request, urllib.error, sys; "
                        "r=urllib.request.Request('http://serverfs-mcp:8000/mcp', "
                        "headers={'Host':sys.argv[1]}); "
                        "exec('try:\\n urllib.request.urlopen(r, timeout=3)\\n"
                        "except urllib.error.HTTPError as exc:\\n print(exc.code)')",
                        host,
                    )
                    == "401"
                )

        route()
        gate = read_record(before.derived)
        policy = before.config_path().read_bytes()
        projection = (before.derived / "core.json").read_bytes()
        # A malformed or unsupported historical receipt refuses without fencing.
        invalid = [b"{}", json.dumps({**json.loads(historical), "schema": 99}).encode()]
        if providers:
            mutated = json.loads(historical)
            peers = [mutated["connector"]] if schema == 3 else list(mutated["connectors"].values())
            peers[0]["State"]["Running"] = True
            invalid.append(json.dumps(mutated).encode())
        for raw in invalid:
            receipt.write_bytes(raw)
            try:
                with pytest.raises(OperatorRefusal):
                    upgrade_core(instance, images[1], base=base)
                assert read_record(before.derived) == gate
                assert before._container()["Id"] == record["Id"]
                assert before._connector_identity() == connector_receipt
                assert (installed / ".env").read_bytes() == before.raw
            finally:
                receipt.write_bytes(historical)
        assert upgrade_core(instance, images[1], base=base)["configuration_state"] == "applied"
        after = LinuxOperator(instance, base=base)
        assert after.deployment == {**before.deployment, "SERVERFS_IMAGE_ID": images[1]}
        if published:
            assert after.deployment["SERVERFS_HTTP_INTERNAL_ORIGIN_ENABLED"] == "true"
            assert set(after._allowed_hosts().split(",")) == {
                f"127.0.0.1:{port}",
                "serverfs-mcp:8000",
                *({"fixture.invalid"} if cf else set()),
            }
        assert after._container()["Id"] != record["Id"]
        assert after._previous(after._container()) == bindings
        assert receipt.read_bytes() == historical
        assert after._connector_identity() == connector_receipt
        assert all(
            (installed / name).read_bytes() == raw for name, raw in private_credentials.items()
        )
        route()
        assert after.config_path().read_bytes() == policy
        assert (after.derived / "core.json").read_bytes() == projection
        assert read_record(after.derived).revision == gate.revision
        result = asyncio.run(
            _tool(port, token, "read_text_file", {"workdir": "archive", "path": "marker.txt"})
        )
        assert not result.is_error and "historical-migrated-content" in str(result.content)
        denied = asyncio.run(
            _tool(
                port,
                token,
                "create_text_file",
                {"workdir": "archive", "path": "denied.txt", "content": "denied"},
            )
        )
        assert denied.is_error and not (workspace / "denied.txt").exists()
        after.restart()
        assert after.status()["configuration_state"] == "applied"
        assert receipt.read_bytes() == historical
        assert after._connector_identity() == connector_receipt
        route()
        if providers:
            print(
                f"SAME_INSTANCE_MIGRATED_CONNECTOR_{mode.upper()}_FORWARD_UPGRADE=PASS",
                flush=True,
            )
        else:
            # Simulate loss of the selected container, not its installed
            # declaration or network. The historical image selector must not
            # be rewritten, and an edited policy cannot authorize recovery.
            current = after._container()["Id"]
            docker("stop", "-t", "2", current)
            docker("rm", current)
            retained_gate = read_record(after.derived)
            retained_compose = (installed / "compose.json").read_bytes()
            retained_network = docker("network", "ls", "-q", "--filter", label)
            assert retained_network and after._container() is None
            assert after.status()["configuration_state"] == "pending"
            assert after._container() is None
            from serverfs_mcp.linux_legacy_migration import LegacyMigrationError

            for path, changed in (
                (after.config_path(), policy.replace(b"read_only = true", b"read_only = false")),
                (after.derived / "core.json", projection + b" "),
                (installed / "compose.json", retained_compose + b" "),
            ):
                original = path.read_bytes()
                assert changed != original
                path.write_bytes(changed)
                try:
                    with pytest.raises(LegacyMigrationError):
                        after.restart()
                    assert after._container() is None
                    assert read_record(after.derived) == retained_gate
                    assert (installed / ".env").read_bytes() == after.raw
                finally:
                    path.write_bytes(original)
            after.restart()
            assert after.status()["configuration_state"] == "applied"
            assert after._container()["Id"] != current
            assert after._previous(after._container()) == bindings
            assert docker("network", "ls", "-q", "--filter", label) == retained_network
            assert read_record(after.derived).revision == gate.revision
            assert (after.derived / "core.json").read_bytes() == projection
            assert (installed / "compose.json").read_bytes() == retained_compose
            assert receipt.read_bytes() == historical
            result = asyncio.run(
                _tool(port, token, "read_text_file", {"workdir": "archive", "path": "marker.txt"})
            )
            assert not result.is_error and "historical-migrated-content" in str(result.content)
            denied = asyncio.run(
                _tool(
                    port,
                    token,
                    "create_text_file",
                    {"workdir": "archive", "path": "denied.txt", "content": "denied"},
                )
            )
            assert denied.is_error and not (workspace / "denied.txt").exists()
            print(f"SAME_INSTANCE_MIGRATED_{mode.upper()}_MISSING_CORE_RECOVERY=PASS", flush=True)
            if published:
                print("SAME_INSTANCE_MIGRATED_PUBLISHED_HTTP_FORWARD_UPGRADE=PASS", flush=True)
            else:
                print("SAME_INSTANCE_MIGRATED_FILE_ONLY_FORWARD_UPGRADE=PASS", flush=True)
    finally:
        for cid in docker("ps", "-aq", "--no-trunc", "--filter", label).splitlines():
            row = json.loads(docker("inspect", cid))[0]
            assert row["Config"]["Labels"]["com.docker.compose.project"] == project
            service = row["Config"]["Labels"]["com.docker.compose.service"]
            if service == "serverfs-mcp":
                assert row["Image"] in {legacy_image, *images}
            else:
                assert service in providers
                assert row["Image"] == docker(
                    "image", "inspect", "--format", "{{.Id}}", providers[service]
                )
            docker("rm", "-f", cid)
        for nid in docker("network", "ls", "-q", "--filter", label).splitlines():
            docker("network", "rm", nid)
        assert not docker("ps", "-aq", "--filter", label)
        assert not docker("network", "ls", "-q", "--filter", label)
