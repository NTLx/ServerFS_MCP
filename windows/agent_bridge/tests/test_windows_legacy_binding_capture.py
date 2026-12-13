"""Native private-file candidate capture, using disposable Windows fixtures."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import pytest

from serverfs_agent_bridge import windows_legacy_migration_stage as migration
from serverfs_agent_bridge.config import BridgeConfig
from serverfs_agent_bridge.core_grants import CoreGrant
from serverfs_agent_bridge.lease_identity import alias_lease_id
from serverfs_agent_bridge.leases import LeaseManager
from serverfs_agent_bridge.managed_owner_gate import _directory, owner_admission
from serverfs_agent_bridge.managed_owner_state import _create_json, _create_raw, _read
from serverfs_agent_bridge.managed_reconciliation import ReconciliationError
from serverfs_agent_bridge.managed_shared_reconciliation import capture_shared_scope
from serverfs_agent_bridge.models import TaskStatus
from serverfs_agent_bridge.store import TaskStore
from serverfs_agent_bridge.submission_identity import CoreExecutionIdentity
from serverfs_agent_bridge.windows_legacy_binding_capture import (
    LegacyWindowsCore,
    capture_legacy_windows_candidate,
)
from serverfs_agent_bridge.windows_legacy_migration_stage import stage_legacy_windows_migration
from serverfs_agent_bridge.windows_security import current_user_sid
from test_core_retry_store import create
from test_legacy_grant_migration import GENERATION, _legacy_document, _private_directory


@pytest.fixture(params=["owned", "shared"])
def installation(tmp_path, request):
    mode = request.param
    base = tmp_path.resolve() / "instances"
    _private_directory(base)

    def home(identifier, component):
        instance = base / identifier
        for directory in (instance, instance / "services", instance / "services" / component):
            if not directory.exists():
                _private_directory(directory)
        return instance / "services" / component

    root = home("owner", "bridge")
    store = TaskStore(root / "state")
    _private_directory(root / "locks")
    rows = []
    for alias in ("alpha", "beta"):
        folder = tmp_path.resolve() / alias
        folder.mkdir()
        rows.append(
            {
                "alias": alias,
                "host_path": str(folder),
                "read_only": True,
                "agent_mode": "review",
                "agent_runtimes": ["fake"],
            }
        )
    pipe = r"\\.\pipe\serverfs-legacy-test-" + tmp_path.name
    raw_config = {
        "socket_path": pipe,
        "state_dir": str(root / "state"),
        "lock_dir": str(root / "locks"),
        "allowed_peer_sid": current_user_sid(),
        "core_grants_enabled": True,
        "bridge_id": "owner",
        "lease_key": "alias",
        "enable_fake_runtime": True,
        "workdirs": rows,
    }
    config = BridgeConfig.from_document(raw_config)
    scope = capture_shared_scope(tuple(config.policies._by_alias.values()))
    selections = (
        [("owner", scope)]
        if mode == "owned"
        else [("core-alpha", scope[:1]), ("core-beta", scope[1:])]
    )
    grants = []
    cores = []
    binding_paths = []
    methods = frozenset({"bridge.ping", "task.get", "task.list"})
    for i, (core_id, entries) in enumerate(selections):
        grant = CoreGrant(
            core_id,
            f"key-{i}",
            bytes([31 + i]) * 32,
            tuple((entry.alias, entry.policy_revision) for entry in entries),
            methods,
        )
        cores.append(
            LegacyWindowsCore(
                core_id,
                tuple(
                    (entry.alias, config.policies.get(entry.alias).host_path) for entry in entries
                ),
                methods,
            )
        )
        grants.append(grant)
        directory = home(core_id, "core")
        _create_json(
            directory,
            "bridge-binding.json",
            {
                "schema_version": 1,
                "instance_id": core_id,
                "bridge_id": "owner",
                "bridge_mode": mode,
                "key_id": grant.key_id,
                "secret_hex": grant.secret.hex(),
                "workdirs": [
                    {"alias": alias, "policy_sha256": digest} for alias, digest in grant.workdirs
                ],
            },
        )
        binding_paths.append(directory / "bridge-binding.json")
    _create_raw(root, "bridge.json", (json.dumps(raw_config, indent=2) + "\n").encode())
    _create_json(root / "state", "core-grants.json", _legacy_document("owner", tuple(grants)))
    return (
        root,
        store,
        tuple(grants),
        tuple(binding_paths),
        dict(
            bridge_id="owner",
            mode=mode,
            cores=tuple(cores),
            expected_pipe=pipe,
            verified_old_scope=scope,
            generation=GENERATION,
        ),
    )


def _snapshot(root, store, bindings):
    paths = (root / "bridge.json", root / "state/core-grants.json", store.db_path, *bindings)
    return tuple(path.read_bytes() for path in paths)


def test_capture_preserves_private_records_and_credentials(installation):
    root, store, old, bindings, arguments = installation
    before = _snapshot(root, store, bindings)
    candidate = capture_legacy_windows_candidate(root, **arguments)
    assert tuple(replace(grant, root_pins=()) for grant in candidate.grants.grants) == old
    assert candidate.grants.scope == arguments["verified_old_scope"]
    for (core, projected), path in zip(candidate.bindings, bindings, strict=True):
        original = _read(path.parent, path.name)
        assert core == original["instance_id"]
        assert projected == {**original, "schema_version": 2, "generation": GENERATION}
        assert original["secret_hex"] not in repr(candidate)
    assert _snapshot(root, store, bindings) == before
    assert not (root / "owner-installation.json").exists()


def test_history_only_requires_every_core_alias(installation):
    root, store, old, bindings, arguments = installation
    arguments["verified_old_scope"] = None
    before = _snapshot(root, store, bindings)
    with pytest.raises(ReconciliationError, match="ROOT_EVIDENCE_REQUIRED"):
        capture_legacy_windows_candidate(root, **arguments)
    assert _snapshot(root, store, bindings) == before
    from serverfs_agent_bridge.submission_identity import measure_root_identity

    for i, core in enumerate(arguments["cores"]):
        for j, (alias, path) in enumerate(core.roots):
            task = f"agt_history_{i}_{j}"
            create(
                store,
                task,
                core=core.core_id,
                alias=alias,
                identity=CoreExecutionIdentity(measure_root_identity(path), "c" * 64),
            )
            store.transition_task(task, TaskStatus.INTERRUPTED)
    before = _snapshot(root, store, bindings)
    candidate = capture_legacy_windows_candidate(root, **arguments)
    assert tuple(replace(grant, root_pins=()) for grant in candidate.grants.grants) == old
    assert _snapshot(root, store, bindings) == before


@pytest.mark.parametrize("case", ["wrong-root", "wrong-method", "wrong-pipe", "managed-marker"])
def test_capture_refuses_unverified_authority(installation, case, tmp_path):
    root, store, _, bindings, arguments = installation
    first = arguments["cores"][0]
    if case == "wrong-root":
        folder = tmp_path.resolve() / "other"
        folder.mkdir()
        first = replace(first, roots=((first.roots[0][0], folder), *first.roots[1:]))
        arguments["cores"] = (first, *arguments["cores"][1:])
    elif case == "wrong-method":
        first = replace(first, methods=frozenset({"bridge.ping"}))
        arguments["cores"] = (first, *arguments["cores"][1:])
    elif case == "wrong-pipe":
        arguments["expected_pipe"] += "-other"
    else:
        _create_json(root, "owner-installation.json", {"unexpected": True})
    before = _snapshot(root, store, bindings)
    with pytest.raises(ReconciliationError):
        capture_legacy_windows_candidate(root, **arguments)
    assert _snapshot(root, store, bindings) == before


def _prepare_leases(root, scope):
    _private_directory(root / "locks/active")
    return LeaseManager(
        root / "locks", lease_ids=tuple(alias_lease_id(entry.alias) for entry in scope)
    )


def test_stage_preserves_exact_original_bytes(installation):
    root, store, old, bindings, arguments = installation
    _prepare_leases(root, arguments["verified_old_scope"])
    before = _snapshot(root, store, bindings)
    candidate = capture_legacy_windows_candidate(root, **arguments)
    stage = stage_legacy_windows_migration(root, **arguments, verify_inhibited=lambda: None)
    assert _snapshot(root, store, bindings) == before
    backup, prepared = stage / "backup", stage / "prepared"
    assert (backup / "bridge/bridge.json").read_bytes() == before[0]
    assert (backup / "bridge/state/core-grants.json").read_bytes() == before[1]
    for (core, binding), raw in zip(candidate.bindings, before[3:], strict=True):
        path = backup / "bindings" / core / "bridge-binding.json"
        assert path.read_bytes() == raw
        assert _read(prepared / "bindings" / core, path.name) == binding
    assert _read(prepared / "bridge/state", "activation.json")["phase"] == "blocked"
    assert _read(prepared / "bridge/state", "core-grants.json") == candidate.grants.document
    assert tuple(replace(grant, root_pins=()) for grant in candidate.grants.grants) == old
    assert not (root / "state/activation.json").exists()
    assert not (root / "owner-installation.json").exists()
    with pytest.raises(FileExistsError):
        stage_legacy_windows_migration(root, **arguments, verify_inhibited=lambda: None)
    assert _snapshot(root, store, bindings) == before
    assert (backup / "bridge/bridge.json").read_bytes() == before[0]


@contextmanager
def _held_manager_lock(root):
    """Real native lock sharing semantics; no Scheduler operation."""
    state = root / "state"
    _create_raw(state, "activation.lock", b"fixture manager lock")
    with _directory(state) as (native, _):
        handle = native.open(
            str(state / "activation.lock"), 0xC0000000, 1, None, 3, 0x00200000, None
        )
        assert handle is not None and handle != native.security.INVALID_HANDLE_VALUE
        try:
            yield
        finally:
            native.close(handle)


def _tree(root):
    return {
        str(path.relative_to(root)): path.read_bytes() for path in root.rglob("*") if path.is_file()
    }


def _staged(installation):
    root, store, old, bindings, arguments = installation
    _prepare_leases(root, arguments["verified_old_scope"])
    before = _snapshot(root, store, bindings)
    stage = stage_legacy_windows_migration(root, **arguments, verify_inhibited=lambda: None)
    return root, store, old, bindings, arguments, before, stage


def test_publish_blocked_generation(installation):
    root, store, _, bindings, arguments, before, stage = _staged(installation)
    kwargs = {**arguments, "verify_inhibited": lambda: None}
    backup = _tree(stage / "backup")
    prepared = _tree(stage / "prepared")
    with pytest.raises(ValueError):
        migration.publish_blocked_legacy_windows_migration(root, **kwargs)
    assert _snapshot(root, store, bindings) == before
    with _held_manager_lock(root):
        migration.publish_blocked_legacy_windows_migration(root, **kwargs)
        config = BridgeConfig.load(root / "bridge.json")
        assert config.managed_generation == GENERATION
        with pytest.raises(ValueError, match="owner activation is not authorized"):
            owner_admission(config.state_dir, GENERATION)
        assert _read(root / "state", "activation.json")["phase"] == "blocked"
        assert store.db_path.read_bytes() == before[2]
        for key, raw in prepared.items():
            relative = Path(key)
            target = (
                root.joinpath(*relative.parts[1:])
                if relative.parts[0] == "bridge"
                else root.parents[2] / relative.parts[1] / "services/core/bridge-binding.json"
            )
            assert target.read_bytes() == raw
        published = _tree(root.parents[2])
        with pytest.raises(ReconciliationError):
            migration.publish_blocked_legacy_windows_migration(root, **kwargs)
        assert _tree(root.parents[2]) == published
    assert _tree(stage / "backup") == backup
    assert _tree(stage / "prepared") == prepared


@pytest.mark.parametrize("case", ["exact", "changed", "occupied"])
def test_shared_owner_policy_sealed_publication(installation, case):
    root, store, _, bindings, arguments = installation
    if arguments["mode"] != "shared":
        pytest.skip("independent Shared owner policy only")
    _prepare_leases(root, arguments["verified_old_scope"])
    before = _snapshot(root, store, bindings)
    raw = b"# independent operator input\n"
    kwargs = {**arguments, "verify_inhibited": lambda: None, "shared_owner_policy": raw}
    stage = stage_legacy_windows_migration(root, **kwargs)
    target = root / "serverfs.toml"
    sealed = stage / "prepared/bridge/serverfs.toml"
    assert sealed.read_bytes() == raw and not target.exists()
    if case == "changed":
        sealed.write_bytes(b"# changed\n")
    elif case == "occupied":
        _create_raw(root, "serverfs.toml", b"# unrelated existing policy\n")
    with _held_manager_lock(root):
        if case == "exact":
            migration.publish_blocked_legacy_windows_migration(root, **kwargs)
            assert target.read_bytes() == sealed.read_bytes() == raw
            assert _read(root / "state", "activation.json")["phase"] == "blocked"
        else:
            with pytest.raises(ValueError):
                migration.publish_blocked_legacy_windows_migration(root, **kwargs)
            assert _snapshot(root, store, bindings) == before
            assert not (root / "state/activation.json").exists()
            if case == "occupied":
                assert target.read_bytes() == b"# unrelated existing policy\n"
            else:
                assert not target.exists()


def test_publish_rejects_changed_staging_before_first_write(installation):
    root, store, _, bindings, arguments, before, stage = _staged(installation)
    path = stage / "prepared/bridge/state/core-grants.json"
    document = json.loads(path.read_bytes())
    document["grants"][0]["methods"] = ["bridge.ping"]
    path.write_text(json.dumps(document))
    with _held_manager_lock(root):
        with pytest.raises(ValueError, match="prepared artifacts differ"):
            migration.publish_blocked_legacy_windows_migration(
                root, **arguments, verify_inhibited=lambda: None
            )
    assert _snapshot(root, store, bindings) == before
    assert not (root / "state/activation.json").exists()


def test_publish_inhibition_lost_after_config(installation):
    root, store, _, bindings, arguments, before, stage = _staged(installation)
    backup = _tree(stage / "backup")
    prepared = _tree(stage / "prepared")

    def verify():
        if json.loads((root / "bridge.json").read_bytes()).get("managed_generation"):
            raise ValueError("native stop proof lost")

    with _held_manager_lock(root):
        with pytest.raises(ValueError, match="native stop proof lost"):
            migration.publish_blocked_legacy_windows_migration(
                root, **arguments, verify_inhibited=verify
            )
        assert (root / "bridge.json").read_bytes() == (
            stage / "prepared/bridge/bridge.json"
        ).read_bytes()
        assert _snapshot(root, store, bindings)[1:] == before[1:]
        assert not (root / "state/activation.json").exists()
        with pytest.raises(ValueError, match="owner activation is not authorized"):
            owner_admission(root / "state", GENERATION)
        interrupted = _tree(root.parents[2])
        with pytest.raises(ReconciliationError):
            migration.publish_blocked_legacy_windows_migration(
                root, **arguments, verify_inhibited=lambda: None
            )
        assert _tree(root.parents[2]) == interrupted
    assert _tree(stage / "backup") == backup
    assert _tree(stage / "prepared") == prepared


def test_publish_create_only_race(installation, monkeypatch):
    root, store, _, bindings, arguments, before, stage = _staged(installation)
    target = root / "owner-installation.json"
    raced = b"unexpected concurrent authority"
    real_read = migration._read_optional

    def race(path):
        result = real_read(path)
        if path == target and result is None and list(root.glob(".migration-*")):
            _create_raw(root, target.name, raced)
        return result

    monkeypatch.setattr(migration, "_read_optional", race)
    with _held_manager_lock(root):
        with pytest.raises(FileExistsError):
            migration.publish_blocked_legacy_windows_migration(
                root, **arguments, verify_inhibited=lambda: None
            )
    assert target.read_bytes() == raced
    assert _read(root / "state", "activation.json")["phase"] == "blocked"
    assert _snapshot(root, store, bindings)[1:] == before[1:]
    assert not (root / "owner-scope.json").exists()
    assert not list(root.glob(".migration-*"))
    assert (root / "bridge.json").read_bytes() == (
        stage / "prepared/bridge/bridge.json"
    ).read_bytes()


@pytest.mark.skipif(
    os.environ.get("SERVERFS_LEGACY_WINDOWS_SOURCE") != "1",
    reason="explicit local v0.27 source compatibility check required",
)
def test_v027_source_config_first_fence(installation, tmp_path):
    """Use the exact tagged source locally; not a released wheel or live service."""
    import io
    import zipfile

    root, store, _, bindings, arguments, before, stage = _staged(installation)
    repo = Path(__file__).resolve().parents[3]
    release = "666cc04e015ae2cca908cfbf1a6008fbda046d17"
    archive = subprocess.run(
        ["git", "-C", str(repo), "archive", "--format=zip", f"{release}:windows/agent_bridge/src"],
        capture_output=True,
        check=True,
        timeout=30,
    ).stdout
    old = tmp_path / "v027-source"
    with zipfile.ZipFile(io.BytesIO(archive)) as source:
        source.extractall(old)
    script = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from serverfs_agent_bridge import config
assert Path(config.__file__).resolve().is_relative_to(Path(sys.argv[1]).resolve())
config.BridgeConfig.load(Path(sys.argv[2]))
"""

    def old_parser(path):
        return subprocess.run(
            [sys.executable, "-B", "-c", script, str(old), str(path)],
            capture_output=True,
            text=True,
            timeout=15,
        )

    assert old_parser(root / "bridge.json").returncode == 0
    with _held_manager_lock(root):
        original_publish = migration._publish
        checked = []

        def publish_and_check(path, raw, previous):
            original_publish(path, raw, previous)
            result = old_parser(root / "bridge.json")
            assert result.returncode != 0 and "managed_generation" in result.stderr
            with pytest.raises(ValueError, match="owner activation is not authorized"):
                owner_admission(root / "state", GENERATION)
            checked.append(path)

        from unittest.mock import patch

        with patch.object(migration, "_publish", publish_and_check):
            migration.publish_blocked_legacy_windows_migration(
                root, **arguments, verify_inhibited=lambda: None
            )
        assert checked[0] == root / "bridge.json"
        assert len(checked) == len(_tree(stage / "prepared"))
    assert store.db_path.read_bytes() == before[2]
    assert all(_read(path.parent, path.name)["generation"] == GENERATION for path in bindings)


