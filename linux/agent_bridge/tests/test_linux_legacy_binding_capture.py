"""Published legacy binding layout: capture-only, no service operation."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import secrets
import subprocess
import sys
import zipfile
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from pathlib import Path

import pytest

from serverfs_agent_bridge.config import BridgeConfig
from serverfs_agent_bridge.linux_legacy_binding_capture import (
    LegacyLinuxCore,
    capture_legacy_linux_candidate,
)
from serverfs_agent_bridge.linux_v0250_provision import provision
from serverfs_agent_bridge.managed_reconciliation import ReconciliationError, capture_scope
from serverfs_agent_bridge.store import TaskStore
from test_core_retry_store import create
from test_linux_v0250_provision import _fixture, short_home  # noqa: F401

_RELEASE_HASH = "69b09f9eda1a9be5eb09004458e67a3573867f57850cc019f1c2580c760f00db"


def _provision(manifest, tmp_path):
    wheel = os.environ.get("SERVERFS_LEGACY_BRIDGE_WHEEL")
    if not wheel:
        return provision(manifest)
    wheel = Path(wheel).resolve(strict=True)
    assert hashlib.sha256(wheel.read_bytes()).hexdigest() == _RELEASE_HASH
    extracted = tmp_path / "released-bridge"
    with zipfile.ZipFile(wheel) as archive:
        archive.extractall(extracted)
    script = (
        "import json,sys; from pathlib import Path; "
        "sys.path.insert(0,sys.argv[1]); "
        "import serverfs_agent_bridge.linux_v0250_provision as old; "
        "assert Path(old.__file__).is_relative_to(Path(sys.argv[1])); "
        "old.provision(json.load(sys.stdin))"
    )
    result = subprocess.run(
        [sys.executable, "-B", "-c", script, str(extracted)],
        input=json.dumps(manifest),
        text=True,
        capture_output=True,
        env={**os.environ, "HOME": str(Path.home())},
        timeout=30,
    )
    assert result.returncode == 0, "released provisioner failed"
    return Path(manifest["root"])


@pytest.fixture(params=["single", "multi", "shared"])
def legacy(request, tmp_path, monkeypatch):
    native = request.param in {
        "native-shared",
        "native-shared-coordinated",
        "native-owned",
        "native-owned-coordinated",
        "native-owned-sparse",
    }
    if native and (
        not os.environ.get("SERVERFS_LEGACY_BRIDGE_WHEEL")
        or not os.environ.get("SERVERFS_LEGACY_INVENTORY_ACCEPTANCE_BASE")
    ):
        pytest.skip("explicit released wheel and disposable Docker base required")
    # The historical installer expects a trusted owner-private ancestry.
    # Use a private creation mask only for this fixture, never repair a real tree.
    previous_mask = os.umask(0o077)
    try:
        manifest, root, work, path = _fixture(tmp_path, monkeypatch)
    finally:
        os.umask(previous_mask)
    if request.param != "single":
        docs = tmp_path / "docs"
        docs.mkdir()
        config = json.loads(path.read_text())
        config["workdirs"].append(
            {
                **config["workdirs"][0],
                "alias": "Docs",
                "host_path": str(docs),
            }
        )
        path.write_text(json.dumps(config))
        if request.param in {
            "multi",
            "native-owned",
            "native-owned-coordinated",
            "native-owned-sparse",
        }:
            manifest["core"] = {
                "instance_id": "core-blue",
                "methods": ["bridge.ping", "task.get"],
                "workdirs": [
                    {"alias": "Repo", "host_path": str(work), "container_path": "/workdirs/01"},
                    {"alias": "Docs", "host_path": str(docs), "container_path": "/workdirs/03"},
                ],
            }
        else:
            manifest["cores"] = [
                manifest.pop("core"),
                {
                    "instance_id": "core-green",
                    "alias": "Docs",
                    "host_path": str(docs),
                    "container_path": "/workdirs/01",
                    "methods": ["bridge.ping", "runtime.list"],
                },
            ]
    if request.param in {"native-owned-coordinated", "native-owned-sparse"}:
        # No external daemon execution authority in this native coordinator slice.
        manifest["core"]["methods"] = ["bridge.ping"]
    if request.param == "native-shared-coordinated":
        # An explicit ping-only legacy ceiling permits native stop proof
        # without claiming external provider quiescence.
        for core in manifest["cores"]:
            core["methods"] = ["bridge.ping"]
    if native:
        suffix = secrets.token_hex(5)
        bridge = f"v28j-owner-{suffix}"
        root = root.with_name(bridge)
        manifest.update(root=str(root), bridge_id=bridge)
        config = json.loads(path.read_text())
        config.update(
            bridge_id=bridge,
            socket_path=str(root / "bridge/run/bridge.sock"),
            state_dir=str(root / "bridge/state"),
            lock_dir=str(root / "bridge/locks"),
        )
        path.write_text(json.dumps(config))
        for index, core in enumerate(manifest.get("cores", [manifest.get("core")])):
            core["instance_id"] = f"v28j-{index}-{suffix}"
    activate_shared = request.param == "native-shared-coordinated" and bool(
        os.environ.get("SERVERFS_MIGRATION_CANDIDATE_BRIDGE_PYTHON")
    )
    owner_toml = None
    if request.param == "native-owned-coordinated" or activate_shared:
        from serverfs_mcp.agent_lifecycle import render_request_from_config
        from serverfs_mcp.native_config import parse_managed_config

        from serverfs_agent_bridge.render_config import build_policy_document
        from serverfs_agent_bridge.sync_config import _merge_derived_policy

        # The historical deployment renderer emitted explicit limits and
        # executable/proxy settings. Reproduce its complete policy fields
        # from the fixture's independent TOML, not from its signed grants.
        all_mounts = tuple(
            (row["alias"], row["host_path"], row["container_path"])
            for core in manifest.get("cores", [manifest.get("core")])
            for row in core.get("workdirs", [core])
        )
        owner_toml = _legacy_owned_fixture_toml(all_mounts)
        request_doc = render_request_from_config(*parse_managed_config(owner_toml))
        raw = json.loads(path.read_bytes())
        path.write_text(json.dumps(_merge_derived_policy(raw, build_policy_document(request_doc))))
    previous_mask = os.umask(0o077)
    try:
        assert _provision(manifest, tmp_path) == root
    finally:
        os.umask(previous_mask)
    if activate_shared:
        (root / "serverfs.toml").write_bytes(owner_toml)
        (root / "serverfs.toml").chmod(0o600)
    cores = []
    for core in manifest.get("cores", [manifest.get("core")]):
        methods = frozenset(core["methods"])
        if "task.get" in methods:
            methods |= {"task.list"}
        cores.append(
            LegacyLinuxCore(
                core["instance_id"],
                tuple(
                    (r["alias"], Path(r["host_path"]), r["container_path"])
                    for r in core.get("workdirs", [core])
                ),
                methods,
            )
        )
    config = BridgeConfig.load(root / "config.json")
    return root, dict(
        bridge_id=manifest["bridge_id"],
        cores=tuple(cores),
        verified_old_scope=capture_scope(tuple(config.policies._by_alias.values())),
        generation="a" * 32,
    )


def _legacy_owned_fixture_toml(mounts):
    return (
        "[agent]\nenabled = true\n[agent.codex]\nenabled = true\n"
        + "".join(
            f"[[workdirs]]\nalias = '{alias}'\npath = '{path}'\n"
            "read_only = false\nagent_mode = 'workspace-write'\n"
            "agent_runtimes = ['codex']\n"
            for alias, path, _ in mounts
        )
    ).encode()


@pytest.mark.parametrize("legacy", ["native-owned-sparse"], indirect=True)
@pytest.mark.parametrize("rendered_fixture", [False, True])
def test_staged_owned_attachment_policy_preflight(legacy, tmp_path, rendered_fixture):
    """Diagnose the exact blocked attachment predicate without Docker/systemd."""
    from serverfs_mcp.agent_lifecycle import render_request_from_config
    from serverfs_mcp.native_config import parse_managed_config

    from serverfs_agent_bridge.linux_managed_attachment import _capture_attachment
    from serverfs_agent_bridge.render_config import build_policy_document
    from serverfs_agent_bridge.sync_config import _merge_derived_policy, _policy_matches

    root, args = legacy
    core = args["cores"][0]
    from serverfs_mcp.linux_legacy_migration import (
        LegacyMigrationError,
        require_legacy_owned_policy_match,
    )

    workdirs, settings = parse_managed_config(_legacy_owned_fixture_toml(core.mounts))
    request = render_request_from_config(workdirs, settings)
    raw = json.loads((root / "config.json").read_bytes())
    derived = build_policy_document(request)
    print(
        "LEGACY_POLICY_FIELD_MATCH",
        {key: raw.get(key) == derived.get(key) for key in derived},
        flush=True,
    )
    assert not _policy_matches(raw, request)
    with pytest.raises(LegacyMigrationError, match="legacy owner policy differs"):
        require_legacy_owned_policy_match(raw, workdirs, settings)
    # The v0.27 fixture was hand-written, unlike the deployment renderer.
    # Complete only this disposable input before producing the blocked candidate.
    if rendered_fixture:
        rendered = _merge_derived_policy(raw, derived)
        assert _policy_matches(rendered, request)
        require_legacy_owned_policy_match(rendered, workdirs, settings)
        assert (
            capture_scope(tuple(BridgeConfig.from_document(rendered).policies._by_alias.values()))
            == args["verified_old_scope"]
        )
        (root / "config.json").write_text(json.dumps(rendered))
    released = str(tmp_path / "released-bridge")
    result = subprocess.run(
        [sys.executable, "-B", "-c", _LEASE_SCRIPT, released],
        input=json.dumps(
            {
                "path": str(root / "bridge/locks"),
                "aliases": [entry.alias for entry in args["verified_old_scope"]],
                "shared": False,
            }
        ),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0
    stage = _assert_staged_migration(root, args, "owned")
    # Isolated copy of the sealed publication bytes, not a lifecycle
    # simulation. No native service or Docker objects exist in this test.
    import shutil

    for path in (stage / "prepared").rglob("*"):
        if path.is_file():
            target = root / path.relative_to(stage / "prepared")
            if target.exists():
                target.chmod(0o600)
            shutil.copy2(path, target)
    # Without the TOML request, all other installed identity/grant/root
    # checks still have to pass. This isolates the policy predicate.
    result = _capture_attachment(args["bridge_id"], core.core_id, None)
    if not rendered_fixture:
        with pytest.raises(ValueError, match="owner policy change requires coordinated activation"):
            _capture_attachment(args["bridge_id"], core.core_id, request)
        print("LEGACY_STAGED_ATTACHMENT_SPARSE_POLICY_REFUSED=PASS", flush=True)
        return
    assert _capture_attachment(args["bridge_id"], core.core_id, request)[-1] == result[-1]
    assert result[-1]["generation"] == args["generation"]
    assert result[-1]["slots"] == {alias: slot for alias, _, slot in core.mounts}
    print("LEGACY_STAGED_ATTACHMENT_EXACT_POLICY=PASS", flush=True)


@pytest.mark.parametrize("legacy", ["native-shared-coordinated"], indirect=True)
def test_staged_shared_owner_independent_policy(legacy, tmp_path, monkeypatch):
    """Check real staged authority without a wheel build or service start."""
    import shutil

    from serverfs_mcp.agent_lifecycle import render_request_from_config
    from serverfs_mcp.managed_activation import hold_activation
    from serverfs_mcp.native_config import parse_managed_config

    from serverfs_agent_bridge import linux_managed_owner_process, linux_managed_owner_update
    from serverfs_agent_bridge.linux_managed_shared_update import inspect_staged_shared_owner
    from serverfs_agent_bridge.render_config import build_policy_document
    from serverfs_agent_bridge.sync_config import _merge_derived_policy

    root, args = legacy
    generation = args["generation"]
    bridge_id = args["bridge_id"]
    owner_toml = _legacy_owned_fixture_toml(
        tuple(mount for core in args["cores"] for mount in core.mounts)
    )

    def request(raw):
        return render_request_from_config(*parse_managed_config(raw))

    owner_request = request(owner_toml)
    core_requests = {
        core.core_id: request(_legacy_owned_fixture_toml(core.mounts)) for core in args["cores"]
    }
    config = root / "config.json"
    rendered = _merge_derived_policy(
        json.loads(config.read_bytes()), build_policy_document(owner_request)
    )
    assert (
        capture_scope(tuple(BridgeConfig.from_document(rendered).policies._by_alias.values()))
        == args["verified_old_scope"]
    )
    config.write_text(json.dumps(rendered))
    result = subprocess.run(
        [sys.executable, "-B", "-c", _LEASE_SCRIPT, str(tmp_path / "released-bridge")],
        input=json.dumps(
            {
                "path": str(root / "bridge/locks"),
                "aliases": [entry.alias for entry in args["verified_old_scope"]],
                "shared": True,
            }
        ),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0
    stage = _assert_staged_migration(root, args, "shared")
    # Select exact prepared bytes only in the disposable private tree.
    # Native stop/inhibition is the sole simulated boundary here.
    for path in (stage / "prepared").rglob("*"):
        if path.is_file():
            target = root / path.relative_to(stage / "prepared")
            if target.exists():
                target.chmod(0o600)
            shutil.copy2(path, target)

    def inactive(observed):
        assert observed == bridge_id

    def service(observed, action, *, require_disabled=False):
        assert observed == bridge_id and action is None and require_disabled

    monkeypatch.setattr(linux_managed_owner_process, "require_inactive_owner", inactive)
    monkeypatch.setattr(linux_managed_owner_update, "_service_action", service)
    kwargs = {
        "owner_request": owner_request,
        "core_requests": core_requests,
        "generation": generation,
        "transaction": generation,
    }
    with hold_activation(root / "bridge/state"):
        before = _snapshot(root)
        alias = args["cores"][0].mounts[0][0]
        marker = f"alias = '{alias}'".encode()
        assert owner_toml.count(marker) == 1
        changed = request(owner_toml.replace(marker, b"alias = 'fixture-mismatch'", 1))
        with pytest.raises(ValueError, match="independent policy differs"):
            inspect_staged_shared_owner(bridge_id, **{**kwargs, "owner_request": changed})
        assert _snapshot(root) == before
        receipt = inspect_staged_shared_owner(bridge_id, **kwargs)
        assert receipt["generation"] == generation
        assert receipt["cores"] == {
            core.core_id: {alias: slot for alias, _, slot in core.mounts} for core in args["cores"]
        }
        assert _snapshot(root) == before
    print("LEGACY_STAGED_SHARED_INDEPENDENT_POLICY=PASS", flush=True)


def _snapshot(root):
    return {
        str(p.relative_to(root)): p.read_bytes()
        for p in root.rglob("*")
        if p.is_file() and not p.is_symlink() and not p.name.endswith(("-wal", "-shm"))
    }


def _live_snapshot(root):
    return {
        name: raw
        for name, raw in _snapshot(root).items()
        if not name.startswith("legacy-v027-migration/")
    }


def _assert_staged_migration(root, args, mode):
    from serverfs_agent_bridge.linux_legacy_migration_stage import stage_legacy_linux_migration
    from serverfs_agent_bridge.managed_owner_gate import owner_admission

    before = _live_snapshot(root)
    candidate = capture_legacy_linux_candidate(root, **args)
    stage = stage_legacy_linux_migration(root, mode=mode, **args)
    assert _live_snapshot(root) == before
    backup, prepared = stage / "backup", stage / "prepared"
    names = {"config.json", "bridge/state/core-grants.json"} | {
        f"core-bindings/{core}/core-bridge-binding.json" for core, _ in candidate.bindings
    }
    assert _snapshot(backup) == {name: before[name] for name in names}
    assert json.loads((prepared / "config.json").read_text()) == {
        **json.loads(before["config.json"]),
        "managed_generation": args["generation"],
    }
    assert json.loads((prepared / "bridge/state/core-grants.json").read_text()) == (
        candidate.grants.document
    )
    for core, binding in candidate.bindings:
        path = prepared / "core-bindings" / core / "core-bridge-binding.json"
        assert json.loads(path.read_text()) == binding
        assert path.stat().st_mode & 0o777 == 0o400
    with pytest.raises(ValueError, match="not authorized"):
        owner_admission(prepared / "bridge/state", args["generation"])
    unchanged = _snapshot(root)
    with pytest.raises(FileExistsError):
        stage_legacy_linux_migration(root, mode=mode, **args)
    assert _snapshot(root) == unchanged
    return stage


def test_capture_released_layout_and_preserve_every_credential(legacy):
    root, args = legacy
    before = _snapshot(root)
    candidate = capture_legacy_linux_candidate(root, **args)
    assert _snapshot(root) == before
    for core, binding in candidate.bindings:
        old = json.loads(before[f"core-bindings/{core}/core-bridge-binding.json"])
        assert binding["schema_version"] == 3
        assert binding["generation"] == args["generation"]
        assert all(
            binding[k] == old[k]
            for k in (
                "core_id",
                "instance_id",
                "bridge_id",
                "key_id",
                "secret_hex",
                "socket_path",
            )
        )
        assert old["secret_hex"] not in repr(candidate)
        assert {r["workdir_path"] for r in binding["workdirs"]} == {
            target for c in args["cores"] if c.core_id == core for _, _, target in c.mounts
        }
    assert len(candidate.grants.grants) == len(args["cores"])


@pytest.mark.parametrize(
    "change",
    [
        "foreign-binding",
        "wrong-slot",
        "wrong-source",
        "methods",
        "secret",
        "mode",
        "link",
        "managed-marker",
        "active-task",
        "changed-root",
        "extra-file",
        "unsafe-ancestor",
    ],
)
def test_capture_refuses_without_repair(legacy, change):
    root, args = legacy
    args = copy.copy(args)
    first = args["cores"][0]
    path = root / "core-bindings" / first.core_id / "core-bridge-binding.json"
    if change == "foreign-binding":
        (path.parent.parent / "foreign").mkdir(mode=0o700)
    elif change == "wrong-slot":
        alias, source, _ = first.mounts[0]
        args["cores"] = (
            replace(first, mounts=((alias, source, "/workdirs/16"), *first.mounts[1:])),
            *args["cores"][1:],
        )
    elif change == "wrong-source":
        alias, source, target = first.mounts[0]
        args["cores"] = (
            replace(first, mounts=((alias, source.parent, target), *first.mounts[1:])),
            *args["cores"][1:],
        )
    elif change == "methods":
        args["cores"] = (replace(first, methods=frozenset({"bridge.ping"})), *args["cores"][1:])
    elif change == "secret":
        doc = json.loads(path.read_text())
        path.chmod(0o600)
        doc["secret_hex"] = "ff" * 32
        path.write_text(json.dumps(doc))
        path.chmod(0o400)
    elif change == "mode":
        path.chmod(0o644)
    elif change == "link":
        real = path.with_name("real.json")
        path.rename(real)
        path.symlink_to(real)
    elif change == "managed-marker":
        (root / "bridge/state/activation.json").touch(mode=0o600)
    elif change == "active-task":
        create(TaskStore(root / "bridge/state"), "agt_legacy_active", core=first.core_id)
    elif change == "changed-root":
        source = first.mounts[0][1]
        source.rename(source.with_name("old-root"))
        source.mkdir(mode=0o700)
    elif change == "unsafe-ancestor":
        (root / "bridge").chmod(0o770)
    else:
        path.with_name("unexpected").touch()
    before = _snapshot(root)
    with pytest.raises(ReconciliationError):
        capture_legacy_linux_candidate(root, **args)
    assert _snapshot(root) == before


# Produce history with the exact old store implementation when a release wheel
# is selected. This is synthetic terminal task history, not a provider run.
_HISTORY_SCRIPT = """
import json, sys
from pathlib import Path
if sys.argv[1]:
    sys.path.insert(0, sys.argv[1])
