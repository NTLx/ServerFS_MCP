"""Native Windows owned-v2 credential ledger, without starting services."""

import json
from contextlib import contextmanager
from dataclasses import replace

import pytest

from serverfs_agent_bridge import private_state
from serverfs_agent_bridge.managed_owner_gate import owner_admission
from serverfs_agent_bridge.managed_owner_state import (
    INSTALLATION,
    LEDGER,
    publish_prepared_ledger,
    read_owner_state,
    require_blocked_owner,
    stage_managed_owned_grants,
    stage_owner_state,
    verify_prepared_grants,
)
from serverfs_agent_bridge.managed_reconciliation import ReconciliationPlan


@contextmanager
def _blocked_manager(directory, generation):
    import os
    import subprocess

    from serverfs_agent_bridge.managed_owner_gate import generation_revision
    from test_windows_managed_owner_gate_ipc import _CHILD, _CORE, _PYTHON, _marker

    if not _PYTHON.is_file():
        pytest.skip("local Core dev venv required for native writer")

    child = subprocess.Popen(
        [
            str(_PYTHON),
            "-B",
            "-c",
            _CHILD,
            str(directory),
            generation_revision(generation),
            generation,
        ],
        env={**os.environ, "PYTHONPATH": str(_CORE / "src")},
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        _marker(child, "BLOCKED")
        yield
    finally:
        child.kill()
        child.communicate(timeout=10)


@pytest.mark.parametrize("native_manager", [False, True])
def test_native_owned_ledger(tmp_path, native_manager, monkeypatch):
    home = tmp_path.resolve() / "owner"
    for directory in (home, home / "state"):
        private_state.ensure_private_directory(
            directory,
            mode=0o700,
            messages=private_state.DirectoryMessages("not directory", "not owner", "not private"),
        )
    grant = {
        "core_id": "alpha",
        "key_id": "key-a",
        "secret_hex": "ab" * 32,
        "methods": ["bridge.ping", "repo.inspect"],
        "workdirs": [{"alias": "repo", "policy_sha256": "a" * 64, "root_sha256": "b" * 64}],
    }
    generation = "1" * 32
    stage_owner_state(home, bridge_id="alpha", grant=grant, generation=generation)
    state = read_owner_state(home, bridge_id="alpha", core_id="alpha")
    verify_prepared_grants(state, generation=generation, grants=(state.credential,))
    with pytest.raises(ValueError, match="owner activation"):
        owner_admission(home / "state", generation)
    with pytest.raises(ValueError, match="prepared owner grants"):
        verify_prepared_grants(
            state, generation=generation, grants=(replace(state.credential, secret=b"x" * 32),)
        )
    with pytest.raises(FileExistsError):
        stage_owner_state(home, bridge_id="alpha", grant=grant, generation=generation)
    assert read_owner_state(home, bridge_id="alpha", core_id="alpha") == state
    installation = (home / INSTALLATION).read_bytes()
    path = home / LEDGER
    if native_manager:
        # Exercise the real native manager in its own Core interpreter.
        disabled_plan = ReconciliationPlan((), True, (), ())
        next_generation = "2" * 32
        with _blocked_manager(home / "state", next_generation):
            prior_ledger = path.read_bytes()
            for wrong_generation, wrong_transaction in (
                ("f" * 32, next_generation),
                (next_generation, "f" * 32),
            ):
                with pytest.raises(ValueError, match="not blocked"):
                    require_blocked_owner(
                        home / "state", generation=wrong_generation, transaction=wrong_transaction
                    )
                with pytest.raises(ValueError, match="not blocked"):
                    publish_prepared_ledger(
                        home,
                        previous=state,
                        plan=disabled_plan,
                        generation=wrong_generation,
                        transaction=wrong_transaction,
                    )
                assert path.read_bytes() == prior_ledger
                assert (home / INSTALLATION).read_bytes() == installation
            from serverfs_agent_bridge import managed_owner_state

            create = managed_owner_state._create_json

            def changed_candidate(directory, name, document):
                create(directory, name, {**document, "prepared_generation": "f" * 32})

            with monkeypatch.context() as patch:
                patch.setattr(managed_owner_state, "_create_json", changed_candidate)
                with pytest.raises(ValueError, match="candidate changed"):
                    publish_prepared_ledger(
                        home,
                        previous=state,
                        plan=disabled_plan,
                        generation=next_generation,
                        transaction=next_generation,
                    )
            assert path.read_bytes() == prior_ledger
            assert (home / INSTALLATION).read_bytes() == installation
            assert not list(home.glob(".owner-scope-*"))
            disabled = publish_prepared_ledger(
                home,
                previous=state,
                plan=disabled_plan,
                generation=next_generation,
                transaction=next_generation,
            )
            with pytest.raises(ValueError, match="state changed"):
                publish_prepared_ledger(
                    home,
                    previous=state,
                    plan=disabled_plan,
                    generation=next_generation,
                    transaction=next_generation,
                )
        with pytest.raises(ValueError, match="manager lock"):
            publish_prepared_ledger(
                home,
                previous=disabled,
                plan=disabled_plan,
                generation="3" * 32,
                transaction="3" * 32,
            )
        assert disabled == read_owner_state(home, bridge_id="alpha", core_id="alpha")
        restore = ReconciliationPlan(state.prepared_scope, True, (), (state.credential,))
        with _blocked_manager(home / "state", "3" * 32):
            restored = publish_prepared_ledger(
                home, previous=disabled, plan=restore, generation="3" * 32, transaction="3" * 32
            )
        assert restored.prepared_scope == state.prepared_scope
        assert (home / INSTALLATION).read_bytes() == installation
    else:
        doc = json.loads(path.read_text())
        doc.update(prepared_scope=[], prepared_methods=[], prepared_generation="2" * 32)
        path.write_text(json.dumps(doc))
        disabled = read_owner_state(home, bridge_id="alpha", core_id="alpha")
    doc = json.loads(path.read_text())
    assert disabled.credential == state.credential
    assert disabled.retained_scope == state.retained_scope
    verify_prepared_grants(disabled, generation="2" * 32, grants=())
    assert (home / INSTALLATION).read_bytes() == installation
    doc["retained_scope"][0]["root_sha256"] = "f" * 64
    path.write_text(json.dumps(doc))
    with pytest.raises(ValueError, match="installed owner state"):
        read_owner_state(home, bridge_id="alpha", core_id="alpha")


def test_managed_staging_publishes_exact_grants_and_refuses_adoption(tmp_path):
    from serverfs_agent_bridge.core_grants import core_workdir_policy_digest
    from serverfs_agent_bridge.core_grants_private import _parse_grants
    from serverfs_agent_bridge.submission_identity import measure_root_identity
    from test_windows_managed_owner_gate_ipc import _config

    home = tmp_path.resolve() / "owner"
    for directory in (home, home / "state", home / "locks"):
        private_state.ensure_private_directory(
            directory,
            mode=0o700,
            messages=private_state.DirectoryMessages("not directory", "not owner", "not private"),
        )
    generation = "3" * 32
    config = replace(_config(home), managed_generation=generation)
    policy = config.policies.get("repo")
    document = {
        "schema_version": 3,
        "bridge_id": config.bridge_id,
        "generation": generation,
        "grants": [
            {
                "core_id": config.bridge_id,
                "key_id": "key-a",
                "secret_hex": "ab" * 32,
                "methods": ["bridge.ping"],
                "workdirs": [
                    {
                        "alias": "repo",
                        "policy_sha256": core_workdir_policy_digest(policy),
                        "root_sha256": measure_root_identity(policy.host_path),
                    }
                ],
            }
        ],
    }
    with pytest.raises(ValueError):
        stage_managed_owned_grants(home, config, {**document, "generation": "4" * 32})
    assert not (home / INSTALLATION).exists()
    state = stage_managed_owned_grants(home, config, document)
    persisted = json.loads((config.state_dir / "core-grants.json").read_text())
    verify_prepared_grants(
        state,
        generation=generation,
        grants=_parse_grants(persisted, config.bridge_id, config.policies),
    )
    with pytest.raises(ValueError, match="owner activation"):
        owner_admission(config.state_dir, generation)
    with pytest.raises(ValueError, match="state already exists"):
        stage_managed_owned_grants(home, config, document)
    assert read_owner_state(home, bridge_id=config.bridge_id, core_id=config.bridge_id) == state


@pytest.mark.parametrize("publish", [False, True, "partial", "receipt", "runtime-list", "manager"])
def test_read_only_attachment_validates_native_pins_and_owner_policy(
    tmp_path, monkeypatch, publish
):
    import hashlib
    import secrets
    import sys

    from serverfs_agent_bridge.config import BridgeConfig
    from serverfs_agent_bridge.core_grants import core_workdir_policy_digest
    from serverfs_agent_bridge.managed_owner_gate import generation_revision
    from serverfs_agent_bridge.managed_owner_state import _create_json
    from serverfs_agent_bridge.submission_identity import measure_root_identity
    from serverfs_agent_bridge.windows_managed_attachment import inspect_attachment
    from test_windows_managed_owner_gate_ipc import _config

    instance = "fixture-" + secrets.token_hex(6) if publish == "manager" else "bridge-test"
    home = tmp_path.resolve() / instance / "services" / "bridge"
    core = home.parent / "core"
    for directory in (home.parent.parent, home.parent, home, home / "state", home / "locks", core):
        private_state.ensure_private_directory(
            directory,
            mode=0o700,
            messages=private_state.DirectoryMessages("not directory", "not owner", "not private"),
        )
    _config(home)
    path = home / "bridge.json"
    document = json.loads(path.read_text())
    generation = "a" * 32
    document.update(managed_generation=generation, enable_fake_runtime=False)
    document["workdirs"][0]["agent_runtimes"] = []
    if publish == "runtime-list":
        document["acp_profiles"] = [{"id": "external", "command": sys.executable}]
        document["workdirs"][0].update(
            agent_runtimes=["acp-external"],
            agent_mode="workspace-write",
            read_only=False,
        )
    if publish == "manager":
        from serverfs_agent_bridge.local_ipc import PIPE_NAMESPACE
        from serverfs_agent_bridge.windows_security import current_user_sid

        sid = current_user_sid()
        native_digest = hashlib.sha256(
            b"serverfs-windows-v25-bridge\0"
            + sid.upper().encode("ascii")
            + b"\0"
            + instance.encode("ascii")
        ).hexdigest()
        document.update(
            bridge_id=instance,
            allowed_peer_sid=sid,
            socket_path=PIPE_NAMESPACE + "serverfs-agent-bridge-v25-" + native_digest[:16],
        )
        document["workdirs"][0]["read_only"] = False
        document["workdirs"][0]["agent_mode"] = "workspace-write"
        document["workdirs"][0]["agent_runtimes"] = ["codex", "claude"]
        codex_home = tmp_path / "fixture-codex-home"
        codex_home.mkdir()
        document["codex"] = {"enabled": True, "codex_home": str(codex_home)}
        document["claude"] = {"enabled": True}
    path.unlink()
    _create_json(home, "bridge.json", document)
    config = BridgeConfig.load(path)
    policy = config.policies.get("repo")
    digest = core_workdir_policy_digest(policy)
    grant = {
        "core_id": config.bridge_id,
        "key_id": "key-a",
        "secret_hex": "ab" * 32,
        "methods": (
            [
                "bridge.ping",
                "runtime.list",
                "runtime.models",
                "task.submit",
                "task.get",
                "task.list",
            ]
            if publish == "manager"
            else ["bridge.ping", "runtime.list"]
            if publish == "runtime-list"
            else ["bridge.ping"]
        ),
        "workdirs": [
            {
                "alias": "repo",
                "policy_sha256": digest,
                "root_sha256": measure_root_identity(policy.host_path),
            }
        ],
    }
    stage_managed_owned_grants(
        home,
        config,
        {
            "schema_version": 3,
            "bridge_id": config.bridge_id,
            "generation": generation,
            "grants": [grant],
        },
    )
    binding = {
        "schema_version": 2,
        "instance_id": config.bridge_id,
        "bridge_mode": "owned",
        "bridge_id": config.bridge_id,
        "key_id": "key-a",
        "secret_hex": "ab" * 32,
        "workdirs": [{"alias": "repo", "policy_sha256": digest}],
        "generation": generation,
    }
    _create_json(core, "bridge-binding.json", binding)
    request = {"workdirs": document["workdirs"]}
    if publish == "manager":
        request["runtimes"] = {"codex": document["codex"], "claude": document["claude"]}
    if publish == "runtime-list":
        request["acp_profiles"] = document["acp_profiles"]

    def no_reopen(*args, **kwargs):
        raise AssertionError("owner policy must be parsed from its captured document")

    monkeypatch.setattr(BridgeConfig, "load", no_reopen)
    with pytest.raises(ValueError, match="owner activation"):
        inspect_attachment(home, config.bridge_id, request)
    assert inspect_attachment(home, config.bridge_id, request, staged=True) == generation
    # A fixture-only committed journal; native journal publication is
    # independently exercised by the manager and IPC tests.
    gate = config.state_dir / "activation.json"
    gate.write_text(
        json.dumps(
            {
                "schema": 1,
                "phase": "applied",
                "revision": generation_revision(generation),
                "transaction": generation,
            }
        )
    )
    paths = [
        path,
        gate,
        home / INSTALLATION,
        home / LEDGER,
        core / "bridge-binding.json",
        config.state_dir / "core-grants.json",
    ]
    before = [item.read_bytes() for item in paths]
    if publish == "runtime-list":
        assert inspect_attachment(home, config.bridge_id, request) == generation
        with pytest.raises(ValueError, match="execution quiescence"):
            inspect_attachment(home, config.bridge_id, request, nonexecuting=True)
        assert [item.read_bytes() for item in paths] == before
        return
    assert inspect_attachment(home, config.bridge_id, request, nonexecuting=True) == generation

    from serverfs_agent_bridge.models import TaskStatus
    from serverfs_agent_bridge.store import TaskStore
    from test_managed_reconciliation import create

    store = TaskStore(config.state_dir)
    create(store, "agt_active", core=config.bridge_id)
    with pytest.raises(ValueError, match="durable task state"):
        inspect_attachment(home, config.bridge_id, request, nonexecuting=True)
    # Core-only restart must still accept the same unchanged owner policy.
    assert inspect_attachment(home, config.bridge_id, request) == generation
    assert [item.read_bytes() for item in paths] == before
    store.transition_task("agt_active", TaskStatus.INTERRUPTED)
    assert inspect_attachment(home, config.bridge_id, request, nonexecuting=True) == generation

    from serverfs_agent_bridge.windows_managed_attachment import (
        preflight_owner_update,
        prepare_installed_owner_update,
    )

    narrowed = {
        **request,
        "workdirs": [
            {
                **request["workdirs"][0],
                "agent_mode": "disabled",
                "agent_runtimes": [],
                "read_only": True,
                "repo_ops_enabled": False,
            }
        ],
    }
    prior_state = read_owner_state(home, bridge_id=config.bridge_id, core_id=config.bridge_id)
    database = config.state_dir / "state.sqlite3"
    snapshot = database.read_bytes()
    from serverfs_agent_bridge.errors import BridgeError
    from serverfs_agent_bridge.lease_identity import alias_lease_id
    from serverfs_agent_bridge.leases import LeaseManager
    from serverfs_agent_bridge.recovery import ActiveGuardManager

    def preflight():
        return preflight_owner_update(
            home, config.bridge_id, request, narrowed, generation="f" * 32
        )

    with pytest.raises(ValueError, match="lease inventory"):
        preflight()
    assert not list(config.lock_dir.iterdir())
    lease_id = alias_lease_id("repo")
    leases = LeaseManager(config.lock_dir, lease_ids=(lease_id,))
    guards = ActiveGuardManager(config.lock_dir)
    with leases.acquire_exclusive(lease_id):
        with pytest.raises(BridgeError, match="busy"):
            preflight()
    guards.create(
        lease_id=lease_id,
        task_id="fixture",
        runtime="codex",
        workdir_alias="repo",
        correlation_id=None,
    )
    with pytest.raises(ValueError, match="recovery guard"):
        preflight()
    for item in (config.lock_dir / "active").iterdir():
        item.unlink()
    if publish == "manager":
        import ctypes
        import subprocess
        from ctypes import wintypes

        from serverfs_agent_bridge.windows_managed_attachment import publish_manager_update

        fresh = tmp_path / "fresh-workdir"
        fresh.mkdir()
        next_request = {
            **request,
            "runtimes": {"qoder": {"enabled": True}},
            "limits": {"max_active_tasks": 2},
            "workdirs": [
                {**request["workdirs"][0], "agent_runtimes": ["qoder"]},
                {
                    **request["workdirs"][0],
                    "alias": "added",
                    "host_path": str(fresh),
                    "agent_runtimes": ["qoder"],
                },
            ],
        }
        receipt = prepare_installed_owner_update(home, config.bridge_id, next_request)
        assert receipt["aliases"] == ["added", "repo"]
        transaction = receipt["generation"]
        envelope = {
            "request": next_request,
            "receipt": receipt,
            "transaction": transaction,
            "core_revision": generation_revision(transaction),
        }
        unchanged = [item for item in paths if item != gate]
        initial = [item.read_bytes() for item in unchanged]

        def worker(payload):
            return subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-m",
                    "serverfs_agent_bridge.windows_managed_attachment",
                    str(home),
                    instance,
                    "--publish-update",
                ],
                input=json.dumps(payload),
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )

        with _blocked_manager(config.state_dir, transaction):
            with pytest.raises(ValueError):
                publish_manager_update(home, instance, envelope)
            refused = worker(envelope)
            assert refused.returncode == 2 and not refused.stdout
            assert refused.stderr.strip() == "managed owner attachment refused"
            assert [item.read_bytes() for item in unchanged] == initial
            with _blocked_manager(core, transaction):
                with pytest.raises(ValueError, match="not blocked"):
                    publish_manager_update(home, instance, {**envelope, "core_revision": "f" * 64})
                kernel = ctypes.WinDLL("kernel32", use_last_error=True)
                kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
                kernel.CreateJobObjectW.restype = wintypes.HANDLE
                kernel.CloseHandle.argtypes = [wintypes.HANDLE]
                kernel.CloseHandle.restype = wintypes.BOOL
                job = kernel.CreateJobObjectW(
                    None, "Global\\serverfs-agent-bridge-job-v25-" + native_digest[:32]
                )
                assert job and ctypes.get_last_error() != 183
                try:
                    with pytest.raises(ValueError, match="Job remains"):
                        publish_manager_update(home, instance, envelope)
                    assert [item.read_bytes() for item in unchanged] == initial
                finally:
                    kernel.CloseHandle(job)
                with pytest.raises(ValueError, match="receipt changed"):
                    publish_manager_update(
                        home,
                        instance,
                        {
                            **envelope,
                            "receipt": {**receipt, "revision": "f" * 64},
                        },
                    )
                assert [item.read_bytes() for item in unchanged] == initial
                result = worker(envelope)
                assert result.returncode == 0, result.stderr
                assert json.loads(result.stdout) == {
                    "generation": transaction,
                    "aliases": ["added", "repo"],
                }
                updated = read_owner_state(home, bridge_id=instance, core_id=instance)
                assert updated.credential == prior_state.credential
                assert {entry.alias for entry in updated.prepared_scope} == {"added", "repo"}
                assert {"task.submit", "runtime.list"} <= updated.prepared_methods
                new_document = json.loads(path.read_bytes())
                assert new_document["qoder"] == {"enabled": True}
                assert "claude" not in new_document and "codex" not in new_document
                assert new_document["limits"] == {"max_active_tasks": 2}
                assert new_document["workdirs"][0]["agent_runtimes"] == ["qoder"]
                assert new_document["socket_path"] == document["socket_path"]
                assert database.read_bytes() == snapshot
                assert json.loads(gate.read_text())["phase"] == "blocked"
                assert json.loads((core / "activation.json").read_text())["phase"] == "blocked"
        return
    prepared = preflight()
    receipt = prepare_installed_owner_update(home, config.bridge_id, narrowed)
    assert set(receipt) == {
        "previous_generation",
        "generation",
        "revision",
        "binding_revision",
        "aliases",
    }
    assert len(receipt["binding_revision"]) == 64
    assert receipt["previous_generation"] == generation
    assert receipt["generation"] != generation
    assert receipt["aliases"] == []
    assert len(receipt["revision"]) == 64
    assert "ab" * 32 not in json.dumps(receipt)
    assert str(policy.host_path) not in json.dumps(receipt)
    assert prepare_installed_owner_update(home, config.bridge_id, narrowed) == receipt
    assert prepare_installed_owner_update(home, config.bridge_id, request) != receipt
    with leases.acquire_exclusive(lease_id):
        with pytest.raises(BridgeError, match="busy"):
            prepare_installed_owner_update(home, config.bridge_id, narrowed)
        observed = prepare_installed_owner_update(
            home, config.bridge_id, narrowed, observation_only=True
        )
        assert observed == receipt
    assert prepared.prepared_scope == ()
    assert prepared.prepared_methods == frozenset()
    assert prepared.credential == prior_state.credential
    assert prepared.retained_scope == prior_state.retained_scope
    assert prepared.prepared_generation == "f" * 32
    other = policy.host_path.parent / "other"
    other.mkdir()
    with pytest.raises(ValueError, match="scope expansion"):
        preflight_owner_update(
            home,
            config.bridge_id,
            request,
            {"workdirs": [{**narrowed["workdirs"][0], "host_path": str(other)}]},
            generation="e" * 32,
        )
    assert [item.read_bytes() for item in paths] == before
    assert database.read_bytes() == snapshot
    stopped = json.loads(gate.read_text())
    stopped.update(phase="stopped", transaction="b" * 32)
    gate.write_text(json.dumps(stopped))
    assert inspect_attachment(home, config.bridge_id, request, stopped=True) == generation
    assert prepare_installed_owner_update(home, config.bridge_id, narrowed, stopped=True) == receipt
    with pytest.raises(ValueError, match="owner activation"):
        inspect_attachment(home, config.bridge_id, request)
    with pytest.raises(ValueError, match="attachment changed"):
        inspect_attachment(home, config.bridge_id, request, staged=True)
    gate.write_bytes(before[1])
    with pytest.raises(ValueError, match="verified stop record"):
        inspect_attachment(home, config.bridge_id, request, stopped=True)
    with pytest.raises(ValueError, match="attachment changed"):
        inspect_attachment(home, config.bridge_id, request, staged=True)
    assert [item.read_bytes() for item in paths] == before
    with pytest.raises(ValueError, match="policy differs"):
        inspect_attachment(
            home,
            config.bridge_id,
            {
                **request,
                "runtimes": {"codex": {"enabled": True, "use_proxy": False}},
            },
        )
    with pytest.raises(ValueError, match="policy differs"):
        inspect_attachment(
            home,
            config.bridge_id,
            {
                "workdirs": [{**request["workdirs"][0], "read_only": False}],
            },
        )
    binding_path = core / "bridge-binding.json"
    binding_path.write_text(json.dumps({**binding, "secret_hex": "cd" * 32}))
    with pytest.raises(ValueError, match="binding differs"):
        prepare_installed_owner_update(home, config.bridge_id, narrowed)
    with pytest.raises(ValueError, match="binding differs"):
        inspect_attachment(home, config.bridge_id, request)
    binding_path.write_text(json.dumps(binding))
    if publish:
        from serverfs_agent_bridge.windows_managed_attachment import (
            _capture_owner_update,
            publish_blocked_owner_update,
            publish_installed_owner_update,
        )

        if publish == "receipt":
            with _blocked_manager(config.state_dir, receipt["generation"]):
                kwargs = {
                    "transaction": receipt["generation"],
                    "require_stopped": lambda: None,
                }
                original = [item.read_bytes() for item in paths if item != gate]
                with pytest.raises(ValueError, match="receipt changed"):
                    publish_installed_owner_update(
                        home,
                        config.bridge_id,
                        narrowed,
                        expected_receipt={**receipt, "binding_revision": "f" * 64},
                        **kwargs,
                    )
                assert [item.read_bytes() for item in paths if item != gate] == original
                applied = publish_installed_owner_update(
                    home,
                    config.bridge_id,
                    narrowed,
                    expected_receipt=receipt,
                    **kwargs,
                )
                assert applied.prepared_generation == receipt["generation"]
                assert applied.prepared_scope == ()
                assert applied.credential == prior_state.credential
                assert database.read_bytes() == snapshot
                assert json.loads(gate.read_text())["phase"] == "blocked"
            return

        expected = _capture_owner_update(
            home, config.bridge_id, request, narrowed, generation="f" * 32
        )
        untouched = [item for item in paths if item != gate]
        original = [item.read_bytes() for item in untouched]
        checks = []

        def stopped_proof():
            # Fixture-only stand-in for the independently verified native Job drain.
            checks.append(True)

        kwargs = dict(
            generation="f" * 32,
            transaction="f" * 32,
            expected=expected,
            require_stopped=stopped_proof,
        )

        def apply(**overrides):
            return publish_blocked_owner_update(
                home, config.bridge_id, request, narrowed, **{**kwargs, **overrides}
            )

        with _blocked_manager(config.state_dir, "f" * 32):
            with pytest.raises(ValueError, match="not blocked"):
                apply(transaction="e" * 32)
            with leases.acquire_exclusive(lease_id):
                with pytest.raises(BridgeError, match="busy"):
                    apply()
            guards.create(
                lease_id=lease_id,
                task_id="fixture",
                runtime="codex",
                workdir_alias="repo",
                correlation_id=None,
            )
            with pytest.raises(ValueError, match="recovery guard"):
                apply()
            # Fixture cleanup only; publication never clears a guard.
            for item in (config.lock_dir / "active").iterdir():
                item.unlink()

            def not_stopped():
                raise ValueError("fixture owner still running")

            with pytest.raises(ValueError, match="still running"):
                apply(require_stopped=not_stopped)
            assert [item.read_bytes() for item in untouched] == original
            if publish == "partial":
                from serverfs_agent_bridge import managed_owner_state

                replace_record = managed_owner_state.replace_private_record

                def fail_grants(directory, name, **kwargs):
                    if name == "core-grants.json":
                        raise OSError("fixture replacement failed")
                    return replace_record(directory, name, **kwargs)

                monkeypatch.setattr(managed_owner_state, "replace_private_record", fail_grants)
                with pytest.raises(OSError, match="replacement failed"):
                    apply()
                assert json.loads(path.read_text())["managed_generation"] == "f" * 32
                assert json.loads(gate.read_text())["phase"] == "blocked"
                assert (home / INSTALLATION).read_bytes() == before[2]
                assert database.read_bytes() == snapshot
                assert json.loads(binding_path.read_text()) == binding
                for phase in ({}, {"staged": True}, {"stopped": True}):
                    with pytest.raises(ValueError):
                        inspect_attachment(home, config.bridge_id, narrowed, **phase)
                with pytest.raises(ValueError):
                    apply()
                return
            observed = apply()
            assert observed == prepared
            assert len(checks) >= 5
            assert json.loads((config.state_dir / "core-grants.json").read_text())["grants"] == []
            assert json.loads(binding_path.read_text())["workdirs"] == []
            assert json.loads(path.read_text())["managed_generation"] == "f" * 32
            assert json.loads(gate.read_text())["phase"] == "blocked"
            assert (home / INSTALLATION).read_bytes() == before[2]
            assert database.read_bytes() == snapshot
        return
    policy.host_path.rename(policy.host_path.with_name("old-repo"))
    policy.host_path.mkdir()
    with pytest.raises(ValueError, match="grants file is invalid"):  # native root changed
        inspect_attachment(home, config.bridge_id, request)


