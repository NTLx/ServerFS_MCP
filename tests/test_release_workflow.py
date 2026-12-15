"""Regression tests for the v0.23.3 stable-release orchestration contract."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"


def text(name: str) -> str:
    return (WORKFLOWS / name).read_text(encoding="utf-8")


def on_block(name: str) -> str:
    return text(name).split("permissions:", 1)[0]


def test_stable_site_does_not_link_to_retired_root_paths_on_main() -> None:
    prefix = "https://github.com/NTLx/ServerFS_MCP/blob/main/"
    retired_paths = (
        "deployment/linux/README.md",
        "deployment/macos/README.md",
        ".env.example",
        "serverfs.toml.example",
    )
    documents = sorted((ROOT / "site/src/content/docs").rglob("*.md"))
    assert documents
    for document in documents:
        content = document.read_text(encoding="utf-8")
        for path in retired_paths:
            assert prefix + path not in content, (document, path)


def test_platform_specific_acceptance_drivers_have_one_owner() -> None:
    owners = {
        "macos_shared_claude_owner.py": "macos",
        "macos_shared_qoder_diagnostics.py": "macos",
        "macos_shared_qoder_owner.py": "macos",
        "run_v012_linux_provider_acceptance.py": "linux",
        "v026_windows_candidate_batch.py": "windows",
    }
    for filename, owner in owners.items():
        for platform in ("linux", "macos", "windows"):
            path = ROOT / platform / "tests" / "e2e" / filename
            assert path.is_file() == (platform == owner), (platform, filename, owner)


def test_common_distribution_gate_is_independent_of_product_runtime() -> None:
    workflow = text("container.yml")
    assert (
        on_block("container.yml").count(
            '      - "deployment/native/check_distribution.py"'
        )
        == 2
    )
    assert "python -I -B ../deployment/native/check_distribution.py" in workflow
    gate = (ROOT / "deployment/native/check_distribution.py").read_text(
        encoding="utf-8"
    )
    assert '"--noconftest"' in gate
    assert "sys.modules[package] = None" in gate


def test_windows_doctor_fixtures_stay_outside_platform_source() -> None:
    workflow = text("windows-agent.yml")
    for variable, name in (
        ("disabledConfig", "doctor-smoke.toml"),
        ("enabledConfig", "doctor-enabled.toml"),
    ):
        assert f'${variable} = Join-Path $env:RUNNER_TEMP "{name}"' in workflow
        assert f"-LiteralPath ${variable}" in workflow
        assert f"doctor --config ${variable}" in workflow
        assert f"utf8NoBOM {name}" not in workflow
        assert f"doctor --config {name}" not in workflow


def test_stable_release_is_dispatch_first_not_tag_first() -> None:
    release = on_block("wheel-release.yml")
    assert "workflow_dispatch:" in release
    assert "release_tag:" in release
    assert "  push:" not in release


def test_release_calls_every_exact_sha_gate_before_tag_creation() -> None:
    release = text("wheel-release.yml")
    metadata_check = (
        'deployment/native/release_metadata.py --root . --tag "$RELEASE_TAG"'
    )
    assert metadata_check in release
    prepare = release.split("  linux-gate:", 1)[0]
    assert prepare.index(metadata_check) < prepare.index(
        "git fetch --prune origin main --tags"
    )
    for workflow in (
        "container.yml",
        "windows-native.yml",
        "windows-agent.yml",
        "macos-native.yml",
        "pages.yml",
    ):
        assert f"uses: ./.github/workflows/{workflow}" in release

    create_tag = release.split("  create-tag:", 1)[1].split("  wheel:", 1)[0]
    for gate in (
        "prepare",
        "linux-gate",
        "windows-native-gate",
        "windows-agent-gate",
        "macos-gate",
        "pages-gate",
        "release-assets",
    ):
        assert f"- {gate}" in create_tag
    assert "origin/main" in create_tag
    assert "git push --porcelain --no-verify origin" in create_tag
    assert "--force" not in create_tag


def test_release_artifacts_are_downstream_of_validated_tag() -> None:
    release = text("wheel-release.yml")
    wheel = release.split("  wheel:", 1)[1].split("  container-release:", 1)[0]
    container = release.split("  container-release:", 1)[1].split(
        "  verify-publication:", 1
    )[0]
    verify = release.split("  verify-publication:", 1)[1]
    assert "needs: create-tag" in wheel
    assert "release-bundle-$GITHUB_SHA" in wheel
    assert 'gh run download "$GITHUB_RUN_ID"' in wheel
    assert "bundle-gate" in wheel and "sha256sum --strict -c" in wheel
    assert "uv build" not in wheel and "maturin build" not in wheel
    assert "--clobber" not in wheel
    assert '--verify-tag --target "$GITHUB_SHA"' in wheel
    assert ".assets | any(.name == $name and .digest == $digest" in wheel
    assert "needs: wheel" in container
    assert "release_tag: ${{ inputs.release_tag }}" in container
    assert "- wheel" in verify
    assert "- container-release" in verify
    assert "Unexpected GitHub Release asset set" in verify
    for suffix in ("linux_x86_64", "macosx_27_0_arm64", "win_amd64"):
        for dist in ("serverfs_mcp", "serverfs_agent_bridge"):
            assert f"{dist}-$version-py3-none-{suffix}.whl" in verify
    assert "serverfs_agent_bridge-$version-py3-none-win_amd64.whl" in verify
    assert "serverfs_windows_native-$version-cp312-abi3-win_amd64.whl" in verify
    assert "serverfs-plugin-v$version.zip" in verify
    assert "Stable GHCR tags do not resolve to the same OCI index" in verify


def test_release_bundle_gate_is_shared_by_integration_and_stable() -> None:
    bundle = text("release-assets.yml")
    assert "workflow_call:" in bundle
    assert "actions: read" in bundle and "contents: read" in bundle
    assert 'gh run download "$GITHUB_RUN_ID"' in bundle
    assert '--name "$artifact-$GITHUB_SHA"' in bundle
    for prefix in (
        "linux-core-wheel",
        "linux-bridge-wheel",
        "macos-core-wheel",
        "macos-bridge-wheel",
        "windows-agent-wheels",
    ):
        assert prefix in bundle
    assert 'test "${#wheels[@]}" -eq 7' in bundle
    assert "package_plugin.py build" in bundle and "bundle-gate" in bundle
    assert "release-bundle-${{ github.sha }}" in bundle
    assert "sha256sum --strict -c" in bundle
    assert "gh release " not in bundle and "git push" not in bundle
    stable = text("wheel-release.yml")
    assert "uses: ./.github/workflows/release-assets.yml" in stable
    assert (
        "needs: [linux-gate, windows-native-gate, windows-agent-gate, macos-gate]"
        in stable
    )

    candidate = text("integration-candidate.yml")
    assert "uses: ./.github/workflows/release-assets.yml" in candidate
    release_assets = candidate.split("  release-assets:", 1)[1]
    assert (
        "if: github.ref_name == 'integration/v0.27.0' || "
        "github.ref_name == 'integration/v0.28.0' || "
        "github.ref_name == 'integration/v0.29.0' || "
        "github.ref_name == 'integration/v0.30.0'"
    ) in release_assets
    for gate in (
        "linux-gate",
        "linux-systemd-rollback",
        "linux-docker-rollback",
        "windows-native-gate",
        "windows-agent-gate",
        "windows-scheduler-rollback",
        "macos-gate",
        "pages-gate",
    ):
        assert f"      - {gate}" in release_assets
    assert (
        "release_tag: ${{ github.ref_name == 'integration/v0.30.0' && 'v0.30.0' || "
        "github.ref_name == 'integration/v0.29.0' && 'v0.29.0' || "
        "github.ref_name == 'integration/v0.28.0' && 'v0.28.0' || '' }}"
        in release_assets
    )


def test_release_gates_are_reusable_without_tag_push_side_effects() -> None:
    for workflow in (
        "container.yml",
        "windows-native.yml",
        "windows-agent.yml",
        "macos-native.yml",
        "pages.yml",
    ):
        assert "workflow_call:" in on_block(workflow)

    assert '- "v*.*.*"' not in on_block("container.yml")
    assert '- "v*.*.*"' not in on_block("macos-native.yml")

    pages = text("pages.yml")
    assert "deploy_pages:" in on_block("pages.yml")
    side_effect_condition = (
        "github.workflow == 'Pages' && github.event_name == 'workflow_dispatch' && "
        "github.ref == 'refs/heads/main' && inputs.deploy_pages"
    )
    assert pages.count(side_effect_condition) == 4
    assert "(github.event_name == 'push' && github.ref == 'refs/heads/main')" not in pages
    dispatch = on_block("pages.yml").split("  workflow_dispatch:", 1)[1]
    assert "default: false" in dispatch
    assert "default: true" not in dispatch

    release = text("wheel-release.yml")
    linux_gate = release.split("  linux-gate:", 1)[1].split(
        "  windows-native-gate:", 1
    )[0]
    assert "packages: write" in linux_gate

    pages_gate = release.split("  pages-gate:", 1)[1].split("  create-tag:", 1)[0]
    assert "pages: write" in pages_gate
    assert "id-token: write" in pages_gate
    assert "deploy_pages: false" in pages_gate


def test_pages_publication_requires_verified_stable_release() -> None:
    pages = text("pages.yml")
    guard = pages.split("      - name: Verify stable publication before Pages deployment", 1)[
        1
    ].split("      - name: Configure GitHub Pages", 1)[0]
    assert 'test "$(git rev-parse HEAD)" = "$GITHUB_SHA"' in guard
    assert 'git ls-remote origin refs/heads/main' in guard
    assert 'linux/pyproject.toml' in guard
    assert 'git/ref/tags/$tag' in guard
    assert 'select(.object.type == "commit")' in guard
    assert 'git merge-base --is-ancestor "$release_sha" "$GITHUB_SHA"' in guard
    assert 'releases/tags/$tag' in guard
    assert '.target_commitish == $sha' in guard
    assert '.draft == false and .prerelease == false' in guard
    assert '(.assets | length == 8)' in guard
    assert '.state == "uploaded"' in guard
    assert 'actions/workflows/wheel-release.yml/runs?head_sha=$release_sha' in guard
    assert '.head_sha == $sha and .head_branch == "main"' in guard
    assert '.event == "workflow_dispatch" and .conclusion == "success"' in guard
    assert "continue-on-error:" not in guard
    assert "  actions: read" in pages
    for name in ("integration-candidate.yml", "wheel-release.yml"):
        gate = text(name).split("  pages-gate:", 1)[1].split("  release-assets:", 1)[0]
        assert "actions: read" in gate
        assert "deploy_pages: false" in gate


def test_pages_pr_preview_is_not_a_publication_step() -> None:
    pages = text("pages.yml")
    preview = pages.split("      - name: Retain PR preview", 1)[1].split(
        "      - name: Configure GitHub Pages", 1
    )[0]
    assert "if: github.event_name == 'pull_request'" in preview
    assert "actions/upload-artifact@" in preview
    assert "name: site-preview-${{ github.sha }}" in preview
    assert "path: site/dist" in preview
    assert "if-no-files-found: error" in preview
    assert "deploy-pages" not in preview


def test_pages_preview_manifest_is_machine_readable_and_validation_only() -> None:
    pages = text("pages.yml")
    manifest = pages.split("      - name: Write PR preview provenance", 1)[1].split(
        "      - name: Retain PR preview", 1
    )[0]
    assert "if: github.event_name == 'pull_request'" in manifest
    for value in (
        "PR_HEAD_SHA: ${{ github.event.pull_request.head.sha }}",
        "PR_BASE_SHA: ${{ github.event.pull_request.base.sha }}",
        "GITHUB_RUN_ID: ${{ github.run_id }}",
        "GITHUB_RUN_ATTEMPT: ${{ github.run_attempt }}",
    ):
        assert value in manifest
    assert '["git", "rev-parse", "HEAD"]' in manifest
    assert "json.dump(manifest" in manifest and "dist/provenance.json" in manifest
    assert "${{" not in manifest.split("run: |", 1)[1]


def test_linux_ci_and_publication_use_the_same_platform_local_context() -> None:
    container = text("container.yml")
    assert container.count("working-directory: linux\n") == 3
    assert "working-directory: linux/agent_bridge\n" in container
    for workflow in ("container.yml", "container-publish.yml"):
        source = text(workflow)
        assert "context: ./linux\n" in source
        assert "file: ./linux/Dockerfile\n" in source
        assert "context: .\n" not in source
    assert "../deployment/registry/validate.py" in container
    assert "../deployment/native/check_distribution.py" in container
    gate = (ROOT / "deployment/native/check_distribution.py").read_text(
        encoding="utf-8"
    )
    assert '"tests/test_release_workflow.py"' in gate


def test_stable_container_publish_verifies_tag_points_to_candidate_sha() -> None:
    publish = text("container-publish.yml")
    assert "workflow_call:" in on_block("container-publish.yml")
    assert "git ls-remote origin" in publish
    assert 'if [ "$remote_tag" != "$GITHUB_SHA" ]' in publish
    assert "$IMAGE_NAME:$version" in publish
    assert "$IMAGE_NAME:$minor" in publish
    assert "$IMAGE_NAME:latest" in publish


def test_integration_pr_triggers_validation_without_expanding_push_publication() -> (
    None
):
    for workflow, platform in (
        ("container.yml", "linux"),
        ("macos-native.yml", "macos"),
        ("windows-native.yml", "windows"),
        ("windows-agent.yml", "windows"),
    ):
        triggers = on_block(workflow)
        pr = triggers.split("  pull_request:", 1)[1]
        push = triggers.split("  push:", 1)[1].split("  pull_request:", 1)[0]
        for block in (pr, push):
            assert "      - main\n" in block
            assert "      - feat/v0.27.0-platform-split\n" in block
            assert f'      - "{platform}/**"\n' in block
            assert '      - "contracts/**"\n' in block
        assert "      - integration/v0.27.0\n" in pr
        assert "      - integration/v0.28.0\n" in pr
        assert "integration/v0.27.0" not in push
        assert "integration/v0.28.0" not in push
        assert f"      - feat/v0.27.0-{platform}\n" in push
        assert "      - feat/v0.28.0-contract\n" in push
        assert f"      - feat/v0.28.0-{platform}\n" in push
        for other in {"linux", "macos", "windows"} - {platform}:
            assert f'      - "{other}/**"\n' not in triggers
    assert "integration/v0.27.0" not in on_block("wheel-release.yml")
    assert "integration/v0.27.0" not in on_block("container-publish.yml")


def test_windows_agent_ci_triggers_and_runs_named_proxy_traffic_regression() -> None:
    workflow = text("windows-agent.yml")
    triggers = on_block("windows-agent.yml")
    assert triggers.count('      - "windows/**"') == 2
    assert "working-directory: windows\n" in workflow
    assert "working-directory: windows/agent_bridge\n" in workflow
    assert "            tests/test_windows_v026_named_proxy_live.py `" in workflow


def test_native_ci_uses_platform_local_paths() -> None:
    macos = text("macos-native.yml")
    assert "working-directory: macos\n" in macos
    assert "working-directory: macos/agent_bridge\n" in macos
    assert macos.count("--platform macos --wheel") == 2
    native = text("windows-native.yml")
    assert "working-directory: windows\n" in native
    assert "working-directory: native/windows\n" not in native
    assert "working-directory: windows/native/windows\n" in native
    assert "path: windows/native/windows/target/wheels/*.whl" in native
    agent = text("windows-agent.yml")
    assert "python ../deployment/native/wheel_release.py version-gate" in agent
    assert (
        "--platform windows --wheel $native --wheel $product --wheel $bridge" in agent
    )
    assert "windows/dist/serverfs_mcp-*.whl" in agent
    assert "windows/dist/serverfs_agent_bridge-*.whl" in agent
    assert "tests/test_agent_deployment.py" not in agent


def test_platform_wheels_are_retained_with_candidate_sha() -> None:
    for workflow, platform in (
        ("container.yml", "linux"),
        ("macos-native.yml", "macos"),
    ):
        source = text(workflow)
        for component in ("core", "bridge"):
            assert (
                f"name: {platform}-{component}-wheel-" + "${{ github.sha }}" in source
            )
            assert (
                "path: ${{ runner.temp }}/"
                + f"serverfs-{platform}-{component}-wheels/*.whl"
            ) in source
        assert source.count("if-no-files-found: error") >= 2
    assert "name: windows-agent-wheels-${{ github.sha }}" in text("windows-agent.yml")


def test_platform_ci_runs_frozen_contract_comparison() -> None:
    for workflow in ("container.yml", "macos-native.yml", "windows-agent.yml"):
        source = text(workflow)
        triggers = on_block(workflow)
        assert triggers.count('      - "deployment/native/check_mcp_contract.py"') == 2
        assert (
            triggers.count('      - "deployment/native/capture_v026_contract.py"')
            == 2
        )
        assert "-I -B ../deployment/native/check_mcp_contract.py .." in source


def test_platform_ci_builds_outside_the_repository() -> None:
    for workflow in ("container.yml", "macos-native.yml", "windows-agent.yml"):
        source = text(workflow)
        assert (
            on_block(workflow).count(
                '      - "deployment/native/platform_isolation.py"'
            )
            == 2
        )
        assert (
            source.count("../deployment/native/platform_isolation.py . --online") == 1
        )
        assert (
            source.count("Verify standalone platform source and installed wheels") == 1
        )


def test_macos_platform_assertions_do_not_depend_on_unchecked_out_subtree() -> None:
    workflow = text("macos-native.yml")
    assert "  platform-assert:" not in workflow
    assert "needs: platform-assert" not in workflow
    assert workflow.count("runs-on: ${{ vars.MACOS_RUNNER || 'xcode-27' }}") == 2
    jobs = workflow.split("      - name: Assert the native platform inside the job")[1:]
    assert len(jobs) == 2
    for job in jobs:
        before_checkout = job.split("      - name: Checkout", 1)[0]
        assert "working-directory: ${{ github.workspace }}" in before_checkout
        assert 'test "$(uname -m)" = "arm64"' in before_checkout
        assert 'MAJOR="$(sw_vers -productVersion | cut -d. -f1)"' in before_checkout
        assert 'test "$MAJOR" = "27"' in before_checkout
        assert 'TRANSLATED="$(sysctl -n sysctl.proc_translated)"' in before_checkout
        assert 'test "$TRANSLATED" = "0"' in before_checkout
        assert "continue-on-error:" not in before_checkout


def test_macos_hosted_launchd_acceptance_cannot_pass_by_skipping() -> None:
    workflow = text("macos-native.yml")
    ordinary = workflow.split("      - name: Test\n", 1)[1].split(
        "      - name: Verify disposable launchd process-group", 1
    )[0]
    assert 'SERVERFS_LAUNCHD_PROCESS_GROUP_ACCEPTANCE: "0"' in ordinary
    gate = workflow.split(
        "      - name: Verify disposable launchd process-group cleanup and restart ordering", 1
    )[1].split("      - name: Compare frozen", 1)[0]
    assert "if: runner.environment == 'github-hosted'" in gate
    assert 'SERVERFS_LAUNCHD_PROCESS_GROUP_ACCEPTANCE: "1"' in gate
    assert "tests/test_darwin_launchd_process_group_acceptance_macos.py" in gate
    assert 'report="$RUNNER_TEMP/macos-launchd-process-group.xml"' in gate
    assert '--junitxml="$report"' in gate
    assert "assert len(cases) == 1" in gate
    assert '"test_launchd_cleans_old_group_before_keepalive_restart"' in gate
    assert '"failure", "error", "skipped"' in gate
    assert "continue-on-error:" not in gate


def test_v030_forward_upgrade_uses_released_v029_baseline() -> None:
    # Pin the immediately preceding published release, not the v0.27.0
    # migration source inherited from the previous development cycle.
    baseline = "02009d7e4d3bde2be387c2774d323dee3df1e929"
    for relative, subtree in (
        ("deployment/native/check_linux_upgrade.py", "linux/agent_bridge"),
        ("linux/tests/test_linux_v27_docker_core_rollback.py", "linux"),
        ("windows/tests/test_windows_v27_scheduler_core_rollback.py", "windows"),
    ):
        source = (ROOT / relative).read_text(encoding="utf-8")
        assert f'BASELINE = "{baseline}:{subtree}"' in source


def test_container_gate_requires_live_managed_operability() -> None:
    gate = text("container.yml").split("  container-check:", 1)[1].split("  publish:", 1)[0]
    assert (
        "tests/test_linux_legacy_migration.py::"
        "test_managed_file_only_operability_on_installed_image" in gate
    )
    assert '"test_managed_file_only_operability_on_installed_image"' in gate
    assert 'case.find(outcome) is None' in gate
    assert '("failure", "error", "skipped")' in gate


def test_integration_requires_forward_linux_systemd_upgrade() -> None:
    gate = text("integration-candidate.yml")
    assert "uses: ./.github/workflows/linux-bridge-forward-upgrade.yml" in gate
    workflow = text("linux-bridge-forward-upgrade.yml")
    assert "workflow_call:" in workflow and "workflow_dispatch:" in workflow
    assert "contents: read" in workflow and "packages: write" not in workflow
    job = workflow.split("jobs:", 1)[1]
    assert "runs-on: ubuntu-latest" in job
    assert "fetch-depth: 0" in job and "persist-credentials: false" in job
    assert "systemctl --user list-unit-files --no-legend --no-pager" in job
    assert "systemctl --user list-units --all --plain --no-legend --no-pager" in job
    assert "awk '$1 ~ /^serverfs-agent-bridge/ {print $1}'" in job
    assert "systemctl --user list-unit-files 'serverfs-agent-bridge*'" not in job
    assert 'if [ -n "$conflicts" ]; then' in job
    assert "check_linux_upgrade.py --online" in job
    assert "check_linux_upgrade.py --systemd --online" in job
    assert "check_linux_upgrade.py --persistent-systemd --online" in job
    assert "Canonical installed Bridge unit lifecycle and stop proof" in job
    assert 'SERVERFS_MANAGED_CANONICAL_UNIT_ACCEPTANCE: "1"' in job
    assert "tests/test_linux_managed_canonical_unit_acceptance.py" in job
    assert 'report="$RUNNER_TEMP/linux-canonical-unit.xml"' in job
    assert '--junitxml="$report"' in job
    assert "assert len(cases) == 1" in job
    assert (
        'cases[0].get("name") == "test_installed_canonical_template_starts_and_stops_exact_owner"'
        in job
    )
    assert '"failure", "error", "skipped"' in job
    assert "continue-on-error:" not in job
    driver = (ROOT / "deployment/native/check_linux_upgrade.py").read_text(
        encoding="utf-8"
    )
    assert "test_actual_release_systemd_upgrade_restart" in driver
    assert "test_actual_release_persistent_systemd_upgrade_restart" in driver
    assert '"failure", "error", "skipped"' in driver
    assert "SERVERFS_LINUX_BASELINE_BRIDGE_SOURCE" in driver
    canonical = (
        ROOT
        / "linux/agent_bridge/tests/test_linux_managed_canonical_unit_acceptance.py"
    ).read_text(encoding="utf-8")
    assert 'os.environ.get("GITHUB_ACTIONS") != "true"' in canonical
    assert 'os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted"' in canonical
    assert "install_template(source_template)" in canonical
    assert "require_inactive_owner(bridge_id)" in canonical


def test_linux_forward_upgrade_workflow_is_validation_only() -> None:
    workflow = text("linux-forward-upgrade.yml")
    assert "workflow_call:" in workflow and "workflow_dispatch:" in workflow
    assert "integration/v0.29.0" in workflow
    assert '"linux/src/serverfs_mcp/linux_managed_upgrade.py"' in workflow
    assert "contents: read" in workflow
    assert "packages: write" not in workflow
    assert "continue-on-error:" not in workflow


def test_integration_requires_forward_linux_docker_core_upgrade() -> None:
    gate = text("integration-candidate.yml")
    assert "uses: ./.github/workflows/linux-forward-upgrade.yml" in gate
    job = text("linux-forward-upgrade.yml").split("jobs:", 1)[1]
    assert "runs-on: ubuntu-latest" in job
    assert "fetch-depth: 0" in job and "persist-credentials: false" in job
    assert 'SERVERFS_LINUX_DOCKER_ROLLBACK: "1"' in job
    assert "tests/test_linux_v27_docker_core_rollback.py" in job
    assert "scope: [core, owned, shared]" in job
    assert "fail-fast: false" in job
    assert 'node="test_historical_docker_core_upgrade_and_restart[$scope]"' in job
    assert 'cases[0].get("name") == sys.argv[2]' in job
    assert '"failure", "error", "skipped"' in job
    assert "continue-on-error:" not in job
    fixture = (ROOT / "linux/tests/test_linux_v27_docker_core_rollback.py").read_text(
        encoding="utf-8"
    )
    assert 'os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"' in fixture
    assert "enumerate((0, 1, 1))" in fixture
    assert '"--no-build", "--pull", "never"' in fixture or '"--no-build",\n' in fixture
    assert 'inspect["Image"] == images[index]' in fixture
    assert "LINUX_HISTORICAL_DOCKER_CORE_UPGRADE_RESTART_PASS" in fixture
    assert "SAME_INSTANCE_MANAGED_FILE_ONLY_FORWARD_UPGRADE=PASS" in fixture
    assert "666cc04e015ae2cca908cfbf1a6008fbda046d17:linux" in fixture
    migrated = (ROOT / "linux/tests/test_linux_migrated_core_forward_upgrade.py").read_text(
        encoding="utf-8"
    )
    assert "SAME_INSTANCE_MIGRATED_FILE_ONLY_FORWARD_UPGRADE=PASS" in migrated
    assert "SAME_INSTANCE_MIGRATED_PUBLISHED_HTTP_FORWARD_UPGRADE=PASS" in migrated
    assert "SAME_INSTANCE_MIGRATED_CONNECTOR_{mode.upper()}_FORWARD_UPGRADE=PASS" in migrated
    assert '("cloudflared",), ("openai-tunnel",), tuple(provider_tags)' in fixture
    assert "published_source=legacy_source" in fixture
    assert "stage_legacy_file_core(i, image, base=Path(base))" in migrated
    connector_fixture = (
        ROOT / "linux/tests/test_linux_connector_forward_upgrade.py"
    ).read_text(encoding="utf-8")
    assert "SAME_INSTANCE_MANAGED_CONNECTORS_UNCHANGED_FORWARD_UPGRADE=PASS" in connector_fixture
    assert "SAME_INSTANCE_MANAGED_CORE_INGRESS_PAIR_FORWARD_UPGRADE=PASS" in connector_fixture
    assert "ingress=True" in fixture
    assert "stage_file_only(i, Path(c), image, int(p), base=Path(b))" in fixture
    assert "upgrade_core(upgrade_id, images[1], base=upgrade_base)" in fixture
    assert 'after.deployment == {**before.deployment, "SERVERFS_IMAGE_ID": images[1]}' in fixture


def test_integration_fresh_linux_bridge_topologies_reuse_exact_candidate_image() -> (
    None
):
    gate = text("integration-candidate.yml")
    assert "uses: ./.github/workflows/linux-forward-upgrade.yml" in gate
    job = text("linux-forward-upgrade.yml").split("jobs:", 1)[1]
    assert "working-directory: linux/agent_bridge" in job
    assert 'test "$RUNNER_ENVIRONMENT" = github-hosted' in job
    assert "systemctl --user show --property=Version" in job
    fixture = (ROOT / "linux/tests/test_linux_v27_docker_core_rollback.py").read_text(
        encoding="utf-8"
    )
    assert 'for mode in ("owned", "shared"):' in fixture
    assert "fixture_root, patch, mode, images[1], overlay=False," in " ".join(
        fixture.split()
    )
    assert "SAME_SHA_FRESH_MANAGED_{mode.upper()}_ACCEPTANCE=PASS" in fixture
    assert "upgrade_to=images[1]" in fixture
    native = (ROOT / "linux/tests/test_linux_fresh_owned_native.py").read_text(encoding="utf-8")
    assert "SAME_INSTANCE_MANAGED_{mode.upper()}_CORE_FORWARD_UPGRADE=PASS" in native
    owner_fixture = (
        ROOT / "linux/tests/test_linux_shared_owner_forward_upgrade.py"
    ).read_text(encoding="utf-8")
    assert '@pytest.mark.parametrize("scope", ["core", "owned", "shared"])' in fixture
    assert "tmp_path, sources, images, baseline_python, suffix, mode=scope" in fixture
    assert (
        "SAME_INSTANCE_MANAGED_{mode.upper()}_OWNER_AND_CORES_FORWARD_UPGRADE=PASS"
        in owner_fixture
    )
    assert 'baseline("owner", "restart", "--bridge-id", bridge_id)' in owner_fixture
    assert "LinuxSharedOwnerOperator(bridge_id).upgrade(release)" in owner_fixture
    assert 'if scope in {"owned", "shared"}:' in fixture
    assert "upgrade_owned(release)" in owner_fixture
    assert "CORE_UPGRADE_CALLBACK_FAILED" in owner_fixture
    assert 'assert read_record(owner / "bridge/state") == owner_gate' in native
    assert fixture.index("exercise_fresh_bridge_topology(") < fixture.index(
        "enumerate((0, 1, 1))"
    )
    native = (ROOT / "linux/tests/test_linux_fresh_owned_native.py").read_text(
        encoding="utf-8"
    )
    assert "if not overlay:" in native
    assert 'os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"' in native
    assert "assert original_image == base" in native
    assert (
        'assert all(record["Image"] == image for record in native.values())' in native
    )
    assert 'if overlay and docker("image", "ls", "-q", tag):' in native


def test_macos_managed_forward_upgrade_fixture_pins_previous_release() -> None:
    source = (
        ROOT / "macos/deployment/macos/v0290-managed-upgrade-live.py"
    ).read_text(encoding="utf-8")
    assert 'BASELINE = "f997033c410bd5b42580adb5e243c90183e77e25"' in source
    assert (
        'OLD_SHA = "7e62b969269d666cf4eb25c8a72d4d83e7f2d102f352d5ee30a8d70ea507e008"'
        in source
    )
    assert '"--managed-policy"' in source
    assert '"--candidate-sha", required=True' in source
    assert "app_identity(root / APP_NAME) == signature" in source
    assert "gate.revision == revision" in source
    assert "SAME_INSTANCE_MANAGED_MACOS_FILE_ONLY_FORWARD_UPGRADE=PASS" in source


def test_integration_requires_forward_windows_scheduler_upgrade() -> None:
    gate = text("integration-candidate.yml")
    job = gate.split("  windows-scheduler-rollback:\n", 1)[1].split("  macos-gate:", 1)[
        0
    ]
    assert "runs-on: windows-latest" in job
    assert "fetch-depth: 0" in job and "persist-credentials: false" in job
    assert 'SERVERFS_WINDOWS_SCHEDULER_ROLLBACK: "1"' in job
    assert "tests/test_windows_v27_scheduler_core_rollback.py" in job
    assert 'if ($sid.EndsWith("-500"))' in job
    assert "tests/test_windows_v27_scheduler_hosted_identity.py" in job
    assert "actual upgrade NOT EXECUTED" in job
    assert "Separate ordinary-user native evidence required for release." in job
    assert '$cases[0].GetAttribute("name") -ne $case' in job
    assert 'SelectSingleNode("failure|error|skipped")' in job
    crash = job.split(
        "# The same private-owner requirement applies to the Shared journals.", 1
    )[1]
    assert 'if ($sid.EndsWith("-500"))' in crash
    assert "Shared journal crash acceptance NOT EXECUTED" in crash
    assert (
        "Separate ordinary-user same-candidate evidence required for release." in crash
    )
    assert "tests/test_shared_commit_crash.py tests/test_shared_commit_gate.py" in crash
    assert '"windows-shared-crash.xml"' in crash
    assert "$crashCases.Count -ne 4" in crash
    assert '@("alpha", "beta", "owner", "none")' in crash
    assert "Compare-Object $expected $actual" in crash
    assert (
        'SelectSingleNode("//testcase/failure|//testcase/error|//testcase/skipped")'
        in crash
    )
    assert "continue-on-error:" not in job
    fixture = (
        ROOT / "windows/tests/test_windows_v27_scheduler_core_rollback.py"
    ).read_text(encoding="utf-8")
    assert 'os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"' in fixture
    assert (
        "for index, release in enumerate((baseline, candidate, candidate)):" in fixture
    )
    assert 'scheduler.uninstall(manifest)["registered"] is False' in fixture
    assert "GetInstances(0)" in fixture and "InstanceGuid" in fixture
    assert "LastRunTime" not in fixture
    assert "SERVERFS_WINDOWS_SCHEDULER_ROLLBACK_LOCAL" in fixture
    assert "SAME_INSTANCE_MANAGED_WINDOWS_FILE_ONLY_FORWARD_UPGRADE=PASS" in fixture
    assert "for managed in (False, True):" in fixture
    assert '("--policy-mode", "managed-file-only")' in fixture
    assert 'assert revision == gate.revision' in fixture
    assert "_protected_tasks(manifest.task_name()) == prior_tasks" in fixture
    hosted = (
        ROOT / "windows/tests/test_windows_v27_scheduler_hosted_identity.py"
    ).read_text(encoding="utf-8")
    assert 'sid.endswith("-500")' in hosted
    assert "test_hosted_builtin_admin_token_owner_acl_boundary" in job
    assert "current_token_owner_sid()" in hosted
    assert "storage.check_private(path, directory=True, sid=sid)" in hosted
    assert "protect_new_file(rejected, foreign)" in hosted
    assert "pytest.raises(storage.StorageError" in hosted
    assert "storage.check_private(rejected, directory=True, sid=sid)" in hosted
    assert "REAL_ROLLBACK_NOT_EXECUTED" in hosted


def test_exact_integration_sha_gate_is_validation_only() -> None:
    gate = text("integration-candidate.yml")
    assert (
        "  push:\n    branches:\n      - integration/v0.27.0\n"
        "      - integration/v0.28.0\n"
        "      - integration/v0.29.0\n"
        "      - integration/v0.30.0\n"
    ) in gate
    assert "workflow_dispatch:" in gate
    assert "paths:" not in gate and "paths-ignore:" not in gate
    for workflow in (
        "container.yml",
        "linux-forward-upgrade.yml",
        "linux-bridge-forward-upgrade.yml",
        "windows-native.yml",
        "windows-agent.yml",
        "macos-native.yml",
        "pages.yml",
    ):
        assert gate.count(f"uses: ./.github/workflows/{workflow}") == 1
    assert "deploy_pages: false" in gate
    assert "container-publish.yml" not in gate and "wheel-release.yml" not in gate
    container = text("container.yml")
    publish = container.split("  publish:", 1)[1]
    assert (
        "if: github.event_name == 'push' && github.ref == 'refs/heads/main'" in publish
    )
    check = container.split("  container-check:", 1)[1].split("  publish:", 1)[0]
    assert "\n    if:" not in check
    pages = text("pages.yml")
    assert (
        pages.count(
            "github.workflow == 'Pages' && github.event_name == 'workflow_dispatch' && "
            "github.ref == 'refs/heads/main' && inputs.deploy_pages"
        )
        == 4
    )
    assert (
        pages.count(
            "if: github.event_name == 'pull_request' || "
            "(github.event_name == 'push' && "
            "(github.ref == 'refs/heads/integration/v0.27.0' || "
            "github.ref == 'refs/heads/integration/v0.28.0'))"
        )
        == 2
    )


def test_windows_native_ci_executes_v030_filesystem_tests() -> None:
    source = text("windows-native.yml")
    for filename in (
        "test_preview_edit_text_file.py",
        "test_read_image.py",
        "test_bounded_edit_payload.py",
    ):
        # Exercise the staged extension and the clean installed native wheel.
        assert source.count(f"tests/{filename}") == 2
    # The legacy POSIX flock-based upload suite cannot import on Windows.
    # Native upload/create/replace remains covered in the existing MCP E2E suite.
    assert "tests/test_binary_upload.py" not in source
    assert source.count("tests/test_windows_mcp_e2e.py") == 2