@pytest.mark.skipif(
    os.environ.get("SERVERFS_LEGACY_WINDOWS_COORDINATOR") != "1",
    reason="explicit isolated native Job/pipe coordinator check required",
)
def test_native_job_and_pipe_legacy_coordinator(installation, monkeypatch, tmp_path):
    """Actual old source, named Job and signed pipe; simulated Scheduler roster."""
    import asyncio
    import io
    import secrets
    import time
    import zipfile
    from types import SimpleNamespace

    from serverfs_mcp.agent_lifecycle import bootstrap_frame_bytes
    from serverfs_mcp.windows_job import WindowsJob
    from serverfs_mcp.windows_process import process_identity
    from serverfs_mcp.windows_v25 import (
        bridge_resources,
        legacy_bridge_inventory,
        readiness,
        storage,
    )
    from serverfs_mcp.windows_v25 import migration as core_migration
    from serverfs_mcp.windows_v25.bridge_peer_job import require_job_absent
    from serverfs_mcp.windows_v25.core_bridge_binding import NativeCoreBridgeBinding
    from serverfs_mcp.windows_v25.migration import coordinate_legacy_bridge_publication

    root, store, grants, bindings, arguments = installation
    _prepare_leases(root, arguments["verified_old_scope"])
    sid = current_user_sid()
    bridge_id = arguments["bridge_id"]
    pipe = arguments["expected_pipe"]
    job_name = "Global\\serverfs-agent-bridge-job-v25-" + secrets.token_hex(16)
    require_job_absent(job_name)
    bridge = SimpleNamespace(instance_id=bridge_id, sid=sid)
    entries = tuple(
        SimpleNamespace(
            core_id=core.core_id,
            roots=core.roots,
            binding=SimpleNamespace(
                binding=NativeCoreBridgeBinding(
                    instance_id=core.core_id,
                    bridge_mode=arguments["mode"],
                    bridge_id=bridge_id,
                    key_id=grant.key_id,
                    secret=grant.secret,
                    policy_revisions=grant.workdirs,
                    pipe_name=pipe,
                    job_name=job_name,
                    lock_dir=root / "locks",
                )
            ),
        )
        for core, grant in zip(arguments["cores"], grants, strict=True)
    )
    monkeypatch.setattr(
        storage,
        "home",
        lambda component, instance: (
            root if component == "bridge" else root.parents[2] / instance / "services/core"
        ),
    )
    monkeypatch.setattr(
        bridge_resources,
        "WindowsBridgeResources",
        lambda *_: SimpleNamespace(pipe_name=pipe, job_name=job_name),
    )
    monkeypatch.setattr(
        legacy_bridge_inventory,
        "capture_stopped_legacy_windows_attachments",
        lambda *a, **k: entries,
    )
    running = True

    def inhibited(*args, **kwargs):
        assert not running

    monkeypatch.setattr(
        legacy_bridge_inventory, "require_legacy_windows_attachments_inhibited", inhibited
    )
    # This older Job fixture deliberately models only the Bridge attachment
    # (including a test-only fake runtime). Core manifest/NTFS stage behavior
    # is exercised independently in test_windows_legacy_bridge_inventory.
    stages = []
    published = []
    refuse_plan = False

    def plan(entry, owner, *, mode, generation):
        assert owner is bridge and entry in entries and mode == arguments["mode"]
        if refuse_plan:
            raise ValueError("fixture Core preflight refused")
        return entry.core_id, generation

    def stage(owner, *, mode, expected, generation, scheduler, verify_inhibited):
        assert owner is bridge and expected == entries and mode == arguments["mode"]
        verify_inhibited()
        assert all(_read(path.parent, path.name)["generation"] == generation for path in bindings)
        stages.append(generation)

    monkeypatch.setattr(core_migration, "plan_legacy_bridge_core", plan)
    monkeypatch.setattr(core_migration, "stage_blocked_legacy_bridge_cores", stage)

    def publish(owner, *, mode, expected, generation, scheduler, writers, verify_owner_stopped):
        assert owner is bridge and mode == arguments["mode"] and expected == entries
        assert set(writers) == {entry.core_id for entry in entries}
        verify_owner_stopped()
        published.append(generation)

    monkeypatch.setattr(core_migration, "publish_blocked_legacy_bridge_cores", publish)
    repo = Path(__file__).resolve().parents[3]
    release = "666cc04e015ae2cca908cfbf1a6008fbda046d17"
    archive = subprocess.run(
        ["git", "-C", str(repo), "archive", "--format=zip", f"{release}:windows/agent_bridge/src"],
        capture_output=True,
        check=True,
        timeout=30,
    ).stdout
    old = tmp_path / "v027-coordinator"
    with zipfile.ZipFile(io.BytesIO(archive)) as source:
        source.extractall(old)
    script = (
        "import sys; from pathlib import Path; sys.path.insert(0,sys.argv.pop(1)); "
        "from serverfs_agent_bridge import main; "
        "assert Path(main.__file__).is_relative_to(Path(sys.path[0])); main.main()"
    )
    owner = WindowsJob(job_name)
    child = None
    supervisor = None
    try:
        owner.open()
        child = subprocess.Popen(
            [
                os.environ.get("SERVERFS_LEGACY_FIXTURE_PYTHON", sys.executable),
                "-B",
                "-c",
                script,
                str(old),
                "--config",
                str(root / "bridge.json"),
                "--supervised",
            ],
            creationflags=subprocess.CREATE_NO_WINDOW | 0x00000004,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        owner.assign(child)
        owner.resume(child)
        assert child.stdin is not None
        child.stdin.write(bootstrap_frame_bytes(None))
        child.stdin.flush()
        deadline = time.monotonic() + 15
        for entry in entries:
            _, client = entry.binding.binding.build_wiring(peer_validator=owner.contains_pid)
            for alias, _ in entry.binding.binding.policy_revisions:
                while True:
                    try:
                        assert asyncio.run(client.call("bridge.ping", {"workdir": alias})) == {
                            "status": "ok"
                        }
                        break
                    except Exception:
                        if child.poll() is not None:
                            _, diagnostic = child.communicate(timeout=5)
                            pytest.fail(f"released fixture exited: {diagnostic[-1000:]!r}")
                        assert time.monotonic() < deadline
                        time.sleep(0.1)
        # The Scheduler owns a separate supervisor, not the worker in its Job.
        supervisor = subprocess.Popen(
            [sys.executable, "-B", "-c", "import time; time.sleep(120)"],
            creationflags=subprocess.CREATE_NO_WINDOW,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        identity = process_identity(supervisor.pid)
        assert identity is not None
        monkeypatch.setattr(readiness, "_current_identity", lambda _: identity if running else None)

        class FixtureScheduler:
            def status(self, item):
                assert item is bridge
                return {
                    "registered": True,
                    "running": running,
                    "enabled": running,
                    "readiness": "owner_alive" if running else "offline",
                }

            def stop(self, item):
                nonlocal running, supervisor
                assert item is bridge and running and supervisor is not None
                supervisor.terminate()
                supervisor.wait(timeout=15)
                # Drop our fixture's Popen reference to the exited kernel object.
                supervisor = None
                running = False
                owner.close()

        generation = GENERATION
        if os.environ.get("SERVERFS_LEGACY_MIGRATION_WORKER") == "1":
            import contextlib

            from serverfs_mcp.windows_v25 import cli
            from serverfs_mcp.windows_v25.migration import require_migration_worker

            require_migration_worker()
            monkeypatch.setattr(storage, "load", lambda *a: bridge)
            monkeypatch.setattr(cli, "Scheduler", FixtureScheduler)
            argv = [
                "bridge",
                "--instance",
                bridge_id,
                "migrate-v0270",
                "--publish-core-selectors",
                "--bridge-mode",
                arguments["mode"],
                *(
                    value
                    for core in arguments["cores"]
                    for method in sorted(core.methods)
                    for value in ("--core-method", f"{core.core_id}:{method}")
                ),
            ]
            with contextlib.redirect_stdout(io.StringIO()):
                assert cli.main(argv) != 0
            assert running and not (root / "legacy-v027-migration").exists()
            from serverfs_agent_bridge.submission_identity import measure_root_identity

            for i, core in enumerate(arguments["cores"]):
                for j, (alias, path) in enumerate(core.roots):
                    task = f"agt_worker_history_{i}_{j}"
                    create(
                        store,
                        task,
                        core=core.core_id,
                        alias=alias,
                        identity=CoreExecutionIdentity(measure_root_identity(path), "c" * 64),
                    )
                    store.transition_task(task, TaskStatus.INTERRUPTED)
            refuse_plan = True
            with contextlib.redirect_stdout(io.StringIO()):
                assert cli.main(argv) != 0
            assert running and child.poll() is None
            assert not (root / "legacy-v027-migration").exists()
            assert not stages and not published
            for entry in entries:
                _, client = entry.binding.binding.build_wiring(peer_validator=owner.contains_pid)
                for alias, _ in entry.binding.binding.policy_revisions:
                    assert asyncio.run(client.call("bridge.ping", {"workdir": alias})) == {
                        "status": "ok"
                    }
            refuse_plan = False
            print("LEGACY_WINDOWS_CORE_PREFLIGHT_REFUSED_BEFORE_STOP=PASS", flush=True)
            with contextlib.redirect_stdout(io.StringIO()) as output:
                assert cli.main(argv) == 0
            result = json.loads(output.getvalue())
            generation = result["generation"]
            assert len(bytes.fromhex(generation)) == 16
            print("LEGACY_INSTALLED_WORKER_ENTRY=PASS", flush=True)
        else:
            result = coordinate_legacy_bridge_publication(
                bridge,
                mode=arguments["mode"],
                scheduler=FixtureScheduler(),
                methods_by_core={core.core_id: core.methods for core in arguments["cores"]},
                verified_old_scope=arguments["verified_old_scope"],
                generation=generation,
                publish_selectors=True,
            )
        assert result == {"bridge_id": bridge_id, "generation": generation, "phase": "blocked"}
        assert stages == [generation]
        assert published == [generation]
        child.wait(timeout=15)
        require_job_absent(job_name)
        assert all(_read(path.parent, path.name)["generation"] == generation for path in bindings)
        with pytest.raises(ValueError, match="not authorized"):
            owner_admission(root / "state", generation)
        assert store.db_path.is_file()
        print("LEGACY_WINDOWS_NATIVE_JOB_PIPE_BLOCKED=PASS", flush=True)
    finally:
        if supervisor is not None:
            supervisor.terminate()
            supervisor.wait(timeout=15)
        owner.close()
        if child is not None:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=15)
        require_job_absent(job_name)


def test_stage_refuses_held_native_lease(installation):
    root, store, _, bindings, arguments = installation
    manager = _prepare_leases(root, arguments["verified_old_scope"])
    before = _snapshot(root, store, bindings)
    alias = arguments["verified_old_scope"][0].alias
    lease = manager.acquire_exclusive(alias_lease_id(alias))
    try:
        from serverfs_agent_bridge.errors import BridgeError

        with pytest.raises(BridgeError):
            stage_legacy_windows_migration(root, **arguments, verify_inhibited=lambda: None)
    finally:
        lease.release()
    assert not (root / "legacy-v027-migration").exists()
    assert _snapshot(root, store, bindings) == before


def test_stage_refuses_lost_inhibition(installation):
    root, store, _, bindings, arguments = installation
    _prepare_leases(root, arguments["verified_old_scope"])
    before = _snapshot(root, store, bindings)
    checks = 0

    def verify():
        nonlocal checks
        checks += 1
        if checks == 3:
            raise ValueError("native stop proof lost")

    with pytest.raises(ValueError, match="native stop proof lost"):
        stage_legacy_windows_migration(root, **arguments, verify_inhibited=verify)
    assert (root / "legacy-v027-migration/prepared/bridge/state/activation.json").exists()
    assert _snapshot(root, store, bindings) == before
    assert not (root / "state/activation.json").exists()
    with pytest.raises(FileExistsError):
        stage_legacy_windows_migration(root, **arguments, verify_inhibited=lambda: None)