def test_owner_record_refuses_changed_candidate(tmp_path, monkeypatch):
    from serverfs_agent_bridge import managed_owner_state as owner

    home = tmp_path.resolve() / "owner"
    private_state.ensure_private_directory(
        home,
        mode=0o700,
        messages=private_state.DirectoryMessages("not directory", "not owner", "not private"),
    )
    name = "bridge.json"
    previous, document = {"generation": "old"}, {"generation": "new"}
    owner._create_json(home, name, previous)
    before = (home / name).read_bytes()
    create = owner._create_json

    def changed_candidate(directory, temporary, value):
        create(directory, temporary, {"generation": "wrong"})

    with monkeypatch.context() as patch:
        patch.setattr(owner, "_create_json", changed_candidate)
        with pytest.raises(ValueError, match="candidate changed"):
            owner.replace_private_record(home, name, previous=previous, document=document)
    assert (home / name).read_bytes() == before
    assert not list(home.glob(".owner-record-*"))
    owner.replace_private_record(home, name, previous=previous, document=document)
    assert owner._read(home, name) == document


@pytest.mark.parametrize(
    ("blocker", "exit_code"),
    [
        ("nonterminal-task", 6),
        ("pending-interaction", 6),
        ("unsettled-session", 7),
        ("unbound-history", 7),
    ],
)
def test_preview_worker_reports_only_fixed_task_state_refusals(
    monkeypatch, capsys, tmp_path, blocker, exit_code
):
    import io
    import sys

    from serverfs_agent_bridge import windows_managed_attachment as module
    from serverfs_agent_bridge.errors import ManagedTaskStateBlocked

    def refuse(*args, **kwargs):
        raise ManagedTaskStateBlocked(frozenset({blocker}), "private task content")

    monkeypatch.setattr(module, "prepare_installed_owner_update", refuse)
    root = tmp_path / "owner" / "services" / "bridge"
    for action, expected in (("--preview-update", exit_code), ("--prepare-update", 2)):
        monkeypatch.setattr(sys, "argv", ["worker", str(root), "owner", action])
        monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"{}")))
        assert module.main() == expected
        output = capsys.readouterr()
        assert output.out == ""
        assert "private task content" not in output.err
