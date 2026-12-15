"""Historical Docker Core replacement with unchanged Compose project and workspace.

Only a disposable hosted runner may build/use these exact test-owned image tags.
Never pull, retag or stop a production ServerFS image or Compose project.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import tarfile
import time
from pathlib import Path
from uuid import uuid4

import pytest

from test_linux_v0250_http_e2e import _http_status, _port, _tool

ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT.parent
BASELINE = "02009d7e4d3bde2be387c2774d323dee3df1e929:linux"
pytestmark = pytest.mark.skipif(
    sys.platform != "linux" or os.environ.get("SERVERFS_LINUX_DOCKER_ROLLBACK") != "1",
    reason="explicit hosted Linux forward Docker Core upgrade required",
)


async def _measure_discovery(port, token, version):
    """Measure decoded MCP results, not wire bytes or model-token consumption."""
    import httpx2
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client

    def size(result):
        return len(result.model_dump_json().encode("utf-8"))

    async with httpx2.AsyncClient(
        headers={"Authorization": f"Bearer {token}"}, timeout=8, trust_env=False
    ) as http:
        transport = streamable_http_client(
            f"http://127.0.0.1:{port}/mcp", http_client=http, terminate_on_close=False
        )
        async with Client(transport, mode="2026-07-28", raise_exceptions=True) as client:
            started = time.monotonic()
            tools = await client.list_tools()
            workdirs = await client.call_tool("list_workdirs", {})
            assert {"list_workdirs", "read_text_file"} <= {tool.name for tool in tools.tools}
            assert not workdirs.is_error and "fixture" in str(workdirs.content)
            result = {
                "fallback": {
                    "calls": 2,
                    "decoded_result_bytes": size(tools) + size(workdirs),
                    "elapsed_ms": round((time.monotonic() - started) * 1000),
                },
                "resource": None,
            }
            if version == "0.30.0":
                started = time.monotonic()
                resource = await client.read_resource("serverfs://capabilities")
                assert len(resource.contents) == 1
                summary = json.loads(resource.contents[0].text)
                assert summary["server"]["version"] == version
                assert summary["workdirs"][0]["alias"] == "fixture"
                assert summary["workdirs"][0]["access"] == "read-only"
                assert summary["capabilities"]["filesystem"]["write"] is False
                assert summary["components"]["agent_bridge"]["availability"] == "disabled"
                result["resource"] = {
                    "calls": 1,
                    "decoded_result_bytes": size(resource),
                    "elapsed_ms": round((time.monotonic() - started) * 1000),
                }
            started = time.monotonic()
            read = await client.call_tool(
                "read_text_file", {"workdir": "fixture", "path": "marker.txt"}
            )
            denied = await client.call_tool(
                "create_text_file", {"workdir": "fixture", "path": "denied.txt", "content": "deny"}
            )
            assert not read.is_error and "managed-upgrade-marker" in str(read.content)
            assert denied.is_error
            result["read_denied_elapsed_ms"] = round((time.monotonic() - started) * 1000)
            return result


def _stage_and_measure(run, python, instance, policy, image, port, base, version):
    """Identical prebuilt-image onboarding path for both exact controllers."""
    from serverfs_mcp.instance_operator import LinuxOperator

    started = time.monotonic()
    run(
        [
            str(python),
            "-I",
            "-B",
            "-c",
            "import sys; from pathlib import Path; "
            "from serverfs_mcp.linux_managed_install import stage_file_only; "
            "from serverfs_mcp.instance_operator import LinuxOperator; "
            "i, c, image, p, b = sys.argv[1:]; "
            "stage_file_only(i, Path(c), image, int(p), base=Path(b)); "
            "LinuxOperator(i, base=Path(b)).restart()",
            instance,
            str(policy),
            image,
            str(port),
            str(base),
        ],
        timeout=120,
    )
    setup_ms = round((time.monotonic() - started) * 1000)
    op = LinuxOperator(instance, base=base)
    assert op.image == image
    token = op.deployment["SERVERFS_HTTP_API_KEY"]
    measured = asyncio.run(_measure_discovery(port, token, version))
    print(
        "LINUX_FILE_ONLY_ONBOARDING="
        + json.dumps(
            {
                "version": version,
                "stage_restart_calls": 2,
                "stage_restart_ms": setup_ms,
                **measured,
            },
            sort_keys=True,
        ),
        flush=True,
    )
    return op


@pytest.mark.parametrize("scope", ["core", "owned", "shared"])
def test_historical_docker_core_upgrade_and_restart(tmp_path: Path, scope: str) -> None:
    assert os.environ.get("GITHUB_ACTIONS") == "true"
    assert os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
    assert os.getuid() != 0
    assert not tmp_path.resolve().is_relative_to(REPO)
    docker = shutil.which("docker")
    assert docker
    suffix = uuid4().hex[:16]
    project = "sf27upgrade-" + suffix
    daemon = [docker, "--host", "unix:///var/run/docker.sock"]
    env = {"PATH": os.environ["PATH"], "HOME": os.environ["HOME"]}
    candidate = os.environ["GITHUB_SHA"]

    def run(args, *, cwd=REPO, extra=None, timeout=60, check=True):
        result = subprocess.run(
            args,
            cwd=cwd,
            env={**env, **(extra or {})},
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        if check:
            # Do not disclose the synthetic bearer from a Compose diagnostic.
            assert result.returncode == 0, f"{args[0]} operation failed: {result.returncode}"
        return result.stdout.strip()

    assert run(["git", "rev-parse", "HEAD"]) == candidate
    assert not run(
        [*daemon, "ps", "-aq", "--filter", f"label=com.docker.compose.project={project}"]
    )
    assert not run(
        [*daemon, "network", "ls", "-q", "--filter", f"label=com.docker.compose.project={project}"]
    )
    sources = []
    tags = []
    images = []
    port = _port()
    key = "synthetic-" + uuid4().hex
    workdir = tmp_path / "workspace"
    workdir.mkdir(mode=0o700)
    marker = workdir / "fixture.txt"
    marker.write_text("historical-persistent-content", encoding="utf-8")
    original = marker.read_bytes()
    identity = (workdir.stat().st_dev, workdir.stat().st_ino)
    empty_env = tmp_path / "empty.env"
    empty_env.touch(mode=0o600)
    compose_env = {
        "SERVERFS_UID": str(os.getuid()),
        "SERVERFS_GID": str(os.getgid()),
        "SERVERFS_HTTP_HOST": "0.0.0.0",
        "SERVERFS_HTTP_PORT": "8000",
        "SERVERFS_HTTP_PUBLISH_HOST": "127.0.0.1",
        "SERVERFS_HTTP_PUBLISH_PORT": str(port),
        "SERVERFS_HTTP_ALLOWED_HOSTS": f"127.0.0.1:{port},127.0.0.1:8000",
        "SERVERFS_HTTP_API_KEY": key,
        "WORKDIR_01_ALIAS": "fixture",
        "WORKDIR_01_PATH": str(workdir),
        "WORKDIR_01_READ_ONLY": "false",
    }
    for slot in range(2, 17):
        disabled = tmp_path / f"disabled-{slot}"
        disabled.mkdir()
        (disabled / ".serverfs-disabled").touch()
        compose_env[f"WORKDIR_{slot:02d}_PATH"] = str(disabled)
    configs = (
        "compose.yml",
        "compose.http.yml",
        "deployment/linux/compose.publish-http.yml",
        "deployment/linux/compose.bridge-disabled.yml",
    )

    def compose(index, *args, check=True):
        command = [*daemon, "compose", "--env-file", str(empty_env), "-p", project]
        for name in configs:
            command.extend(("-f", str(sources[index] / name)))
        return run(
            command + list(args),
            cwd=sources[index],
            extra={**compose_env, "SERVERFS_IMAGE": tags[index]},
            check=check,
        )

    def call(name, arguments=None):
        return asyncio.run(_tool(port, key, name, arguments))

    def read(name, expected):
        result = call("read_text_file", {"workdir": "fixture", "path": name})
        assert not result.is_error and expected in str(result.content)

    def write(name, content):
        result = call(
            "create_text_file",
            {
                "workdir": "fixture",
                "path": name,
                "content": content,
            },
        )
        assert not result.is_error
        assert (workdir / name).read_text(encoding="utf-8") == content

    generations = []
    last_started = None
    try:
        for label, tree in (("old", BASELINE), ("new", candidate + ":linux")):
            source = tmp_path / label
            source.mkdir()
            archive = tmp_path / (label + ".tar")
            run(["git", "archive", "--output", str(archive), tree])
            with tarfile.open(archive) as bundle:
                assert all(m.isfile() or m.isdir() for m in bundle.getmembers())
                bundle.extractall(source, filter="data")
            sources.append(source)
            tag = f"serverfs-upgrade-test:{suffix}-{label}"
            assert not run([*daemon, "image", "ls", "-q", tag])
            tags.append(tag)
            run([*daemon, "build", "--tag", tag, str(source)], timeout=600)
            image = run([*daemon, "image", "inspect", "--format", "{{.Id}}", tag])
            assert image.startswith("sha256:") and len(image) == 71
            assert (
                run(
                    [
                        *daemon,
                        "image",
                        "inspect",
                        "--format",
                        '{{index .Config.Labels "io.modelcontextprotocol.server.name"}}',
                        image,
                    ]
                )
                == "io.github.NTLx/serverfs-mcp"
            )
            images.append(image)
            print(f"DOCKER_UPGRADE_IMAGE {label} {image}", flush=True)
        uv = shutil.which("uv")
        assert uv
        run([uv, "sync", "--frozen"], cwd=sources[0], timeout=300)
        baseline_python = sources[0] / ".venv/bin/python"
        legacy_source = tmp_path / "legacy-v0270"
        legacy_source.mkdir()
        archive = tmp_path / "legacy-v0270.tar"
        run(
            [
                "git",
                "archive",
                "--output",
                str(archive),
                "666cc04e015ae2cca908cfbf1a6008fbda046d17:linux",
            ]
        )
        with tarfile.open(archive) as bundle:
            assert all(m.isfile() or m.isdir() for m in bundle.getmembers())
            bundle.extractall(legacy_source, filter="data")
        legacy_tag = f"serverfs-upgrade-test:{suffix}-legacy"
        assert not run([*daemon, "image", "ls", "-q", legacy_tag])
        tags.append(legacy_tag)
        run([*daemon, "build", "--tag", legacy_tag, str(legacy_source)], timeout=600)
        legacy_image = run([*daemon, "image", "inspect", "--format", "{{.Id}}", legacy_tag])
        if scope in {"owned", "shared"}:
            from test_linux_shared_owner_forward_upgrade import exercise_shared_owner_upgrade

            exercise_shared_owner_upgrade(
                tmp_path, sources, images, baseline_python, suffix, mode=scope
            )
            exercise_shared_owner_upgrade(
                tmp_path,
                sources,
                images,
                baseline_python,
                suffix,
                mode=scope,
                legacy=(legacy_source, legacy_image),
            )
            return
        assert scope == "core"
        # Upgrade a genuinely staged v0.29.0 managed instance in place, using
        # the released host controller and both independently built images.
        from serverfs_mcp.instance_identity import InstanceIdentity
        from serverfs_mcp.instance_operator import LinuxOperator
        from serverfs_mcp.linux_managed_upgrade import upgrade_core

        upgrade_id = "v29upgrade-" + suffix
        upgrade_project = InstanceIdentity(upgrade_id).linux_compose_project()
        upgrade_label = f"label=com.docker.compose.project={upgrade_project}"
        upgrade_root = tmp_path / "managed-upgrade"
        upgrade_root.mkdir(mode=0o700)
        upgrade_base = upgrade_root / "instances"
        upgrade_base.mkdir(mode=0o700)
        private = upgrade_root / "private"
        private.mkdir(mode=0o700)
        data = upgrade_root / "data"
        data.mkdir(mode=0o700)
        policy = private / "serverfs.toml"
        policy.write_text(f"[[workdirs]]\nalias='fixture'\npath='{data}'\nread_only=true\n")
        policy.chmod(0o600)
        (data / "marker.txt").write_text("managed-upgrade-marker")
        upgrade_port = _port()
        command = LinuxOperator._docker
        assert not command("ps", "-aq", "--filter", upgrade_label)
        assert not command("network", "ls", "-q", "--filter", upgrade_label)
        try:
            before = _stage_and_measure(
                run,
                baseline_python,
                upgrade_id,
                policy,
                images[0],
                upgrade_port,
                upgrade_base,
                "0.29.0",
            )
            assert not (data / "denied.txt").exists()
            before_id = before._container()["Id"]
            before_policy = before.config_path().read_bytes()
            before_projection = (before.derived / "core.json").read_bytes()
            old_key = before.deployment["SERVERFS_HTTP_API_KEY"]
            assert before.image == images[0]
            assert before.status()["configuration_state"] == "applied"
            outcome = upgrade_core(upgrade_id, images[1], base=upgrade_base)
            assert outcome["configuration_state"] == "applied"
            after = LinuxOperator(upgrade_id, base=upgrade_base)
            assert after.deployment == {**before.deployment, "SERVERFS_IMAGE_ID": images[1]}
            assert after._container()["Id"] != before_id
            assert after.config_path().read_bytes() == before_policy
            assert (after.derived / "core.json").read_bytes() == before_projection
            result = asyncio.run(
                _tool(
                    upgrade_port,
                    old_key,
                    "read_text_file",
                    {"workdir": "fixture", "path": "marker.txt"},
                )
            )
            assert not result.is_error and "managed-upgrade-marker" in str(result.content)
            result = asyncio.run(
                _tool(
                    upgrade_port,
                    old_key,
                    "create_text_file",
                    {"workdir": "fixture", "path": "denied.txt", "content": "denied"},
                )
            )
            assert result.is_error and not (data / "denied.txt").exists()
            after.restart()
            assert after.status()["configuration_state"] == "applied"
            assert after.image == images[1]
            print("SAME_INSTANCE_MANAGED_FILE_ONLY_FORWARD_UPGRADE=PASS", flush=True)
        finally:
            for container in command("ps", "-aq", "--filter", upgrade_label).splitlines():
                command("rm", "-f", container)
            for network_id in command(
                "network", "ls", "-q", "--filter", upgrade_label
            ).splitlines():
                command("network", "rm", network_id)
            assert not command("ps", "-aq", "--filter", upgrade_label)
            assert not command("network", "ls", "-q", "--filter", upgrade_label)

        # Same prebuilt-image stage/start and client path, on a fresh v0.29
        # instance. Never mistake upgraded state for fresh onboarding.
        measure_id = "v29onboard-" + suffix
        measure_project = InstanceIdentity(measure_id).linux_compose_project()
        measure_label = f"label=com.docker.compose.project={measure_project}"
        measure_port = _port()
        assert not command("ps", "-aq", "--filter", measure_label)
        assert not command("network", "ls", "-q", "--filter", measure_label)
        try:
            _stage_and_measure(
                run,
                sys.executable,
                measure_id,
                policy,
                images[1],
                measure_port,
                upgrade_base,
                "0.30.0",
            )
            assert not (data / "denied.txt").exists()
        finally:
            for container in command("ps", "-aq", "--filter", measure_label).splitlines():
                command("rm", "-f", container)
            for network_id in command(
                "network", "ls", "-q", "--filter", measure_label
            ).splitlines():
                command("network", "rm", network_id)
            assert not command("ps", "-aq", "--filter", measure_label)
            assert not command("network", "ls", "-q", "--filter", measure_label)
        print("LINUX_EXACT_PREBUILT_ONBOARDING_COMPARISON=PASS", flush=True)

        from test_linux_migrated_core_forward_upgrade import exercise_migrated_core_upgrade

        exercise_migrated_core_upgrade(tmp_path, legacy_image, images, baseline_python, suffix, run)
        exercise_migrated_core_upgrade(
            tmp_path,
            legacy_image,
            images,
            baseline_python,
            suffix,
            run,
            published_source=legacy_source,
        )

        # Local provider stand-ins; the historical Compose declarations are
        # unmodified and no external provider credential or connection is used.
        provider_context = tmp_path / "legacy-provider"
        provider_context.mkdir()
        script = provider_context / "provider"
        script.write_text(
            "#!/app/.venv/bin/python\nimport sys, time\n"
            "if sys.argv[1:2] == ['health']: sys.exit(0)\n"
            "while True: time.sleep(1)\n"
        )
        script.chmod(0o755)
        provider_tags = {}
        for service, entry in (
            ("cloudflared", "/usr/local/bin/cloudflared"),
            ("openai-tunnel", "/usr/bin/tunnel-client"),
        ):
            provider_tag = f"serverfs-upgrade-test:{suffix}-{service}-legacy"
            assert not run([*daemon, "image", "ls", "-q", provider_tag])
            tags.append(provider_tag)
            (provider_context / "Dockerfile").write_text(
                f"FROM {legacy_tag}\nCOPY provider {entry}\n"
                + (
                    'ENTRYPOINT ["cloudflared"]\n'
                    if service == "cloudflared"
                    else f"USER {os.getuid()}:{os.getgid()}\n"
                )
            )
            run(
                [
                    *daemon,
                    "build",
                    "--pull=false",
                    "--network=none",
                    "-t",
                    provider_tag,
                    str(provider_context),
                ],
                extra={"DOCKER_BUILDKIT": "0"},
                timeout=120,
            )
            provider_tags[service] = provider_tag
        for services in (("cloudflared",), ("openai-tunnel",), tuple(provider_tags)):
            exercise_migrated_core_upgrade(
                tmp_path,
                legacy_image,
                images,
                baseline_python,
                suffix,
                run,
                published_source=legacy_source,
                providers={service: provider_tags[service] for service in services},
            )

        from test_linux_connector_forward_upgrade import exercise_connector_upgrade

        exercise_connector_upgrade(tmp_path, images, baseline_python, suffix, run, tags)
        exercise_connector_upgrade(
            tmp_path, images, baseline_python, suffix, run, tags, ingress=True
        )
        exercise_connector_upgrade(
            tmp_path, images, baseline_python, suffix, run, tags, interrupted=True
        )

        # Exercise the actual candidate image, not a source overlay or old
        # published image. Keep this managed project independent of the historical image build.
        from test_linux_legacy_migration import exercise_fresh_managed_file_only

        managed_id = "v28fresh-" + suffix
        managed_project = InstanceIdentity(managed_id).linux_compose_project()
        managed_label = f"label=com.docker.compose.project={managed_project}"
        managed_root = tmp_path / "fresh"
        managed_root.mkdir(mode=0o700)
        managed_base = managed_root / "instances"
        managed_base.mkdir(mode=0o700)
        (managed_root / "alpha").mkdir(mode=0o700)
        managed_port = _port()
        docker_command = LinuxOperator._docker
        assert not docker_command("ps", "-aq", "--filter", managed_label)
        assert not docker_command("network", "ls", "-q", "--filter", managed_label)
        assert (
            f"{managed_project}_default"
            not in docker_command("network", "ls", "--format", "{{.Name}}").splitlines()
        )
        try:
            exercise_fresh_managed_file_only(
                managed_root, managed_id, images[1], managed_port, managed_base, managed_label
            )
        finally:
            # This random project was absent before the test; never operate
            # on the historical source project or remove the candidate image.
            for container in docker_command("ps", "-aq", "--filter", managed_label).splitlines():
                docker_command("rm", "-f", container)
            for network in docker_command(
                "network", "ls", "-q", "--filter", managed_label
            ).splitlines():
                docker_command("network", "rm", network)
            assert not docker_command("ps", "-aq", "--filter", managed_label)
            assert not docker_command("network", "ls", "-q", "--filter", managed_label)
        assert run([*daemon, "image", "inspect", "--format", "{{.Id}}", tags[1]]) == images[1]
        print("SAME_SHA_FRESH_MANAGED_DOCKER_ACCEPTANCE=PASS", flush=True)
        from test_linux_fresh_owned_native import exercise_fresh_bridge_topology

        for mode in ("owned", "shared"):
            fixture_root = tmp_path / ("fresh-" + mode)
            fixture_root.mkdir(mode=0o700)
            with pytest.MonkeyPatch.context() as patch:
                exercise_fresh_bridge_topology(
                    fixture_root,
                    patch,
                    mode,
                    images[1],
                    overlay=False,
                )
            assert run([*daemon, "image", "inspect", "--format", "{{.Id}}", tags[1]]) == images[1]
            print(f"SAME_SHA_FRESH_MANAGED_{mode.upper()}_ACCEPTANCE=PASS", flush=True)
            # Baseline Core image against the already candidate Bridge;
            # the worker fixture selects a real transient systemd invocation.
            # No second Owner upgrade or policy mutation is permitted.
            cross_version = tmp_path / ("forward-" + mode)
            cross_version.mkdir(mode=0o700)
            with pytest.MonkeyPatch.context() as monkeypatch:
                exercise_fresh_bridge_topology(
                    cross_version,
                    monkeypatch,
                    mode,
                    images[0],
                    overlay=False,
                    upgrade_to=images[1],
                )

        # Reuse the same-SHA candidate image as the base for the existing
        # disposable two-Core/systemd stop-proof fixture. The fixture overlays
        # only the candidate source; this complements, not replaces, the
        # exact-image gates above. An opt-in skip must never count as a pass.
        import xml.etree.ElementTree as ET

        shared_report = tmp_path / "shared-stop-proof.xml"
        shared_test = (
            "agent_bridge/tests/test_linux_managed_joint_acceptance.py"
            "::test_real_joint_managed_restart[shared-update]"
        )
        shared = subprocess.run(
            [
                sys.executable,
                "-B",
                "-m",
                "pytest",
                "-o",
                "addopts=",
                "-p",
                "no:cacheprovider",
                "-q",
                "-s",
                "-rs",
                "--tb=short",
                f"--basetemp={tmp_path / 'shared-stop-proof'}",
                f"--junitxml={shared_report}",
                shared_test,
            ],
            cwd=ROOT,
            env={
                **env,
                "XDG_RUNTIME_DIR": f"/run/user/{os.getuid()}",
                "SERVERFS_MANAGED_ACCEPTANCE_BASE": tags[1],
                "PYTHONPATH": os.pathsep.join((str(ROOT / "src"), str(ROOT / "agent_bridge/src"))),
            },
            timeout=480,
            check=False,
        )
        assert shared.returncode == 0, "candidate Shared Owner stop-proof acceptance failed"
        cases = list(ET.parse(shared_report).iter("testcase"))
        assert len(cases) == 1
        assert cases[0].get("name") == "test_real_joint_managed_restart[shared-update]"
        assert all(cases[0].find(kind) is None for kind in ("failure", "error", "skipped"))
        assert run([*daemon, "image", "inspect", "--format", "{{.Id}}", tags[1]]) == images[1]
        print("SAME_SHA_SHARED_OWNER_STOP_PROOF_ACCEPTANCE=PASS", flush=True)

        for step, index in enumerate((0, 1, 1)):
            config = json.loads(compose(index, "config", "--format", "json"))
            core = config["services"]["serverfs-mcp"]
            assert core["environment"]["SERVERFS_AGENT_BRIDGE_ENABLED"] == "false"
            assert core["environment"]["SERVERFS_HTTP_API_KEY"] == key
            assert "PYTHONPATH" not in core["environment"]
            assert not any("/run/serverfs-agent" in v["target"] for v in core["volumes"])
            assert core["ports"][0]["host_ip"] == "127.0.0.1"
            last_started = index
            compose(
                index,
                "up",
                "-d",
                "--no-deps",
                "--no-build",
                "--pull",
                "never",
                "--force-recreate",
                "serverfs-mcp",
            )
            container = compose(index, "ps", "-q", "serverfs-mcp")
            assert container and container not in generations
            generations.append(container)
            inspect = json.loads(run([*daemon, "inspect", container]))[0]
            assert inspect["Image"] == images[index]
            assert inspect["Config"]["Labels"]["com.docker.compose.project"] == project
            mounts = inspect["Mounts"]
            assert any(
                m["Destination"] == "/workdirs/01" and Path(m["Source"]) == workdir and m["RW"]
                for m in mounts
            )
            assert all(m["Destination"].startswith("/workdirs/") for m in mounts)
            assert not any(e.startswith("PYTHONPATH=") for e in inspect["Config"]["Env"])
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                if _http_status(port) == 401:
                    break
                time.sleep(0.2)
            else:
                pytest.fail("installed historical/candidate Core did not reach authenticated HTTP")
            assert _http_status(port, "wrong-synthetic-key") == 401
            assert {"read_text_file", "create_text_file"} <= call("tools/list")
            read("fixture.txt", "historical-persistent-content")
            if step == 0:
                write("created-old.txt", "written-by-baseline")
            else:
                read("created-old.txt", "written-by-baseline")
                if step == 1:
                    write("created-new.txt", "written-by-candidate")
                else:
                    read("created-new.txt", "written-by-candidate")
            assert marker.read_bytes() == original
            assert (workdir.stat().st_dev, workdir.stat().st_ino) == identity
            compose(index, "stop", "serverfs-mcp")
            assert run([*daemon, "inspect", "--format", "{{.State.Running}}", container]) == "false"
        assert len(set(generations)) == 3
    finally:
        if last_started is not None:
            compose(last_started, "down", "--timeout", "5", "--remove-orphans")
        assert not run(
            [*daemon, "ps", "-aq", "--filter", f"label=com.docker.compose.project={project}"]
        )
        assert not run(
            [
                *daemon,
                "network",
                "ls",
                "-q",
                "--filter",
                f"label=com.docker.compose.project={project}",
            ]
        )
        for tag in reversed(tags):
            if run([*daemon, "image", "ls", "-q", tag]):
                run([*daemon, "image", "rm", tag])
            assert not run([*daemon, "image", "ls", "-q", tag])
    print("LINUX_HISTORICAL_DOCKER_CORE_UPGRADE_RESTART_PASS", flush=True)