from serverfs_agent_bridge import store as old_store
from serverfs_agent_bridge.submission_identity import (
    CoreExecutionIdentity, measure_root_identity,
)
if sys.argv[1]:
    assert Path(old_store.__file__).is_relative_to(Path(sys.argv[1]))
payload = json.load(sys.stdin)
store = old_store.TaskStore(Path(payload["state"]))
for index, row in enumerate(payload["rows"]):
    core, alias, path, kind = row
    identity = CoreExecutionIdentity(measure_root_identity(Path(path)), "c" * 64)
    if kind == "owner-only":
        core, identity = None, None
    task = "agt_history_" + str(index)
    store.create_task(
        task_id=task, runtime="fake", workdir_alias=alias, workdir_slot=1,
        relative_cwd="", profile="review", continue_from_task_id=None,
        owner_core_id=core, core_execution=identity,
        request_fingerprint="d" * 64,
    )
    if kind != "active":
        store.transition_task(task, "interrupted")
"""


@pytest.mark.parametrize(
    "case",
    [
        "empty",
        "owner-only",
        "partial",
        "complete",
        "replaced-root",
        "active",
        "foreign",
    ],
)
def test_history_only_binding_capture(legacy, tmp_path, case):
    root, args = legacy
    args = {**args, "verified_old_scope": None}
    rows = [
        [core.core_id, alias, str(source), "terminal"]
        for core in args["cores"]
        for alias, source, _ in core.mounts
    ]
    all_rows = list(rows)
    if case == "empty":
        rows = []
    elif case == "owner-only":
        rows = [[*row[:3], "owner-only"] for row in rows]
    elif case == "partial":
        rows = rows[:-1]
    elif case == "active":
        rows = [[*rows[0][:3], "active"], *rows[1:]]
    elif case == "foreign":
        rows.append(["foreign-core", *rows[0][1:]])
    if rows:
        proc = subprocess.run(
            [
                sys.executable,
                "-B",
                "-c",
                _HISTORY_SCRIPT,
                str(tmp_path / "released-bridge")
                if os.environ.get("SERVERFS_LEGACY_BRIDGE_WHEEL")
                else "",
            ],
            input=json.dumps({"state": str(root / "bridge/state"), "rows": rows}),
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert proc.returncode == 0, "legacy history fixture failed"
    if case == "replaced-root":
        path = Path(all_rows[0][2])
        path.rename(path.with_name("prior-root"))
        path.mkdir(mode=0o700)
    before = _snapshot(root)
    if case == "complete":
        result = capture_legacy_linux_candidate(root, **args)
        assert len(result.grants.scope) == len({row[1] for row in all_rows})
        assert len(result.bindings) == len(args["cores"])
    else:
        expected = (
            "ROOT_EVIDENCE_REQUIRED"
            if case in {"empty", "owner-only", "partial"}
            else "NOT_VERIFIED"
        )
        with pytest.raises(ReconciliationError, match=expected):
            capture_legacy_linux_candidate(root, **args)
    assert _snapshot(root) == before


_LEASE_SCRIPT = """
import json, os, sys
from pathlib import Path
if sys.argv[1]:
    sys.path.insert(0, sys.argv[1])
from serverfs_agent_bridge import leases
from serverfs_agent_bridge.recovery import ActiveGuardManager
from serverfs_agent_bridge.lease_identity import alias_lease_id
if sys.argv[1]:
    assert Path(leases.__file__).is_relative_to(Path(sys.argv[1]))
doc = json.load(sys.stdin)
path = Path(doc["path"])
gid = os.getgid() if doc["shared"] else None
leases.LeaseManager(path, shared_gid=gid,
                    lease_ids=tuple(alias_lease_id(a) for a in doc["aliases"]))
