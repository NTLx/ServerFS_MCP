"""Isolated native Connector-preservation fixture for the forward upgrade gate."""

from __future__ import annotations

import asyncio
import json
import secrets

from serverfs_mcp.instance_identity import InstanceIdentity
from serverfs_mcp.instance_operator import LinuxOperator
from serverfs_mcp.linux_managed_upgrade import upgrade_file_only
from test_linux_v0250_http_e2e import _port, _tool


def exercise_connector_upgrade(
    tmp_path, images, baseline_python, suffix, run, tags, *, ingress=False
):
    root = tmp_path / ("ingress-upgrade" if ingress else "connector-upgrade")
    root.mkdir(mode=0o700)
    data = root / "data"
    data.mkdir(mode=0o700)
    (data / "marker.txt").write_text("connector-upgrade-marker")
    base = root / "instances"
    base.mkdir(mode=0o700)
    context = root / "dummy-provider"
    context.mkdir()
    # Stand-ins run only locally; no real credentials or provider connections.
    for name in ("cloudflared", "tunnel-client"):
        script = context / name
        script.write_text("#!/app/.venv/bin/python\nimport time\nwhile True: time.sleep(1)\n")
        script.chmod(0o755)
    (context / "Dockerfile").write_text(
        f"FROM {tags[0]}\n"
        "COPY cloudflared /usr/local/bin/cloudflared\n"
        "COPY tunnel-client /usr/bin/tunnel-client\n"
    )
    docker = LinuxOperator._docker
    tag = "serverfs-upgrade-test:" + suffix + ("-ingress" if ingress else "-connector")
    assert not docker("image", "ls", "-q", tag)
    tags.append(tag)
    # The isolated fixture must use the local engine's exact test-owned
    # image, not a registry lookup for a bare sha256 FROM reference.
    assert docker("image", "inspect", "--format", "{{.Id}}", tags[0]) == images[0]
    run(
        [
            "docker",
            "--host",
            "unix:///var/run/docker.sock",
            "build",
            "--pull=false",
            "--network=none",
            "-t",
            tag,
            str(context),
        ],
        extra={"DOCKER_BUILDKIT": "0"},
        timeout=120,
    )
    assert docker("image", "inspect", "--format", "{{.Id}}", tags[0]) == images[0]
    provider = json.loads(docker("image", "inspect", tag))[0]["Id"]
    instance = ("v29ingress-" if ingress else "v29connect-") + suffix
    project = InstanceIdentity(instance).linux_compose_project()
    label = f"label=com.docker.compose.project={project}"
    assert not docker("ps", "-aq", "--filter", label)
    assert not docker("network", "ls", "-q", "--filter", label)
    port = _port()
    token = secrets.token_urlsafe(48)
    installed = base / instance
    installed.mkdir(mode=0o700)
    (installed / "derived").mkdir(mode=0o700)
    inputs = {
        ".env": (
            f"SERVERFS_INSTALLATION_ID={secrets.token_hex(16)}\n"
            f"SERVERFS_IMAGE_ID={images[0]}\nSERVERFS_HTTP_PUBLISH_PORT={port}\n"
            f"SERVERFS_HTTP_API_KEY={token}\n"
            f"SERVERFS_CLOUDFLARE_IMAGE_ID={provider}\n"
            "SERVERFS_CLOUDFLARE_HOSTNAME=fixture.invalid\n"
            f"SERVERFS_OPENAI_IMAGE_ID={provider}\n"
            f"SERVERFS_OPENAI_TUNNEL_ID=tunnel_{suffix}\n"
        ),
        "serverfs.toml": f"[[workdirs]]\nalias='fixture'\npath='{data}'\nread_only=true\n",
        "cloudflare.token": secrets.token_urlsafe(48),
        "openai-control-plane.key": secrets.token_hex(32),
        "openai-core-bearer.key": "Bearer " + token,
    }
    if ingress:
        inputs[".env"] += (
            "SERVERFS_FILE_INGRESS_ENABLED=true\n"
            "SERVERFS_FILE_INGRESS_ALLOWED_HOSTS=files.example.invalid\n"
            "SERVERFS_FILE_INGRESS_MAX_BYTES=1024\n"
        )
    for name, value in inputs.items():
        path = installed / name
        path.write_text(value)
        path.chmod(0o600)

    def baseline():
        run(
            [
                str(baseline_python),
                "-I",
                "-B",
                "-c",
                "import sys; from pathlib import Path; "
                "from serverfs_mcp.instance_operator import LinuxOperator; "
                "op=LinuxOperator(sys.argv[1], base=Path(sys.argv[2])); "
                "op.restart()",
                instance,
                str(base),
            ],
            timeout=120,
        )

    try:
        baseline()
        before = LinuxOperator(instance, base=base)
        assert before.status()["configuration_state"] == "applied"
        # Explicit fixture-only Connector start; Core upgrade must not do this.
        for service in ("cloudflared", "openai-tunnel"):
            before._compose("up", "-d", "--no-deps", "--no-build", "--pull", "never", service)
        receipt = before._connector_identity()
        assert all(value[0][1] is True for value in receipt.values())
        docker("stop", "-t", "2", receipt["openai-tunnel"][0][0])
        receipt = before._connector_identity()
        assert receipt["cloudflared"][0][1] is True
        assert receipt["openai-tunnel"][0][1] is False
        core = before._container()["Id"]
        sidecar = before._ingress_identity() if ingress else None
        projection = (before.derived / "core.json").read_bytes()

        def route():
            result = docker(
                "exec",
                receipt["cloudflared"][0][0],
                "python",
                "-c",
                "import urllib.request, urllib.error; "
                "r=urllib.request.Request('http://serverfs-mcp:8000/mcp', "
                "headers={'Host':'fixture.invalid'}); "
                "exec('try:\\n urllib.request.urlopen(r, timeout=3)\\n"
                "except urllib.error.HTTPError as exc:\\n print(exc.code)')",
            )
            assert result == "401"

        route()
        assert upgrade_file_only(instance, images[1], base=base)["configuration_state"] == "applied"
        after = LinuxOperator(instance, base=base)
        assert after._container()["Id"] != core
        assert after.image == images[1]
        assert after._connector_identity() == receipt
        assert (after.derived / "core.json").read_bytes() == projection
        private_inputs = {name: value for name, value in inputs.items() if name != ".env"}
        for name, value in private_inputs.items():
            assert (installed / name).read_text() == value
        assert after.deployment == {**before.deployment, "SERVERFS_IMAGE_ID": images[1]}
        if ingress:
            current = after._ingress_record()
            assert current["Image"] == images[1] and current["Id"] != sidecar[0]
            new_sidecar = after._ingress_identity()
        route()
        result = asyncio.run(
            _tool(port, token, "read_text_file", {"workdir": "fixture", "path": "marker.txt"})
        )
        assert not result.is_error and "connector-upgrade-marker" in str(result.content)
        denied = asyncio.run(
            _tool(
                port,
                token,
                "create_text_file",
                {"workdir": "fixture", "path": "denied.txt", "content": "denied"},
            )
        )
        assert denied.is_error and not (data / "denied.txt").exists()
        after.restart()
        assert after._connector_identity() == receipt
        route()
        if ingress:
            assert after._ingress_ready(new_sidecar)
            print("SAME_INSTANCE_MANAGED_CORE_INGRESS_PAIR_FORWARD_UPGRADE=PASS", flush=True)
        else:
            print("SAME_INSTANCE_MANAGED_CONNECTORS_UNCHANGED_FORWARD_UPGRADE=PASS", flush=True)
    finally:
        for container in docker("ps", "-aq", "--filter", label).splitlines():
            docker("rm", "-f", container)
        for network in docker("network", "ls", "-q", "--filter", label).splitlines():
            docker("network", "rm", network)
        assert not docker("ps", "-aq", "--filter", label)
        assert not docker("network", "ls", "-q", "--filter", label)