ActiveGuardManager(path, shared_gid=gid)
"""


@pytest.mark.parametrize(
    "case",
    [
        "idle",
        "held",
        "guard",
        "missing",
        "replace-lease",
        "replace-active",
        "mode",
    ],
)
def test_legacy_native_lease_inventory(legacy, tmp_path, case):
    from serverfs_agent_bridge.lease_identity import alias_lease_id, lock_artifact_name
    from serverfs_agent_bridge.leases import hold_existing_owner_leases

    root, args = legacy
    candidate = capture_legacy_linux_candidate(root, **args)
    aliases = tuple(entry.alias for entry in candidate.grants.scope)
    locks = root / "bridge/locks"
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            _LEASE_SCRIPT,
            str(tmp_path / "released-bridge")
            if os.environ.get("SERVERFS_LEGACY_BRIDGE_WHEEL")
            else "",
        ],
        input=json.dumps({"path": str(locks), "aliases": aliases, "shared": True}),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, "legacy native lease initialization failed"
    lease = locks / lock_artifact_name(alias_lease_id(aliases[0]))
    active = locks / "active"
    if case == "guard":
        (active / "unresolved.json").touch(mode=0o600)
    elif case == "missing":
        lease.unlink()
    elif case == "mode":
        lease.chmod(0o666)
    before = _snapshot(root)
    if case == "held":
        holder = subprocess.Popen(
            [
                sys.executable,
                "-B",
                "-c",
                "import fcntl,sys; f=open(sys.argv[1],'rb'); "
                "fcntl.flock(f,fcntl.LOCK_EX); print('READY',flush=True); sys.stdin.read()",
                str(lease),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        try:
            assert holder.stdout.readline().strip() == "READY"
            with pytest.raises(ValueError, match="writer lease remains held"):
                with hold_existing_owner_leases(locks, aliases):
                    pytest.fail("busy lease accepted")
        finally:
            holder.communicate(timeout=10)
        assert holder.returncode == 0
    elif case in {"guard", "missing", "mode"}:
        with pytest.raises(ValueError):
            with hold_existing_owner_leases(locks, aliases):
                pytest.fail("unsafe lease inventory accepted")
    elif case == "idle":
        with hold_existing_owner_leases(locks, aliases):
            assert capture_legacy_linux_candidate(root, **args) == candidate
    else:
        target = lease if case == "replace-lease" else active
        moved = target.with_name("saved-" + target.name)
        mode = target.stat().st_mode & 0o777
        try:
            with pytest.raises(ValueError, match="(lease identity|recovery inventory) changed"):
                with hold_existing_owner_leases(locks, aliases):
                    target.rename(moved)
                    if case == "replace-lease":
                        target.touch(mode=mode)
                        target.chmod(mode)
                    else:
                        target.mkdir(mode=mode)
                        target.chmod(mode)
                    # Same names at the validation boundary; keep the old inode
                    # outside the inventory, then restore the fixture in finally.
                    moved.rename(locks.parent / moved.name)
        finally:
            saved = locks.parent / moved.name
            if saved.exists():
                if target.is_dir():
                    target.rmdir()
                else:
                    target.unlink()
                saved.rename(target)
        assert target.exists()
    assert _snapshot(root) == before


@contextmanager
def _stopped_released_owner(root, args, released, *, keep_running=False):
    """Keep a native stop witness live through the read-only migration capture."""
    import asyncio
    import shutil
    import time

    from serverfs_mcp.core_bridge_client_v2 import CoreBridgeClientV2, CoreBridgeUnavailable

    from serverfs_agent_bridge.linux_managed_owner_process import (
        OwnerProcessError,
        _capture,
        require_owner_stopped,
    )

    systemctl, systemd_run = shutil.which("systemctl"), shutil.which("systemd-run")
    assert systemctl and systemd_run, "native systemd user manager required"
    unit = "serverfs-v28-legacy-fixture-" + secrets.token_hex(12) + ".service"
    environment = {
        **os.environ,
        "XDG_RUNTIME_DIR": os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"),
    }

    def ctl(*command):
        return subprocess.run(
            [systemctl, "--user", *command],
            capture_output=True,
            text=True,
            timeout=30,
            env=environment,
        )

    assert ctl("show", unit, "--property=LoadState", "--value").stdout.strip() == "not-found"
    socket = root / "bridge/run/bridge.sock"
    clients = []
    for core in args["cores"]:
        binding = json.loads(
            (root / "core-bindings" / core.core_id / "core-bridge-binding.json").read_text()
        )
        entries = (
            binding["workdirs"]
            if binding["schema_version"] == 2
            else [
                {
                    "alias": binding["workdir_alias"],
                    "policy_revision": binding["policy_revision"],
                }
            ]
        )
        clients.extend(
            CoreBridgeClientV2(
                socket,
                bridge_id=args["bridge_id"],
                core_id=core.core_id,
                key_id=binding["key_id"],
                secret=bytes.fromhex(binding["secret_hex"]),
                workdir_alias=entry["alias"],
                policy_revision=entry["policy_revision"],
                timeout_seconds=2,
            )
            for entry in entries
        )
    assert not socket.exists() and not socket.is_symlink()
    script = (
        "import sys; from pathlib import Path; "
        "sys.path.insert(0,sys.argv.pop(1)); "
        "from serverfs_agent_bridge import main; "
        "assert Path(main.__file__).is_relative_to(Path(sys.path[0])); main.main()"
    )
    result = subprocess.run(
        [
            systemd_run,
            "--user",
            "--unit",
            unit,
            "--property=Type=exec",
            "--property=KillMode=control-group",
            "--property=SendSIGKILL=yes",
            "--property=Delegate=no",
            "--property=Restart=no",
            "--setenv=HOME=" + str(Path.home()),
            "--setenv=PYTHONDONTWRITEBYTECODE=1",
            os.environ.get("SERVERFS_LEGACY_FIXTURE_PYTHON", sys.executable),
            "-B",
            "-c",
            script,
            released,
            "--config",
            str(root / "config.json"),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        env=environment,
    )
    assert result.returncode == 0, "released owner fixture start refused"
    try:
        deadline = time.monotonic() + 15
        for client in clients:
            while True:
                try:
                    assert asyncio.run(client.call("bridge.ping", {})) == {"status": "ok"}
                    break
                except CoreBridgeUnavailable:
                    assert time.monotonic() < deadline, "released owner readiness unavailable"
                    time.sleep(0.1)
        mode = "OWNED" if len(args["cores"]) == 1 else "SHARED"
        print(f"LEGACY_NATIVE_{mode}_RELEASED_SIGNED_READY=PASS", flush=True)
        if keep_running:
            yield unit, ctl
            return
        with _capture(unit) as evidence:
            with pytest.raises(OwnerProcessError):
                require_owner_stopped(evidence)
            assert ctl("stop", unit).returncode == 0

            def verify():
                require_owner_stopped(evidence)
                assert not socket.exists() and not socket.is_symlink()

            verify()
            yield verify, evidence
    finally:
        # A stopped transient unit may already have been collected by systemd.
        # Never treat a failed stop as success unless native state proves absence.
        result = ctl("stop", unit)
        if result.returncode != 0:
            assert ctl("show", unit, "--property=LoadState", "--value").stdout.strip() == (
                "not-found"
            )
        assert ctl("show", unit, "--property=MainPID", "--value").stdout.strip() == "0"
        assert ctl("show", unit, "--property=ActiveState", "--value").stdout.strip() == "inactive"
        assert not socket.exists() and not socket.is_symlink()


@pytest.mark.parametrize("legacy", ["multi", "shared"], indirect=True)
def test_stage_legacy_migration_private_artifacts(legacy, tmp_path):
    root, args = legacy
    aliases = tuple(entry.alias for entry in args["verified_old_scope"])
    released = (
        str(tmp_path / "released-bridge") if os.environ.get("SERVERFS_LEGACY_BRIDGE_WHEEL") else ""
    )
    result = subprocess.run(
        [sys.executable, "-B", "-c", _LEASE_SCRIPT, released],
        input=json.dumps({"path": str(root / "bridge/locks"), "aliases": aliases, "shared": True}),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0
    mode = "owned" if len(args["cores"]) == 1 else "shared"
    from serverfs_agent_bridge.linux_legacy_migration_stage import stage_legacy_linux_migration

    before = _snapshot(root)
    with pytest.raises(ReconciliationError, match="ROOT_EVIDENCE_REQUIRED"):
        stage_legacy_linux_migration(root, mode=mode, **{**args, "verified_old_scope": None})
    assert _snapshot(root) == before
    assert not (root / "legacy-v027-migration").exists()
    _assert_staged_migration(root, args, mode)


@pytest.mark.parametrize(
    ("legacy", "interrupt"),
    [("multi", "write"), ("multi", "proof"), ("shared", None)],
    indirect=["legacy"],
)
def test_publish_blocked_legacy_migration(legacy, tmp_path, monkeypatch, interrupt):
    """Exercise the real publication primitive; native stop is covered separately."""
    from types import SimpleNamespace

    from serverfs_mcp.managed_activation import hold_activation

    from serverfs_agent_bridge import linux_legacy_migration_stage as migration
    from serverfs_agent_bridge.managed_owner_gate import owner_admission

    root, args = legacy
    mode = "owned" if len(args["cores"]) == 1 else "shared"
    aliases = tuple(entry.alias for entry in args["verified_old_scope"])
    released = (
        str(tmp_path / "released-bridge") if os.environ.get("SERVERFS_LEGACY_BRIDGE_WHEEL") else ""
    )
    result = subprocess.run(
        [sys.executable, "-B", "-c", _LEASE_SCRIPT, released],
        input=json.dumps({"path": str(root / "bridge/locks"), "aliases": aliases, "shared": True}),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0
    stage = _assert_staged_migration(root, args, mode)
    prepared = _snapshot(stage / "prepared")
    backup = _snapshot(stage / "backup")
    before = _live_snapshot(root)
    evidence = SimpleNamespace(unit=migration.owner_unit_name(args["bridge_id"]))
    # Only the process witness is simulated. The manager lock, writer leases,
    # private-file reads, atomic writes, task checks and journal are real.
    calls = []
    monkeypatch.setattr(migration, "require_owner_stopped", lambda observed: calls.append(observed))
    kwargs = dict(args, mode=mode, evidence=evidence, verify_inhibited=lambda: None)
    state = root / "bridge/state"
    with pytest.raises((ValueError, FileNotFoundError)):
        migration.publish_blocked_legacy_linux_migration(root, **kwargs)
    assert _live_snapshot(root) == before
    with hold_activation(state):
        locked = _live_snapshot(root)
        # An altered staged grant must not cause the first live replacement.
        path = stage / "prepared/bridge/state/core-grants.json"
        original = path.read_bytes()
        doc = json.loads(original)
        doc["grants"][0]["methods"] = ["bridge.ping"]
        path.write_text(json.dumps(doc))
        with pytest.raises(ValueError, match="prepared artifacts differ"):
            migration.publish_blocked_legacy_linux_migration(root, **kwargs)
        assert _live_snapshot(root) == locked
        path.write_bytes(original)
        if interrupt:
            if interrupt == "proof":
                # Lose stop proof at the first durable prefix.
                def verify_inhibited():
                    if json.loads((root / "config.json").read_bytes()).get("managed_generation"):
                        raise ValueError("native stop proof lost")

                with pytest.raises(ValueError, match="native stop proof lost"):
                    migration.publish_blocked_legacy_linux_migration(
                        root, **{**kwargs, "verify_inhibited": verify_inhibited}
                    )
            else:
                publish = migration._replace_artifact

                def fail_after_first(*args):
                    publish(*args)
                    raise OSError("injected durable config interruption")

                with monkeypatch.context() as patch:
                    patch.setattr(migration, "_replace_artifact", fail_after_first)
                    with pytest.raises(OSError, match="injected durable config interruption"):
                        migration.publish_blocked_legacy_linux_migration(root, **kwargs)
            assert _live_snapshot(root) == {**locked, "config.json": prepared["config.json"]}
            assert not (state / "activation.json").exists()
            interrupted = _snapshot(root)
            with pytest.raises(ReconciliationError):
                migration.publish_blocked_legacy_linux_migration(root, **kwargs)
            assert _snapshot(root) == interrupted
            print("LEGACY_PUBLICATION_INTERRUPTED_CONFIG_FENCE=PASS", flush=True)
        else:
            migration.publish_blocked_legacy_linux_migration(root, **kwargs)
            assert _live_snapshot(root) == {**locked, **prepared}
            assert _snapshot(stage / "backup") == backup
            with pytest.raises(ValueError, match="not authorized"):
                owner_admission(state, args["generation"])
            published = _snapshot(root)
            with pytest.raises(ReconciliationError):
                migration.publish_blocked_legacy_linux_migration(root, **kwargs)
            assert _snapshot(root) == published
            print("LEGACY_SHARED_BLOCKED_PUBLICATION=PASS", flush=True)
    assert calls and all(item is evidence for item in calls)
    assert _snapshot(stage / "backup") == backup
    assert _snapshot(stage / "prepared") == prepared


@pytest.mark.parametrize("legacy", ["multi"], indirect=True)
def test_blocked_publication_never_overwrites_racing_new_record(legacy, tmp_path, monkeypatch):
    """A create-only owner record cannot replace a file created after preflight."""
    from types import SimpleNamespace

    from serverfs_mcp.managed_activation import hold_activation

    from serverfs_agent_bridge import linux_legacy_migration_stage as migration

    root, args = legacy
    mode = "owned" if len(args["cores"]) == 1 else "shared"
    aliases = tuple(entry.alias for entry in args["verified_old_scope"])
    released = (
        str(tmp_path / "released-bridge") if os.environ.get("SERVERFS_LEGACY_BRIDGE_WHEEL") else ""
    )
    result = subprocess.run(
        [sys.executable, "-B", "-c", _LEASE_SCRIPT, released],
        input=json.dumps({"path": str(root / "bridge/locks"), "aliases": aliases, "shared": True}),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0
    stage = _assert_staged_migration(root, args, mode)
    prepared = _snapshot(stage / "prepared")
    before = _live_snapshot(root)
    evidence = SimpleNamespace(unit=migration.owner_unit_name(args["bridge_id"]))
    monkeypatch.setattr(migration, "require_owner_stopped", lambda _evidence: None)
    original_link = migration.os.link
    raced = b"unexpected concurrent owner record"

    def race_link(src, dst, *, src_dir_fd=None, dst_dir_fd=None, follow_symlinks=True):
        if dst == "owner-installation.json":
            fd = os.open(
                dst,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o400,
                dir_fd=dst_dir_fd,
            )
            try:
                os.write(fd, raced)
            finally:
                os.close(fd)
        return original_link(
            src,
            dst,
            src_dir_fd=src_dir_fd,
            dst_dir_fd=dst_dir_fd,
            follow_symlinks=follow_symlinks,
        )

    monkeypatch.setattr(migration.os, "link", race_link)
    with hold_activation(root / "bridge/state"):
        with pytest.raises(FileExistsError):
            migration.publish_blocked_legacy_linux_migration(
                root,
                **{
                    **args,
                    "mode": mode,
                    "evidence": evidence,
                    "verify_inhibited": lambda: None,
                },
            )

    assert (root / "owner-installation.json").read_bytes() == raced
    assert (root / "config.json").read_bytes() == prepared["config.json"]
    assert json.loads((root / "bridge/state/activation.json").read_text())["phase"] == "blocked"
    assert (root / "bridge/state/core-grants.json").read_bytes() == before[
        "bridge/state/core-grants.json"
    ]
    assert not (root / "owner-scope.json").exists()
    assert all(
        (root / f"core-bindings/{core}/core-bridge-binding.json").read_bytes()
        == before[f"core-bindings/{core}/core-bridge-binding.json"]
        for core in (item.core_id for item in args["cores"])
    )
    print("LEGACY_CREATE_ONLY_RACE_REFUSED=PASS", flush=True)


@pytest.mark.parametrize("legacy", ["multi"], indirect=True)
def test_released_config_first_startup_fence(legacy, tmp_path):
    """Prove actual old/new startup refusal at each candidate publication prefix."""
    import shutil

    if not os.environ.get("SERVERFS_LEGACY_BRIDGE_WHEEL"):
        pytest.skip("explicit released Bridge wheel required")
    root, args = legacy
    released = tmp_path / "released-bridge"
    current = Path(__file__).resolve().parents[1] / "src"
    state = root / "bridge/state"
    socket = root / "bridge/run/bridge.sock"
    core = args["cores"][0]
    original = _snapshot(root)
    aliases = tuple(entry.alias for entry in args["verified_old_scope"])
    result = subprocess.run(
        [sys.executable, "-B", "-c", _LEASE_SCRIPT, str(released)],
        input=json.dumps({"path": str(root / "bridge/locks"), "aliases": aliases, "shared": True}),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0
    stage = _assert_staged_migration(root, args, "owned")
    prepared = stage / "prepared"
    environment = {
        **os.environ,
        "HOME": str(Path.home()),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    script = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv.pop(1))
from serverfs_agent_bridge import main
assert Path(main.__file__).is_relative_to(Path(sys.path[0]))
main.main()
"""

    def run_refused(source, expected):
        before = _snapshot(root)
        result = subprocess.run(
            [
                sys.executable,
                "-B",
                "-c",
                script,
                str(source),
                "--config",
                str(root / "config.json"),
            ],
            cwd=tmp_path,
            env=environment,
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert result.returncode != 0, "partial generation unexpectedly started"
        assert expected in result.stderr, "unexpected startup refusal"
        assert not socket.exists() and not socket.is_symlink()
        assert _snapshot(root) == before

    def publish(relative):
        # Fixture only: mirror the proposed single-file publication boundary
        # using the actual prepared bytes and exact private modes.
        target = root / relative
        temporary = target.with_name(".fixture-next-" + secrets.token_hex(8))
        shutil.copyfile(prepared / relative, temporary)
        temporary.chmod((prepared / relative).stat().st_mode & 0o777)
        with temporary.open("rb") as stream:
            os.fsync(stream.fileno())
        os.replace(temporary, target)
        fd = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    # Positive control: the actual released parser accepts the unchanged
    # old configuration and grants, using its own code rather than ours.
    check = """
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from serverfs_agent_bridge import config, core_grants_private
assert Path(config.__file__).is_relative_to(Path(sys.argv[1]))
assert Path(core_grants_private.__file__).is_relative_to(Path(sys.argv[1]))
root = Path(sys.argv[2])
cfg = config.BridgeConfig.load(root / "config.json")
assert core_grants_private._parse_grants(
    json.loads((root / "bridge/state/core-grants.json").read_text()),
    cfg.bridge_id, cfg.policies,
)
"""
    result = subprocess.run(
        [sys.executable, "-B", "-c", check, str(released), str(root)],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, "old parser positive control failed"
    assert not (state / "activation.json").exists()
    publish("config.json")
    assert (state / "core-grants.json").read_bytes() == original["bridge/state/core-grants.json"]
    assert not (state / "activation.json").exists()
    run_refused(released, "managed_generation")
    run_refused(current, "owner activation is not authorized")
    print("LEGACY_CONFIG_FIRST_BOTH_RUNTIMES_REFUSE=PASS", flush=True)

    for relative in (
        "bridge/state/activation.json",
        "owner-installation.json",
        "owner-scope.json",
        "bridge/state/core-grants.json",
        f"core-bindings/{core.core_id}/core-bridge-binding.json",
    ):
        publish(relative)
        run_refused(released, "managed_generation")
        run_refused(current, "owner activation is not authorized")
    assert _snapshot(stage / "backup") == {
        name: original[name]
        for name in (
            "config.json",
            "bridge/state/core-grants.json",
            f"core-bindings/{core.core_id}/core-bridge-binding.json",
        )
    }
    print("LEGACY_ALL_BLOCKED_PUBLICATION_PREFIXES_REFUSE=PASS", flush=True)

    # A reselected old config must also fail under the current journal and
    # the old runtime must refuse its now-incompatible schema-3 grant file.
    temporary = root / ".fixture-old-config"
    shutil.copyfile(stage / "backup/config.json", temporary)
    temporary.chmod(0o600)
    os.replace(temporary, root / "config.json")
    run_refused(current, "managed owner requires a generation")
    # The old parser might initialize its SQLite store before rejecting
    # grants, so check the actual released parser without running providers.
    reject = check.replace(
        "assert core_grants_private._parse_grants(",
        "core_grants_private._parse_grants(",
    )
    result = subprocess.run(
        [sys.executable, "-B", "-c", reject, str(released), str(root)],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode != 0
    assert "Bridge Core grants file is invalid or not private" in result.stderr
    assert not socket.exists() and not socket.is_symlink()
    print("LEGACY_RESELECTED_CONFIG_GENERATION_REFUSAL=PASS", flush=True)


def _serverfs_container_ids(docker, *, running_only=False):
    """Scope host-wide assertions to ServerFS, not concurrent unrelated projects."""
    columns = (
        '{{.ID}}|{{.Label "com.docker.compose.project"}}|'
        '{{.Label "io.github.ntlx.serverfs.installation"}}|'
        '{{.Label "io.github.ntlx.serverfs.test-fixture"}}|{{.Image}}'
    )
    rows = docker("ps", *(() if running_only else ("-a",)), "--no-trunc", "--format", columns)
    result = set()
    for row in rows.splitlines():
        identifier, project, installation, fixture, image = row.split("|")
        if (
            project == "serverfs"
            or project.startswith(("serverfs-", "serverfs_"))
            or installation
            or fixture
            or image.startswith(("serverfs-mcp:", "serverfs-v28-"))
        ):
            result.add(identifier)
    return result


def test_serverfs_container_baseline_ignores_unrelated_compose_activity():
    rows = (
        "a|serverfs-demo|||local-image\n"
        "b|other|managed||local-image\n"
        "c|||fixture|sha256:123\n"
        "d||||serverfs-mcp:old\n"
        "e|vote|||vote-app\n"
        "f|another|||postgres:17\n"
    )
    assert _serverfs_container_ids(lambda *args: rows) == {"a", "b", "c", "d"}


@pytest.mark.parametrize(
    "legacy",
    ["native-shared", "native-owned", "native-owned-coordinated", "native-shared-coordinated"],
    indirect=True,
)
def test_native_legacy_shared_inventory_and_candidate(legacy, tmp_path, monkeypatch):
    """Join real stopped Docker inventory to released state and blocked Owned publication."""
    from serverfs_mcp.instance_operator import LinuxOperator
    from serverfs_mcp.linux_legacy_bridge_inventory import (
        capture_stopped_legacy_docker_attachments,
        require_legacy_docker_attachments_inhibited,
    )
    from serverfs_mcp.workdirs import DISABLED_SENTINEL

    from serverfs_agent_bridge.leases import hold_existing_owner_leases

    root, args = legacy
    bridge = args["bridge_id"]
    expected = {core.core_id: core for core in args["cores"]}
    assert len(expected) in {1, 2}
    owned = len(expected) == 1
    docker = LinuxOperator._docker
    base = os.environ["SERVERFS_LEGACY_INVENTORY_ACCEPTANCE_BASE"]
    image_id = json.loads(docker("image", "inspect", base))[0]["Id"]
    empty = tmp_path / "empty"
    empty.mkdir(mode=0o700)
    (empty / DISABLED_SENTINEL).touch()
    before = set(docker("ps", "-aq", "--no-trunc").splitlines())
    protected_before = _serverfs_container_ids(docker)
    running = _serverfs_container_ids(docker, running_only=True)
    created = []
    networks = []
    worker = os.environ.get("SERVERFS_LEGACY_MIGRATION_WORKER") == "1"
    join_core_stage = all(core.methods == {"bridge.ping"} for core in expected.values())
    mode = "owned" if owned else "shared"
    publish_selectors = join_core_stage and worker
    combined = os.environ.get("SERVERFS_MIGRATION_DUAL_CONNECTOR") == "1"
    assert not combined or (publish_selectors and not owned)
    connector_core = next(iter(expected)) if combined else None
    policy_dirs = {}
    candidate_tag = f"serverfs-v28-worker-fixture:{secrets.token_hex(8)}"
    cf_tag = candidate_tag.replace("worker-fixture", "cf-fixture")
    candidate_image = None
    cf_image = None
    if publish_selectors:
        assert not docker("image", "ls", "-q", candidate_tag)

    def inventory():
        return capture_stopped_legacy_docker_attachments(bridge)

    def candidate_from_native(entries):
        # Method ceilings come from the independent original provisioning
        # request, never from Docker labels or the retained grant itself.
        return capture_legacy_linux_candidate(
            root,
            bridge_id=bridge,
            cores=tuple(
                LegacyLinuxCore(entry.core_id, entry.mounts, expected[entry.core_id].methods)
                for entry in entries
            ),
            verified_old_scope=None,
            generation=args["generation"],
        )

    try:
        if publish_selectors:
            import shutil

            import serverfs_mcp

            # The Worker runner has already compared this installed package
            # with its candidate wheel. Use the same bytes in a disposable
            # image, keeping the frozen local base and disabling build networking.
            context = tmp_path / "candidate-image"
            context.mkdir()
            package = Path(serverfs_mcp.__file__).resolve().parent
            shutil.copytree(
                package,
                context / "serverfs_mcp",
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
            )
            (context / "Dockerfile").write_text(
                f"FROM {base}\n"
                "COPY serverfs_mcp/ /app/.venv/lib/python3.12/site-packages/serverfs_mcp/\n"
            )
            if combined:
                # Dummy providers validate the exact private file/argument
                # contract without contacting a real control plane.
                for name, contents in (
                    (
                        "cloudflared",
                        "assert sys.argv[1:5] == "
                        "['tunnel','--no-autoupdate','run','--token-file']\n"
                        "assert Path(sys.argv[5]).read_bytes()\n",
                    ),
                    (
                        "tunnel-client",
                        "if sys.argv[1] == 'health': sys.exit(0)\n"
                        "assert sys.argv[1] == 'run'\n"
                        "assert Path('/run/secrets/openai-control-plane-key').read_bytes()\n"
                        "assert Path('/run/secrets/serverfs-core-bearer').read_bytes()"
                        ".startswith(b'Bearer ')\n"
                        "assert 'url=http://serverfs-mcp:8000/mcp' in sys.argv\n",
                    ),
                ):
                    stub = context / name
                    stub.write_text(
                        "#!/app/.venv/bin/python\nimport sys,time\nfrom pathlib import Path\n"
                        + contents
                        + "while True: time.sleep(1)\n"
                    )
                    stub.chmod(0o755)
                with (context / "Dockerfile").open("a") as stream:
                    stream.write(
                        "COPY cloudflared /usr/local/bin/cloudflared\n"
                        "COPY tunnel-client /usr/bin/tunnel-client\n"
                        f"USER {os.getuid()}:{os.getgid()}\n"
                    )
            docker(
                "build",
                "--pull=false",
                "--network=none",
                "-t",
                candidate_tag,
                str(context),
                timeout=120,
            )
            candidate_image = json.loads(docker("image", "inspect", candidate_tag))[0]["Id"]
            assert candidate_image != image_id
            hashes = {
                p.relative_to(package).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in package.rglob("*")
                if p.is_file() and p.suffix != ".pyc"
            }
            probe = (
                "import hashlib,json,importlib.util; from pathlib import Path; "
                "p=Path(importlib.util.find_spec('serverfs_mcp').origin).parent; "
                "print(json.dumps({f.relative_to(p).as_posix():"
                "hashlib.sha256(f.read_bytes()).hexdigest() "
                "for f in p.rglob('*') if f.is_file() and f.suffix != '.pyc'}))"
            )
            assert (
                json.loads(
                    docker(
                        "run",
                        "--rm",
                        "--pull=never",
                        "--network=none",
                        "--entrypoint",
                        "python",
                        candidate_image,
                        "-B",
                        "-c",
                        probe,
                    )
                )
                == hashes
            )
            print("LEGACY_CANDIDATE_IMAGE_PACKAGE_BYTES=PASS", flush=True)
            if combined:
                assert not docker("image", "ls", "-q", cf_tag)
                context_cf = tmp_path / "cf-image"
                context_cf.mkdir()
                (context_cf / "Dockerfile").write_text(
                    f'FROM {candidate_image}\nENTRYPOINT ["cloudflared"]\n'
                )
                docker(
                    "build",
                    "--pull=false",
                    "--network=none",
                    "-t",
                    cf_tag,
                    str(context_cf),
                    timeout=120,
                )
                cf_image = json.loads(docker("image", "inspect", cf_tag))[0]["Id"]
        for core in expected.values():
            project = f"serverfs-{core.core_id}"
            assert not docker(
                "ps", "-aq", "--filter", f"label=com.docker.compose.project={project}"
            )
            network = "none"
            dual = core.core_id == connector_core
            if publish_selectors:
                layout = (
                    {
                        "serverfs_internal": True,
                        "serverfs_file_ingress": True,
                        "serverfs_http_ingress": False,
                        "tunnel_egress": False,
                    }
                    if dual
                    else {"default": False}
                )
                network = project + "_" + next(iter(layout))
                assert not docker(
                    "network", "ls", "-q", "--filter", f"label=com.docker.compose.project={project}"
                )
                for key, internal in layout.items():
                    network_id = docker(
                        "network",
                        "create",
                        "--driver",
                        "bridge",
                        "--opt",
                        "com.docker.network.bridge.enable_ip_masquerade=false",
                        *(("--internal",) if internal else ()),
                        "--label",
                        f"com.docker.compose.project={project}",
                        "--label",
                        f"com.docker.compose.network={key}",
                        f"{project}_{key}",
                    ).strip()
                    networks.append(network_id)
            command = [
                "create",
                "--pull=never",
                "--restart=no",
                f"--network={network}",
                "--read-only",
                "--cap-drop=ALL",
                "--security-opt=no-new-privileges:true",
                "--tmpfs",
                "/tmp",
                "--name",
                core.core_id,
                "--user",
                f"{os.getuid()}:{os.getgid()}",
                "--label",
                "com.docker.compose.service=serverfs-mcp",
                "--label",
                f"com.docker.compose.project={project}",
            ]
            env = {
                "SERVERFS_HTTP_API_KEY": secrets.token_hex(24),
                "SERVERFS_HTTP_ALLOWED_HOSTS": "127.0.0.1:8000",
                "SERVERFS_AGENT_BRIDGE_ENABLED": "true",
                "SERVERFS_AGENT_BRIDGE_SOCKET": "/run/serverfs-agent-bridge/bridge.sock",
                "SERVERFS_AGENT_LOCK_DIR": "/run/serverfs-agent-locks",
                "SERVERFS_LINUX_BRIDGE_ID": bridge,
                "SERVERFS_LINUX_INSTANCE_ID": core.core_id,
                "SERVERFS_LINUX_V25_BRIDGE_BINDING_FILE": (
                    "/run/serverfs-core-bridge-binding/core-bridge-binding.json"
                ),
            }
            if join_core_stage:
                import socket

                # Record an exact legacy loopback port contract while keeping
                # the disposable container on the isolated "none" network.
                with socket.socket() as reservation:
                    reservation.bind(("127.0.0.1", 0))
                    port = reservation.getsockname()[1]
                command.extend(("--publish", f"127.0.0.1:{port}:8000"))
                env["SERVERFS_HTTP_ALLOWED_HOSTS"] = f"127.0.0.1:{port}"
                if dual:
                    env["SERVERFS_HTTP_ALLOWED_HOSTS"] += ",serverfs-mcp:8000,fixture.invalid"
                directory = (
                    Path.home() / ".config/serverfs/instances" / core.core_id
                    if publish_selectors
                    else tmp_path / "core-policies" / core.core_id
                )
                previous_mask = os.umask(0o077)
                try:
                    directory.mkdir(parents=True, mode=0o700)
                finally:
                    os.umask(previous_mask)
                directory.parent.chmod(0o700)
                policy = directory / "serverfs.toml"
                policy.write_text(
                    "[agent]\nenabled = true\n[agent.codex]\nenabled = true\n"
                    + "".join(
                        f"[[workdirs]]\nalias = '{alias}'\npath = '{path}'\n"
                        "read_only = false\nagent_mode = 'workspace-write'\n"
                        "agent_runtimes = ['codex']\n"
                        for alias, path, _ in core.mounts
                    )
                )
                policy.chmod(0o600)
                policy_dirs[core.core_id] = directory
            mounts = {target: (alias, path) for alias, path, target in core.mounts}
            for slot in range(1, 17):
                target = f"/workdirs/{slot:02d}"
                alias, path = mounts.get(target, ("", empty))
                if alias:
                    prefix = f"WORKDIR_{slot:02d}_"
                    env.update(
                        {
                            prefix + "ALIAS": alias,
                            prefix + "READ_ONLY": "false",
                            prefix + "AGENT_MODE": "workspace-write",
                            prefix + "AGENT_RUNTIMES": "codex",
                        }
                    )
                access = "" if alias else ",readonly"
                command.extend(("--mount", f"type=bind,src={path},dst={target}{access}"))
            for path, target in (
                (root / "bridge/run", "/run/serverfs-agent-bridge"),
                (root / "bridge/locks", "/run/serverfs-agent-locks"),
                (root / "core-bindings" / core.core_id, "/run/serverfs-core-bridge-binding"),
            ):
                command.extend(("--mount", f"type=bind,src={path},dst={target},readonly"))
            for key, value in env.items():
                command.extend(("--env", f"{key}={value}"))
            identifier = docker(*command, image_id, "python", "-m", "serverfs_mcp")
            assert identifier not in before
            created.append(identifier)
            if dual:
                for key in ("serverfs_file_ingress", "serverfs_http_ingress"):
                    docker("network", "connect", f"{project}_{key}", identifier)
            record = json.loads(docker("container", "inspect", identifier))[0]
            assert record["Config"]["Labels"]["com.docker.compose.project"] == project
            # No provider or external network. Only the joined stage fixture
            # records a random loopback port. Stop only the disposable Core.
            docker("start", identifier)
            if json.loads(docker("container", "inspect", identifier))[0]["State"]["Running"]:
                docker("stop", "--time", "2", identifier)
            if dual:
                from serverfs_mcp.linux_managed_connector import (
                    COMMAND,
                    OPENAI_ENVIRONMENT,
                    TOKEN_TARGET,
                    installed_connectors,
                )

                credentials = tmp_path / "old-connector-credentials"
                credentials.mkdir(mode=0o700)
                values = {
                    "cloudflare.token": secrets.token_hex(24).encode(),
                    "openai-control-plane.key": secrets.token_hex(24).encode(),
                    "openai-core-bearer.key": f"Bearer {env['SERVERFS_HTTP_API_KEY']}".encode(),
                }
                for name, raw in values.items():
                    (credentials / name).write_bytes(raw)
                    (credentials / name).chmod(0o600)
                common = [
                    "create",
                    "--pull=never",
                    "--restart=no",
                    "--network=" + network,
                    "--read-only",
                    "--cap-drop=ALL",
                    "--security-opt=no-new-privileges:true",
                    "--label",
                    f"com.docker.compose.project={project}",
                ]
                cf = docker(
                    *common,
                    "--label",
                    "com.docker.compose.service=cloudflared",
                    "--user",
                    f"{os.getuid()}:{os.getgid()}",
                    "--mount",
                    f"type=bind,src={credentials / 'cloudflare.token'},dst={TOKEN_TARGET},readonly",
                    cf_image,
                    *COMMAND,
                )
                created.append(cf)
                docker("network", "connect", f"{project}_tunnel_egress", cf)
                tunnel_id = "tunnel_" + secrets.token_hex(16)
                connector = installed_connectors(
                    {
                        "SERVERFS_OPENAI_IMAGE_ID": candidate_image,
                        "SERVERFS_OPENAI_TUNNEL_ID": tunnel_id,
                    },
                    credentials,
                )["openai-tunnel"]
                overlay = {
                    **OPENAI_ENVIRONMENT,
                    "CONTROL_PLANE_API_KEY": "",
                    "CONTROL_PLANE_TUNNEL_ID": tunnel_id,
                    "MCP_SERVER_URL": "",
                    "HEALTH_LISTEN_ADDR": "127.0.0.1:8080",
                    "SERVERFS_OPENAI_TUNNEL_USE_PROXY": "__serverfs_unset__",
                    **{f"SERVERFS_PROXY_{k}": "" for k in ("HOST", "PORT", "USERNAME", "PASSWORD")},
                }
                launcher = (
                    Path(__file__).resolve().parents[2] / "deployment/tunnel/tunnel-launcher.sh"
                )
                doc = tmp_path / "legacy-oa.json"
                doc.write_text(
                    json.dumps(
                        {
                            "services": {
                                "openai-tunnel": {
                                    "image": candidate_image,
                                    "entrypoint": ["/bin/sh", "/opt/serverfs/tunnel-launcher.sh"],
                                    "command": list(connector.command[1:]),
                                    "restart": "no",
                                    "environment": overlay,
                                    "read_only": True,
                                    "cap_drop": ["ALL"],
                                    "security_opt": ["no-new-privileges:true"],
                                    "volumes": [
                                        f"{launcher}:/opt/serverfs/tunnel-launcher.sh:ro",
                                        *(
                                            f"{credentials / name}:{target}:ro"
                                            for name, target in connector.mounts
                                        ),
                                    ],
                                    "networks": ["serverfs_internal", "tunnel_egress"],
                                }
                            },
                            "networks": {
                                key: {"external": True, "name": f"{project}_{key}"}
                                for key in ("serverfs_internal", "tunnel_egress")
                            },
                        }
                    )
                )
                docker(
                    "compose",
                    "-p",
                    project,
                    "-f",
                    str(doc),
                    "up",
                    "-d",
                    "--no-deps",
                    "--no-build",
                    "--pull",
                    "never",
                    "openai-tunnel",
                )
                oa = docker(
                    "ps",
                    "-aq",
                    "--no-trunc",
                    "--filter",
                    f"label=com.docker.compose.project={project}",
                    "--filter",
                    "label=com.docker.compose.service=openai-tunnel",
                ).strip()
                assert oa and "\n" not in oa
                created.append(oa)
                docker("start", cf)
                for service, peer in (("cloudflared", cf), ("openai-tunnel", oa)):
                    state = json.loads(docker("inspect", peer))[0]["State"]
                    assert state["Running"], (
                        f"dummy {service} not running; exit={state['ExitCode']}"
                    )
                    docker("stop", "-t", "2", peer)
                print("LEGACY_SHARED_DUAL_CONNECTOR_STOPPED=PASS", flush=True)
            if core.core_id == next(iter(expected)) and not owned:
                first = inventory()
                assert [entry.core_id for entry in first] == [core.core_id]
                before_refusal = _snapshot(root)
                with pytest.raises(ReconciliationError, match="OWNER_AUTH_REQUIRED"):
                    candidate_from_native(first)
                assert _snapshot(root) == before_refusal
                print("LEGACY_NATIVE_MISSING_ATTACHMENT_REFUSED=PASS", flush=True)

        attached = inventory()
        require_legacy_docker_attachments_inhibited(bridge, attached)
        assert {entry.core_id: entry.mounts for entry in attached} == {
            core.core_id: core.mounts for core in expected.values()
        }
        before_refusal = _snapshot(root)
        with pytest.raises(ReconciliationError, match="ROOT_EVIDENCE_REQUIRED"):
            candidate_from_native(attached)
        assert _snapshot(root) == before_refusal
        print("LEGACY_NATIVE_MISSING_ROOT_HISTORY_REFUSED=PASS", flush=True)

        # Reuse the published Store and lease-manager fixture helpers. History
        # is intentionally synthetic, not claimed to be real provider history.
        released = str(tmp_path / "released-bridge")
        rows = [
            [entry.core_id, alias, str(path), "terminal"]
            for entry in attached
            for alias, path, _ in entry.mounts
        ]
        aliases = tuple(sorted({row[1] for row in rows}))
        locks = root / "bridge/locks"
        scripts = [(_HISTORY_SCRIPT, {"state": str(root / "bridge/state"), "rows": rows})]
        if not owned:
            scripts.append(
                (_LEASE_SCRIPT, {"path": str(locks), "aliases": aliases, "shared": True})
            )
        for script, payload in scripts:
            result = subprocess.run(
                [sys.executable, "-B", "-c", script, released],
                input=json.dumps(payload),
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert result.returncode == 0, "released history/lease fixture failed"
        coordinated = join_core_stage
        if coordinated:
            from serverfs_mcp.linux_legacy_migration import coordinate_legacy_bridge_publication

            from serverfs_agent_bridge import (
                linux_legacy_migration_stage as migration,
            )
            from serverfs_agent_bridge import (
                linux_managed_owner_process,
                linux_managed_owner_update,
            )
            from serverfs_agent_bridge.managed_owner_gate import owner_admission

            app = Path.home() / ".local/share/serverfs-agent-bridge/instances" / bridge
            previous_mask = os.umask(0o077)
            try:
                app.mkdir(parents=True, mode=0o700)
            finally:
                os.umask(previous_mask)
            with _stopped_released_owner(root, args, released, keep_running=True) as (unit, ctl):

                def action(identifier, operation, *, require_disabled):
                    assert identifier == bridge and operation in {None, "stop"}
                    assert require_disabled
                    # The disposable transient unit is not enabled at boot.
                    state = ctl("show", unit, "--property=LoadState", "--value").stdout.strip()
                    if state != "not-found":
                        restart = ctl("show", unit, "--property=Restart", "--value")
                        assert restart.stdout.strip() == "no"
                    if operation == "stop":
                        assert ctl("stop", unit).returncode == 0

                monkeypatch.setattr(linux_managed_owner_update, "_service_action", action)
                monkeypatch.setattr(
                    linux_managed_owner_process,
                    "capture_running_owner",
                    lambda _: linux_managed_owner_process._capture(unit),
                )
                monkeypatch.setattr(migration, "owner_unit_name", lambda _: unit)
                if os.environ.get("SERVERFS_LEGACY_MIGRATION_WORKER") == "1":
                    import io
                    from contextlib import redirect_stdout

                    from serverfs_mcp.cli import main
                    from serverfs_mcp.linux_legacy_migration import require_migration_worker

                    require_migration_worker()
                    argv = [
                        "migrate-v0270",
                        "--instance",
                        bridge,
                        "--bridge-mode",
                        mode,
                        "--publish-core-selectors",
                        "--bridge-image-id",
                        candidate_image,
                    ]
                    with redirect_stdout(io.StringIO()) as output:
                        assert main([*argv, "--core-method", "invalid:bridge.ping"]) != 0
                        assert not (root / "legacy-v027-migration").exists()
                    valid_argv = [
                        *argv,
                        *(
                            value
                            for core in expected.values()
                            for method in sorted(core.methods)
                            for value in ("--core-method", f"{core.core_id}:{method}")
                        ),
                    ]
                    # Refuse unexpected target artifacts before stopping the
                    # authenticated legacy Owner or publishing any generation.
                    extra = next(iter(policy_dirs.values())) / "unexpected"
                    extra.touch()
                    try:
                        with redirect_stdout(io.StringIO()):
                            assert main(valid_argv) != 0
                        assert not (root / "legacy-v027-migration").exists()
                        assert (
                            ctl("show", unit, "--property=ActiveState", "--value").stdout.strip()
                            == "active"
                        )
                    finally:
                        extra.unlink()
                    print("LEGACY_CORE_DIR_CONFLICT_REFUSED_BEFORE_STOP=PASS", flush=True)
                    with redirect_stdout(io.StringIO()) as output:
                        assert main(valid_argv) == 0
                    result = json.loads(output.getvalue())
                    args["generation"] = result["generation"]
                    assert len(bytes.fromhex(args["generation"])) == 16
                    print("LEGACY_INSTALLED_WORKER_ENTRY=PASS", flush=True)
                else:
                    result = coordinate_legacy_bridge_publication(
                        bridge,
                        mode=mode,
                        methods_by_core={c.core_id: c.methods for c in expected.values()},
                        verified_old_scope=None,
                        generation=args["generation"],
                        core_policy_directories=policy_dirs,
                    )
                assert result == {
                    "bridge_id": bridge,
                    "generation": args["generation"],
                    "phase": "blocked",
                }
                stage = root / "legacy-v027-migration"
                if join_core_stage:
                    from serverfs_mcp.managed_activation import read_record, require_activation

                    for core in expected.values():
                        prepared = stage / "prepared/core-bindings" / core.core_id
                        gate = read_record(prepared)
                        payload = json.loads((prepared / "core.json").read_bytes())
                        assert gate.phase == "blocked" and gate.transaction == args["generation"]
                        assert {
                            (slot["policy"]["alias"], f"/workdirs/{slot['slot']:02d}")
                            for slot in payload["slots"]
                        } == {(alias, target) for alias, _, target in core.mounts}
                        assert (prepared / "serverfs.toml").read_bytes() == (
                            policy_dirs[core.core_id] / "serverfs.toml"
                        ).read_bytes()
                        if publish_selectors:
                            operator = LinuxOperator(core.core_id)
                            assert operator.image == candidate_image
                            assert operator.bridge_id == bridge
                            assert read_record(policy_dirs[core.core_id] / "derived") == gate
                            assert {
                                (slot.alias, f"/workdirs/{slot.slot:02d}")
                                for slot in operator._previous(None)
                            } == {(alias, target) for alias, _, target in core.mounts}
                            with pytest.raises(ValueError, match="not authorized"):
                                require_activation(
                                    policy_dirs[core.core_id] / "derived", gate.revision
                                )
                            print("LEGACY_NATIVE_WORKER_CORE_SELECTOR_BLOCKED=PASS", flush=True)
                            assert operator.bridge_mode == mode
                            if not owned:
                                # The Shared activation path is not admitted by the
                                # Owned restart transaction. Preserve both stopped
                                # legacy objects and the original per-Core grants.
                                print("LEGACY_SHARED_CORE_SELECTOR_BLOCKED=PASS", flush=True)
                                continue
                            # The old Compose container is still independently
                            # owned. The managed operator must not adopt it.
                            from serverfs_mcp.managed_operator import OperatorRefusal

                            with pytest.raises(OperatorRefusal):
                                operator._container()
                            assert not json.loads(docker("container", "inspect", created[0]))[0][
                                "State"
                            ]["Running"]
                            print("LEGACY_OLD_CONTAINER_NOT_ADOPTED=PASS", flush=True)

                            # Run the exact candidate image against the actual
                            # migrated projection and private mounts. No port
                            # or network, no admission override, and no old
                            # container replacement in this refusal probe.
                            from serverfs_mcp.linux_managed_core import (
                                OwnedCoreIdentity,
                                plan_owned_core,
                            )

                            plan = plan_owned_core(
                                operator._capture(),
                                operator._previous(None),
                                owner=OwnedCoreIdentity(core.core_id, bridge, args["generation"]),
                            )
                            assert plan.revision == gate.revision
                            service = operator._compose_document(plan)["services"]["serverfs-mcp"]
                            command = [
                                "create",
                                "--pull=never",
                                "--network=none",
                                "--restart=no",
                                "--label",
                                f"io.github.ntlx.serverfs.test-fixture={bridge}",
                                "--read-only",
                                "--cap-drop=ALL",
                                "--security-opt=no-new-privileges:true",
                                "--tmpfs",
                                "/tmp",
                                "--user",
                                operator.user,
                            ]
                            for mount in service["volumes"]:
                                access = ",readonly" if mount["read_only"] else ""
                                source = mount["source"].replace("$$", "$")
                                command.extend(
                                    (
                                        "--mount",
                                        f"type=bind,src={source},dst={mount['target']}{access}",
                                    )
                                )
                            for key, value in service["environment"].items():
                                if key == "SERVERFS_HTTP_API_KEY":
                                    value = operator.deployment[key]
                                command.extend(("--env", f"{key}={value}"))
                            probe_id = docker(*command, candidate_image, *service["command"])
                            assert probe_id not in before and probe_id not in created
                            created.append(probe_id)
                            docker("start", probe_id)
                            assert int(docker("wait", probe_id, timeout=20)) == 2
                            probe = json.loads(docker("container", "inspect", probe_id))[0]
                            assert probe["Image"] == candidate_image
                            assert not probe["State"]["Running"]
                            assert read_record(operator.derived) == gate
                            logs = subprocess.run(
                                ["docker", "--host", "unix:///run/docker.sock", "logs", probe_id],
                                env={
                                    k: os.environ[k]
                                    for k in ("PATH", "HOME", "USER")
                                    if k in os.environ
                                },
                                capture_output=True,
                                text=True,
                                timeout=20,
                                check=True,
                            )
                            assert (
                                "managed Core generation is not authorized"
                                in logs.stdout + logs.stderr
                            )
                            docker("rm", probe_id)
                            created.remove(probe_id)
                            print("LEGACY_CANDIDATE_CORE_RUNTIME_BLOCKED=PASS", flush=True)
                        else:
                            assert not (policy_dirs[core.core_id] / ".env").exists()
                        with pytest.raises(ValueError, match="not authorized"):
                            require_activation(prepared, gate.revision)
                    print("LEGACY_NATIVE_JOINED_CORE_STAGE=PASS", flush=True)
                assert all(
                    (root / name).read_bytes() == raw
                    for name, raw in _snapshot(stage / "prepared").items()
                    if Path(name).name
                    not in {"core.json", "serverfs.toml", "activation.lock", "activation.json"}
                    or name == "bridge/state/activation.json"
                )
                with pytest.raises(ValueError, match="not authorized"):
                    owner_admission(root / "bridge/state", args["generation"])
                require_legacy_docker_attachments_inhibited(bridge, attached)
                print("LEGACY_NATIVE_COORDINATOR_BLOCKED=PASS", flush=True)
                if not owned:
                    from serverfs_agent_bridge.managed_shared_owner_state import (
                        read_shared_owner_state,
                    )

                    shared = read_shared_owner_state(root, bridge_id=bridge)
                    assert {grant.core_id: grant.methods for grant in shared.credentials} == {
                        core.core_id: core.methods for core in expected.values()
                    }
                    assert shared.prepared_generation == args["generation"]
                    assert len(shared.prepared_attachments) == 2
                    assert all(
                        not json.loads(docker("inspect", identifier))[0]["State"]["Running"]
                        for identifier in created
                    )
                    print("LEGACY_NATIVE_SHARED_TWO_CORE_PUBLICATION_BLOCKED=PASS", flush=True)
                    if publish_selectors and os.environ.get(
                        "SERVERFS_MIGRATION_CANDIDATE_BRIDGE_PYTHON"
                    ):
                        _activate_migrated_shared_fixture(
                            root,
                            bridge,
                            expected,
                            attached,
                            created,
                            networks,
                            before,
                            ctl,
                            protected_before=protected_before,
                        )
                if (
                    owned
                    and publish_selectors
                    and os.environ.get("SERVERFS_MIGRATION_CANDIDATE_BRIDGE_PYTHON")
                ):
                    _activate_migrated_owned_fixture(
                        root, operator, plan, attached, created, networks, before, ctl
                    )
            return
        with ExitStack() as stack:
            if owned:
                proof, evidence = stack.enter_context(_stopped_released_owner(root, args, released))
                proof()
            else:
                proof = None
            protected = _snapshot(root)
            with hold_existing_owner_leases(locks, aliases):
                assert inventory() == attached
                candidate = candidate_from_native(attached)
                assert inventory() == attached
                assert candidate_from_native(attached) == candidate
                assert len(candidate.grants.grants) == len(expected)
                assert {g.core_id: g.methods for g in candidate.grants.grants} == {
                    core.core_id: core.methods for core in expected.values()
                }
                for core_id, binding in candidate.bindings:
                    old = json.loads(protected[f"core-bindings/{core_id}/core-bridge-binding.json"])
                    assert binding["schema_version"] == 3
                    assert binding["generation"] == args["generation"]
                    for key in ("core_id", "instance_id", "bridge_id", "key_id", "secret_hex"):
                        assert binding[key] == old[key]
                    assert old["secret_hex"] not in repr(candidate)
                    assert {row["workdir_path"] for row in binding["workdirs"]} == {
                        target for _, _, target in expected[core_id].mounts
                    }
                assert _snapshot(root) == protected
                if proof is not None:
                    proof()
                    print("LEGACY_NATIVE_OWNED_STOP_AND_CANDIDATE=PASS", flush=True)
            if proof is not None:
                from serverfs_mcp.managed_activation import hold_activation

                from serverfs_agent_bridge import linux_legacy_migration_stage as migration
                from serverfs_agent_bridge.managed_owner_gate import owner_admission

                stage = _assert_staged_migration(
                    root, {**args, "verified_old_scope": None}, "owned"
                )
                proof()
                assert inventory() == attached
                print("LEGACY_NATIVE_OWNED_BLOCKED_STAGE=PASS", flush=True)
                # Map only the installed-unit name to the random disposable
                # transient fixture. The actual pidfd/cgroup proof is unchanged.
                monkeypatch.setattr(migration, "owner_unit_name", lambda _: evidence.unit)

                def verify_inhibited():
                    proof()
                    require_legacy_docker_attachments_inhibited(bridge, attached)

                with hold_activation(root / "bridge/state"):
                    protected = _live_snapshot(root)
                    migration.publish_blocked_legacy_linux_migration(
                        root,
                        **{**args, "verified_old_scope": None},
                        mode="owned",
                        evidence=evidence,
                        verify_inhibited=verify_inhibited,
                    )
                    assert _live_snapshot(root) == {**protected, **_snapshot(stage / "prepared")}
                    with pytest.raises(ValueError, match="not authorized"):
                        owner_admission(root / "bridge/state", args["generation"])
                    protected = _live_snapshot(root)
                proof()
                assert inventory() == attached
                print("LEGACY_NATIVE_OWNED_BLOCKED_PUBLICATION=PASS", flush=True)
        assert _live_snapshot(root) == protected
        print("LEGACY_NATIVE_HISTORY_LEASE_BOUND_CANDIDATE=PASS", flush=True)
    finally:
        for identifier in reversed(created):
            docker("rm", "-f", identifier)
        for identifier in reversed(networks):
            docker("network", "rm", identifier)
        if combined and docker("image", "ls", "-q", cf_tag).strip():
            docker("image", "rm", cf_tag)
        if publish_selectors and docker("image", "ls", "-q", candidate_tag).strip():
            docker("image", "rm", candidate_tag)
        remaining = set(docker("ps", "-aq", "--no-trunc").splitlines())
        assert not remaining.intersection(created)
        assert _serverfs_container_ids(docker) == protected_before
        assert _serverfs_container_ids(docker, running_only=True) == running
        assert json.loads(docker("image", "inspect", base))[0]["Id"] == image_id
        print("LEGACY_NATIVE_JOINED_FIXTURE_CLEANUP=PASS", flush=True)


def _activate_migrated_shared_fixture(
    root, bridge, expected, attached, created, networks, before, ctl, *, protected_before
):
    """Real migrated Shared initial admission through the installed worker CLI."""
    import shutil

    from serverfs_mcp import instance_operator, linux_shared_owner_operator
    from serverfs_mcp.managed_activation import ActivationRecord, hold_activation, read_record
    from serverfs_mcp.managed_http_probe import verify_owned_core
    from serverfs_mcp.managed_operator import OperatorRefusal

    manager = linux_shared_owner_operator.LinuxSharedOwnerOperator(bridge)
    ops = {i: instance_operator.LinuxOperator(i) for i in expected}
    docker = instance_operator.LinuxOperator._docker
    state = root / "bridge/state"
    owner_gate = read_record(state)
    gates = {i: read_record(op.derived) for i, op in ops.items()}
    generation = owner_gate.transaction
    assert all(g.phase == "blocked" and g.transaction == generation for g in gates.values())
    old_ids, old_networks = set(created), set(networks)
    assert old_ids == {p["Id"] for e in attached for p in (e.record, *e.connectors)}

    def assert_container_baseline():
        current = _serverfs_container_ids(docker)
        expected_ids = protected_before | old_ids
        for identifier in sorted(current - expected_ids):
            # Diagnose concurrent host activity without exposing any env,
            # command, mount or credential and without adopting/deleting it.
            try:
                record = json.loads(docker("inspect", identifier))[0]
                labels = record["Config"].get("Labels") or {}
                print(
                    "LEGACY_NATIVE_UNEXPECTED_CONTAINER",
                    identifier,
                    "fixture_project=",
                    labels.get("com.docker.compose.project") in {op.project for op in ops.values()},
                    "fixture_image=",
                    record["Image"] in {op.image for op in ops.values()},
                    "state=",
                    record["State"]["Status"],
                    flush=True,
                )
            except (ValueError, RuntimeError, KeyError, OSError):
                print("LEGACY_NATIVE_UNEXPECTED_CONTAINER_UNVERIFIED", identifier, flush=True)
        assert current == expected_ids

    unit = "serverfs-v28-migrated-shared-" + secrets.token_hex(12) + ".service"
    assert ctl("show", unit, "--property=LoadState", "--value").stdout.strip() == "not-found"
    python = Path(os.environ["SERVERFS_MIGRATION_CANDIDATE_BRIDGE_PYTHON"])
    systemd_run = shutil.which("systemd-run")
    assert python.is_file() and systemd_run
    script = """
import subprocess, sys
from pathlib import Path
from serverfs_agent_bridge import linux_managed_owner_process as process
from serverfs_agent_bridge import linux_managed_owner_update as update
from serverfs_agent_bridge import linux_managed_shared_update as shared
bridge, unit, config, systemd_run, module = sys.argv[1:6]
assert unit.startswith("serverfs-v28-migrated-shared-")
def unit_name(identifier):
    assert identifier == bridge
    return unit
def action(identifier, operation, *, require_disabled=False):
    assert identifier == bridge and operation in {None, "start", "stop"}
    if require_disabled or operation == "start":
        process.require_inactive_owner(bridge)
    if operation == "start":
        subprocess.run(
            [systemd_run, "--user", "--unit", unit, "--property=Type=exec",
             "--property=KillMode=control-group", "--property=SendSIGKILL=yes",
             "--property=Delegate=no", "--property=Restart=no",
             "--setenv=HOME=" + str(Path.home()), sys.executable, "-I", "-B", "-m",
             "serverfs_agent_bridge.main", "--config", config],
            capture_output=True, check=True, timeout=30,
        )
    elif operation == "stop":
        subprocess.run(["systemctl", "--user", "stop", unit],
                       capture_output=True, check=True, timeout=30)
process.owner_unit_name = unit_name
# The shared publisher imported the locator directly before this fixture
# substituted the transient unit. Keep the exact native stop proof, using
# the same locator in both the capture and publication modules.
shared.owner_unit_name = unit_name
update._service_action = action
assert module in {"linux_managed_shared_update", "linux_managed_owner_update"}
sys.argv = [module, *sys.argv[6:]]
raise SystemExit((shared if module == "linux_managed_shared_update" else update).main())
"""

    def fixture_worker(bridge_id, module, arguments, payload, *, timeout):
        assert bridge_id == bridge
        result = subprocess.run(
            [
                str(python),
                "-I",
                "-B",
                "-c",
                script,
                bridge_id,
                unit,
                str(root / "config.json"),
                systemd_run,
                module.rsplit(".", 1)[-1],
                *arguments,
                "--bridge-id",
                bridge_id,
            ],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            timeout=timeout,
            env={**os.environ, "HOME": str(Path.home())},
        )
        if result.returncode:
            print("SHARED_FIXTURE_WORKER_REFUSED", arguments[0], flush=True)
            raise ValueError("fixture installed Shared worker refused")
        return json.loads(result.stdout)

    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(instance_operator, "_installed_owner_worker", fixture_worker)
            patch.setattr(linux_shared_owner_operator, "_installed_owner_worker", fixture_worker)
            # Independent Owner TOML mismatch must refuse before any old
            # container is removed or the original blocked gates change.
            policy = root / "serverfs.toml"
            original = policy.read_bytes()
            # Keep the candidate syntactically and semantically valid so
            # refusal exercises independent Owner authority, not TOML parsing.
            from serverfs_mcp.native_config import parse_managed_config

            workdirs, _ = parse_managed_config(original)
            alias = next(iter(workdirs)).alias
            marker = f"alias = '{alias}'".encode()
            assert original.count(marker) == 1
            changed = original.replace(marker, b"alias = 'fixture-authority-mismatch'", 1)
            parse_managed_config(changed)
            policy.write_bytes(changed)
            try:
                with pytest.raises(OperatorRefusal, match="OWNER_AUTH_REQUIRED"):
                    manager.restart()
                assert read_record(state) == owner_gate
                assert all(read_record(op.derived) == gates[i] for i, op in ops.items())
                assert all(not (op.root / "compose.json").exists() for op in ops.values())
                assert_container_baseline()
            finally:
                policy.write_bytes(original)
            print("LEGACY_SHARED_INDEPENDENT_POLICY_REFUSED=PASS", flush=True)
            combined = [op for op in ops.values() if op.connectors]
            if combined:
                assert len(combined) == 1
                op = combined[0]
                token_path = op.root / "cloudflare.token"
                original_token = token_path.read_bytes()
                token_path.write_bytes(secrets.token_hex(24).encode())
                from serverfs_mcp.linux_legacy_migration import LegacyMigrationError

                try:
                    with pytest.raises(
                        LegacyMigrationError, match="selected legacy Connector credential changed"
                    ):
                        manager.restart()
                    assert read_record(state) == owner_gate
                    assert all(read_record(o.derived) == gates[i] for i, o in ops.items())
                    assert_container_baseline()
                finally:
                    token_path.write_bytes(original_token)
                print("LEGACY_SHARED_DUAL_CONNECTOR_TAMPER_REFUSED=PASS", flush=True)
            result = manager.restart()
            assert result.generation == generation and not result.configuration_changed
            assert set(result.cores) == set(ops)
            assert read_record(state).phase == "applied"
            for i, op in ops.items():
                record = op._container()
                assert record and record["Id"] not in before | old_ids
                assert read_record(op.derived).phase == "applied"
                assert op._receipt(record) == gates[i].revision
                assert verify_owned_core(
                    op.port, op.deployment["SERVERFS_HTTP_API_KEY"], op._capture().workdirs
                )
            print("LEGACY_SHARED_MIGRATED_PRODUCT_RESTART_APPLIED=PASS", flush=True)
            if combined:
                op = combined[0]
                assert set(op.connectors) == {"cloudflared", "openai-tunnel"}
                assert all(v[0] is None for v in op._connector_identity().values())
                print("LEGACY_SHARED_DUAL_CONNECTOR_INDEPENDENT_ADMISSION=PASS", flush=True)
                # Explicit Connector lifecycle, not a side effect of Owner restart.
                for service in op.connectors:
                    op._compose("up", "-d", "--no-deps", "--no-build", "--pull", "never", service)
                peers = op._connector_identity()
                assert all(identity and identity[1] for identity, _ in peers.values())
                core_policy = op.root / "serverfs.toml"
                core_policy.write_bytes(
                    core_policy.read_bytes() + b"\ndescription = 'migrated connector fixture'\n"
                )
                assert manager.validate().configuration_changed
                report = manager.restart()
                assert report.generation != generation and not report.configuration_changed
                assert op._connector_identity() == peers
                assert all(
                    verify_owned_core(
                        o.port, o.deployment["SERVERFS_HTTP_API_KEY"], o._capture().workdirs
                    )
                    for o in ops.values()
                )
                print("LEGACY_SHARED_DUAL_CONNECTOR_RESTART_ISOLATION=PASS", flush=True)
                # Ordinary Core-only edit must preserve the independent Owner,
                # the other Core, and both Connector containers.
                before_owner = manager.validate()
                identities = {
                    i: (o._container()["Id"], o._container()["State"]["StartedAt"])
                    for i, o in ops.items()
                }
                owner_bytes = (state / "activation.json").read_bytes()
                grants = (state / "core-grants.json").read_bytes()
                core_policy.write_bytes(core_policy.read_bytes() + b"\n# core-only fixture edit\n")
                op.restart()
                after_owner = manager.validate()
                assert after_owner.invocation == before_owner.invocation
                assert after_owner.generation == before_owner.generation
                assert (state / "activation.json").read_bytes() == owner_bytes
                assert (state / "core-grants.json").read_bytes() == grants
                assert op._connector_identity() == peers
                for i, o in ops.items():
                    record = o._container()
                    observed = (record["Id"], record["State"]["StartedAt"])
                    assert observed[0] == identities[i][0]
                    assert (observed != identities[i]) == (o is op)
                    assert verify_owned_core(
                        o.port, o.deployment["SERVERFS_HTTP_API_KEY"], o._capture().workdirs
                    )
                print("LEGACY_SHARED_DUAL_CONNECTOR_CORE_ONLY_RESTART=PASS", flush=True)
    finally:
        # Fence and stop only the known new fixture projects.
        for op in ops.values():
            with hold_activation(op.derived) as write:
                current = read_record(op.derived)
                write(ActivationRecord("failed", current.revision, current.transaction))
        with hold_activation(state) as write:
            current = read_record(state)
            write(ActivationRecord("failed", current.revision, current.transaction))
        created[:] = []
        networks[:] = []
        for op in ops.values():
            project_filter = f"label=com.docker.compose.project={op.project}"
            for identifier in docker(
                "ps", "-aq", "--no-trunc", "--filter", project_filter
            ).splitlines():
                assert identifier not in before
                record = json.loads(docker("inspect", identifier))[0]
                assert identifier in old_ids or (
                    record["Config"]["Labels"]["io.github.ntlx.serverfs.installation"] == op.owner
                )
                created.append(identifier)
                if record["State"]["Running"]:
                    docker("stop", "-t", "10", identifier)
            for identifier in docker(
                "network", "ls", "-q", "--no-trunc", "--filter", project_filter
            ).splitlines():
                record = json.loads(docker("network", "inspect", identifier))[0]
                assert identifier in old_networks or (
                    record["Labels"]["io.github.ntlx.serverfs.installation"] == op.owner
                )
                networks.append(identifier)
        result = ctl("stop", unit)
        if result.returncode:
            assert (
                ctl("show", unit, "--property=LoadState", "--value").stdout.strip() == "not-found"
            )
        assert ctl("show", unit, "--property=MainPID", "--value").stdout.strip() == "0"
        assert not (root / "bridge/run/bridge.sock").exists()


def _activate_migrated_owned_fixture(
    root, operator, plan, attached, created, networks, before, ctl
):
    """Actual first activation, with only the native unit locator substituted."""
    import shutil

    from serverfs_mcp import instance_operator
    from serverfs_mcp.managed_activation import ActivationRecord, hold_activation, read_record
    from serverfs_mcp.managed_http_probe import verify_owned_core

    docker = operator._docker
    state = root / "bridge/state"
    owner_gate = read_record(state)
    core_gate = read_record(operator.derived)
    generation = owner_gate.transaction
    assert owner_gate.phase == core_gate.phase == "blocked"
    assert core_gate.transaction == generation and core_gate.revision == plan.revision
    assert {entry.record["Id"] for entry in attached} == set(created)
    old_ids, old_networks = set(created), set(networks)
    candidate = operator._capture()
    slots = operator._owner_slots(candidate, plan)
    unit = "serverfs-v28-migrated-fixture-" + secrets.token_hex(12) + ".service"
    assert ctl("show", unit, "--property=LoadState", "--value").stdout.strip() == "not-found"
    python = Path(os.environ["SERVERFS_MIGRATION_CANDIDATE_BRIDGE_PYTHON"])
    assert python.is_file() and python != Path(os.environ["SERVERFS_LEGACY_FIXTURE_PYTHON"])
    systemd_run = shutil.which("systemd-run")
    assert systemd_run
    project_filter = f"label=com.docker.compose.project={operator.project}"
    # Use the isolated candidate Bridge interpreter, the actual worker CLI and
    # actual native cgroup checks. Only map the canonical service template to
    # a random fixture-owned transient systemd unit.
    script = """
import subprocess, sys
from pathlib import Path
from serverfs_agent_bridge import linux_managed_owner_process as process
from serverfs_agent_bridge import linux_managed_owner_update as update
bridge, unit, config, systemd_run = sys.argv[1:5]
assert unit.startswith("serverfs-v28-migrated-fixture-")
def unit_name(identifier):
    assert identifier == bridge
    return unit
def action(identifier, operation, *, require_disabled=False):
    assert identifier == bridge and operation in {None, "start", "stop"}
    if operation in {None, "start"}:
        assert require_disabled
        process.require_inactive_owner(bridge)
    if operation == "start":
        subprocess.run(
            [systemd_run, "--user", "--unit", unit, "--property=Type=exec",
             "--property=KillMode=control-group", "--property=SendSIGKILL=yes",
             "--property=Delegate=no", "--property=Restart=no",
             "--setenv=HOME=" + str(Path.home()), sys.executable, "-I", "-B", "-m",
             "serverfs_agent_bridge.main", "--config", config],
            capture_output=True, check=True, timeout=30,
        )
    elif operation == "stop":
        subprocess.run(["systemctl", "--user", "stop", unit],
                       capture_output=True, check=True, timeout=30)
process.owner_unit_name = unit_name
update._service_action = action
# Preserve real worker refusal, but identify the exact failed private check
# in this disposable fixture without disclosing input values.
from serverfs_agent_bridge import linux_managed_attachment as attachment
original_inspect = attachment.inspect_staged_owned_attachment
def diagnostic_inspect(*args, **kwargs):
    import traceback
    try:
        return original_inspect(*args, **kwargs)
    except Exception as exc:
        print("STAGED_OWNER_CHECK_REFUSED", type(exc).__name__,
              [(Path(f.filename).name, f.name, f.lineno)
               for f in traceback.extract_tb(exc.__traceback__)], file=sys.stderr)
        raise
attachment.inspect_staged_owned_attachment = diagnostic_inspect
sys.argv = ["owner-update", *sys.argv[5:]]
raise SystemExit(update.main())
"""

    def fixture_worker(bridge_id, module, arguments, payload, *, timeout):
        assert bridge_id == operator.bridge_id
        assert module == "serverfs_agent_bridge.linux_managed_owner_update"
        result = subprocess.run(
            [
                str(python),
                "-I",
                "-B",
                "-c",
                script,
                bridge_id,
                unit,
                str(root / "config.json"),
                systemd_run,
                *arguments,
                "--bridge-id",
                bridge_id,
            ],
            input=json.dumps(payload),
            env={**os.environ, "HOME": str(Path.home())},
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if result.returncode:
            for line in result.stderr.splitlines():
                if line.startswith("STAGED_OWNER_CHECK_REFUSED"):
                    print(line, flush=True)
            raise ValueError("fixture installed worker refused")
        return json.loads(result.stdout)

    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(instance_operator, "_installed_owner_worker", fixture_worker)
            # A changed sealed projection must refuse before retiring the
            # original Compose object or moving either activation journal.
            projection = operator.derived / "core.json"
            original = projection.read_bytes()
            projection.write_bytes(original + b"\\n")
            try:
                with pytest.raises(ValueError):
                    operator.restart()
                assert read_record(state) == owner_gate
                assert read_record(operator.derived) == core_gate
                assert (
                    set(docker("ps", "-aq", "--no-trunc", "--filter", project_filter).splitlines())
                    == old_ids
                )
                assert not os.path.lexists(operator.root / "compose.json")
            finally:
                projection.write_bytes(original)
            print("LEGACY_ACTIVATION_CHANGED_PROJECTION_REFUSED=PASS", flush=True)
            result = operator.restart()
            assert result == {"effective_revision": plan.revision, "configuration_changed": False}
            status = operator.status()
            assert status["configuration_state"] == "applied"
            assert status["effective_revision"] == plan.revision
        record = operator._container()
        assert record and record["Id"] not in before | old_ids and record["Image"] == operator.image
        assert operator._previous(record) == plan.bindings
        assert operator._receipt(record) == plan.revision
        assert operator._signed_owner_ready(generation, slots)
        assert operator._capture() == candidate
        assert read_record(state) == ActivationRecord("applied", owner_gate.revision, generation)
        assert read_record(operator.derived) == ActivationRecord(
            "applied", core_gate.revision, generation
        )
        assert verify_owned_core(
            operator.port, operator.deployment["SERVERFS_HTTP_API_KEY"], candidate.workdirs
        )
        print("LEGACY_MIGRATED_PRODUCT_RESTART_APPLIED=PASS", flush=True)
    finally:
        # Scope cleanup to the known original IDs or newly labelled fixture
        # objects. No force-removal of unrelated projects.
        with hold_activation(operator.derived) as write_core, hold_activation(state) as write_owner:
            write_core(ActivationRecord("failed", core_gate.revision, generation))
            write_owner(ActivationRecord("failed", owner_gate.revision, generation))
        current = docker("ps", "-aq", "--no-trunc", "--filter", project_filter).splitlines()
        created[:] = []
        for identifier in current:
            assert identifier not in before
            record = json.loads(docker("inspect", identifier))[0]
            assert identifier in old_ids or (
                record["Config"]["Labels"]["io.github.ntlx.serverfs.installation"] == operator.owner
            )
            created.append(identifier)
            if record["State"]["Running"]:
                docker("stop", "-t", "10", identifier)
        networks[:] = []
        for identifier in docker(
            "network", "ls", "-q", "--no-trunc", "--filter", project_filter
        ).splitlines():
            record = json.loads(docker("network", "inspect", identifier))[0]
            assert identifier in old_networks or (
                record["Labels"]["io.github.ntlx.serverfs.installation"] == operator.owner
            )
            networks.append(identifier)
        result = ctl("stop", unit)
        if result.returncode:
            assert (
                ctl("show", unit, "--property=LoadState", "--value").stdout.strip() == "not-found"
            )
        assert ctl("show", unit, "--property=MainPID", "--value").stdout.strip() == "0"
        assert ctl("show", unit, "--property=ActiveState", "--value").stdout.strip() == "inactive"
        assert not (root / "bridge/run/bridge.sock").exists()


def test_legacy_core_selector_preflight_requires_pinned_image_and_connector_proof(monkeypatch):
    from types import SimpleNamespace

    from serverfs_mcp.instance_identity import InstanceIdentity
    from serverfs_mcp.instance_operator import LinuxOperator
    from serverfs_mcp.linux_legacy_migration import (
        LegacyMigrationError,
        _verify_legacy_core_selector_target,
    )

    image = "sha256:" + "d" * 64
    network_id = "e" * 64
    project = InstanceIdentity("core-blue").linux_compose_project()
    network_name = f"{project}_default"
    record = {
        "Id": "c" * 64,
        "HostConfig": {"NetworkMode": network_name},
        "NetworkSettings": {"Networks": {network_name: {"NetworkID": network_id}}},
    }
    network = {
        "Id": network_id,
        "Name": network_name,
        "Driver": "bridge",
        "Internal": False,
        "Containers": {},
        "Labels": {
            "com.docker.compose.project": project,
            "com.docker.compose.network": "default",
        },
    }
    calls = []

    def docker(*args):
        calls.append(args)
        if args == ("image", "inspect", image):
            return json.dumps(
                [
                    {
                        "Id": image,
                        "Config": {
                            "Labels": {
                                "io.modelcontextprotocol.server.name": "io.github.NTLx/serverfs-mcp"
                            }
                        },
                    }
                ]
            )
        if args[:2] == ("network", "ls"):
            return network_id
        if args == ("network", "inspect", network_id):
            return json.dumps([network])
        raise AssertionError(args)

    monkeypatch.setattr(LinuxOperator, "_docker", staticmethod(docker))
    entry = SimpleNamespace(core_id="core-blue", record=record, connectors=())
    _verify_legacy_core_selector_target((entry,), image)
    assert calls == [
        ("image", "inspect", image),
        ("network", "ls", "-q", "--filter", f"label=com.docker.compose.project={project}"),
        ("network", "inspect", network_id),
    ]
    before = list(calls)
    connector = SimpleNamespace(core_id="core-blue", record=record, connectors=("cloudflare",))
    with pytest.raises(LegacyMigrationError, match="exact Connector proof"):
        _verify_legacy_core_selector_target((connector,), image)
    assert calls == before


def test_legacy_bridge_worker_passes_blocked_core_selector_inputs(monkeypatch):
    from serverfs_mcp import linux_legacy_migration as migration

    monkeypatch.setattr(migration, "require_migration_worker", lambda: None)
    captured = {}

    def coordinate(bridge_id, **kwargs):
        captured.update(bridge_id=bridge_id, **kwargs)
        return {"phase": "blocked"}

    monkeypatch.setattr(migration, "coordinate_legacy_bridge_publication", coordinate)
    image = "sha256:" + "f" * 64
    result = migration.run_legacy_bridge_worker(
        "bridge-one",
        mode="owned",
        core_methods=["core-blue:bridge.ping"],
        target_image=image,
        publish_core_selectors=True,
    )
    assert result == {"phase": "blocked"}
    assert captured["bridge_id"] == "bridge-one"
    assert captured["target_image"] == image
    assert captured["core_policy_directories"] == {
        "core-blue": Path.home() / ".config/serverfs/instances/core-blue"
    }


def test_migrate_cli_requires_pinned_image_for_core_selector_publication(monkeypatch, capsys):
    from serverfs_mcp import linux_legacy_migration
    from serverfs_mcp.cli import main

    calls = []

    def worker(instance, **kwargs):
        calls.append((instance, kwargs))
        return {"phase": "blocked"}

    monkeypatch.setattr(linux_legacy_migration, "run_legacy_bridge_worker", worker)
    base = [
        "migrate-v0270",
        "--instance",
        "bridge-one",
        "--bridge-mode",
        "owned",
        "--core-method",
        "core-blue:bridge.ping",
        "--publish-core-selectors",
    ]
    assert main([*base, "--bridge-image-id", "sha256:" + "a" * 64]) == 0
    assert calls == [
        (
            "bridge-one",
            {
                "mode": "owned",
                "core_methods": ["core-blue:bridge.ping"],
                "target_image": "sha256:" + "a" * 64,
                "publish_core_selectors": True,
            },
        )
    ]
    assert json.loads(capsys.readouterr().out) == {"phase": "blocked"}
    calls.clear()
    assert main(base) != 0
    assert not calls
