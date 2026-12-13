"""Managed Linux Core mount planning; no Docker or installed service mutations."""

import json
from pathlib import Path

import pytest

from serverfs_mcp import linux_managed_core as managed
from serverfs_mcp.config import Settings
from serverfs_mcp.managed_activation import ActivationRecord, hold_activation
from serverfs_mcp.managed_policy_input import capture_candidate


@pytest.fixture
def setup(tmp_path: Path):
    private = tmp_path.resolve() / "policy"
    private.mkdir(mode=0o700)
    roots = tuple(tmp_path.resolve() / name for name in ("one", "two", "three"))
    for root in roots:
        root.mkdir()
    policy = private / "serverfs.toml"
    policy.touch(mode=0o600)

    def candidate(items):
        policy.write_text(
            "".join(
                f"[[workdirs]]\nalias = '{alias}'\npath = '{root}'\n"
                f"read_only = {str(ro).lower()}\ndescription = '{desc}'\n"
                for alias, root, ro, desc in items
            )
        )
        return capture_candidate(private, protected_directories=())

    return roots, candidate


def test_unchanged_mounts_keep_slots_after_reorder_and_rename(setup):
    (one, two, _), candidate = setup
    old = managed.plan_file_core(candidate([("one", one, True, ""), ("two", two, True, "")]))
    new = managed.plan_file_core(
        candidate([("two", two, True, "changed"), ("renamed", one, True, "")]), old.bindings
    )
    assert not new.recreate_core
    assert [item.alias for item in new.bindings] == ["renamed", "two"]
    assert old.payload != new.payload
    assert str(one).encode() not in new.payload
    assert str(two).encode() not in new.payload


def test_ro_change_requires_recreation(setup):
    (one, _, _), candidate = setup
    old = managed.plan_file_core(candidate([("one", one, True, "")]))
    new = managed.plan_file_core(candidate([("one", one, False, "")]), old.bindings)
    assert new.recreate_core
    assert new.bindings[0].slot == old.bindings[0].slot
    assert new.compose_mounts() == [
        {
            "type": "bind",
            "source": str(one),
            "target": "/workdirs/01",
            "read_only": False,
            "bind": {"create_host_path": False},
        }
    ]


def test_rebind_same_path_requires_recreation(setup):
    (one, _, _), candidate = setup
    old = managed.plan_file_core(candidate([("one", one, True, "")]))
    one.rename(one.with_name("old-one"))
    one.mkdir()
    new = managed.plan_file_core(candidate([("one", one, True, "")]), old.bindings)
    assert new.recreate_core
    assert new.bindings[0].root_id != old.bindings[0].root_id


def test_removed_slot_reused_without_moving_unchanged_mount(setup):
    (one, two, three), candidate = setup
    old = managed.plan_file_core(candidate([("one", one, True, ""), ("two", two, True, "")]))
    new = managed.plan_file_core(
        candidate([("three", three, True, ""), ("two", two, True, "")]), old.bindings
    )
    assert new.recreate_core
    assert [(item.slot, item.alias) for item in new.bindings] == [(1, "three"), (2, "two")]


def test_projection_uses_slot_root_and_effective_policy(setup, monkeypatch):
    (one, _, _), candidate = setup
    plan = managed.plan_file_core(candidate([("one", one, True, "description")]))
    checked = []
    monkeypatch.setattr(managed, "_mount_points", lambda: {"/workdirs/01"})
    monkeypatch.setattr(managed, "_verify_mount", lambda *args: checked.append(args))
    registry, log_level = managed.load_core_projection(plan.payload)
    wd = registry.all_workdirs()[0]
    assert wd.root == Path("/workdirs/01")
    assert wd.legacy_slot == 1
    assert wd.read_only
    assert wd.description == "description"
    assert log_level == "INFO"
    assert checked == [(wd.root, plan.bindings[0].root_id, True)]


@pytest.mark.parametrize("kind", ["duplicate", "outside", "bad-slot", "bridge", "binary-type"])
def test_projection_refuses_invalid_policy(setup, monkeypatch, kind):
    (one, _, _), candidate = setup
    plan = managed.plan_file_core(candidate([("one", one, True, "")]))
    doc = json.loads(plan.payload)
    slot = doc["slots"][0]
    if kind == "duplicate":
        doc["slots"].append(slot)
    elif kind == "outside":
        slot["policy"]["path"] = "/etc"
    elif kind == "bad-slot":
        slot["slot"] = 17
    elif kind == "bridge":
        slot["policy"]["repo_ops_enabled"] = True
    else:
        slot["policy"]["binary_transfer_enabled"] = "true"
    monkeypatch.setattr(managed, "_verify_mount", lambda *args: pytest.fail("invalid projection"))
    with pytest.raises(managed.MountPlanError):
        managed.load_core_projection(json.dumps(doc).encode())


@pytest.mark.parametrize(
    "mounts",
    [
        set(),
        {"/workdirs", "/workdirs/01"},
        {"/workdirs/01", "/workdirs/02"},
        {"/workdirs/01", "/workdirs/01/nested"},
    ],
)
def test_projection_refuses_missing_extra_or_nested_mount(setup, monkeypatch, mounts):
    (one, _, _), candidate = setup
    plan = managed.plan_file_core(candidate([("one", one, True, "")]))
    monkeypatch.setattr(managed, "_mount_points", lambda: mounts)
    with pytest.raises(managed.MountPlanError, match="mount inventory"):
        managed.load_core_projection(plan.payload)


@pytest.mark.parametrize(
    "settings,env",
    [
        (Settings(agent_bridge_enabled=True), {}),
        (Settings(file_ingress_enabled=True), {}),
        (Settings(allow_hidden=True), {}),
        (Settings(), {"WORKDIR_01_ALIAS": "legacy"}),
        (Settings(), {"WORKDIR_01_READ_ONLY": "false"}),
    ],
)
def test_startup_refuses_conflicting_legacy_policy(monkeypatch, settings, env):
    monkeypatch.setattr(
        managed, "_load_installed_projection", lambda: pytest.fail("conflicting policy")
    )
    with pytest.raises(managed.MountPlanError, match="conflict"):
        managed.managed_startup(settings, env)


def test_compose_overlay_replaces_all_placeholders_and_escapes_dollars(setup, tmp_path):
    (one, _, _), candidate = setup
    renamed = one.with_name("data-$literal")
    one.rename(renamed)
    plan = managed.plan_file_core(candidate([("one", renamed, True, "")]))
    directory = tmp_path / "policy-$literal"
    overlay = managed.render_compose_overlay(plan, directory)
    assert 'SERVERFS_CORE_POLICY_MODE: "managed-file-only"' in overlay
    mounts = json.loads(overlay.split("volumes: !override ", 1)[1])
    assert len(mounts) == 2
    assert mounts[0]["source"] == str(renamed).replace("$", "$$")
    assert mounts[1]["target"] == "/run/serverfs-policy"
    assert mounts[1]["read_only"] is True
    assert all(not item["bind"]["create_host_path"] for item in mounts)


def test_revision_matches_verified_projection(setup, monkeypatch, tmp_path):
    (one, _, _), candidate = setup
    old = managed.plan_file_core(candidate([("one", one, True, "")]))
    new = managed.plan_file_core(candidate([("one", one, True, "changed")]), old.bindings)
    assert not new.recreate_core
    assert old.revision != new.revision
    monkeypatch.setattr(
        managed, "_load_installed_projection", lambda: (object(), "INFO", old.revision)
    )
    derived = tmp_path.resolve() / "derived"
    derived.mkdir(mode=0o700)
    monkeypatch.setattr(managed, "CORE_POLICY", derived / "core.json")
    with pytest.raises(managed.MountPlanError, match="not authorized"):
        managed.managed_startup(Settings(), {})
    with hold_activation(derived) as write:
        write(ActivationRecord("blocked", old.revision, "a" * 32))
        write(ActivationRecord("authorized", old.revision, "a" * 32))
        _, _, loaded = managed.managed_startup(Settings(), {})
        assert loaded == old.revision
        write(ActivationRecord("blocked", new.revision, "b" * 32))
        with pytest.raises(managed.MountPlanError, match="not authorized"):
            managed.managed_startup(Settings(), {})


def test_receipt_requires_matching_process_start_and_private_mode(tmp_path, monkeypatch):
    path = tmp_path / "receipt.json"
    monkeypatch.setattr(managed, "LOADED_RECEIPT", path)
    ticks = managed._process_start_ticks(1)
    path.write_text(json.dumps({"schema": 1, "pid": 1, "start_ticks": ticks, "revision": "a" * 64}))
    path.chmod(0o600)
    assert managed.effective_revision() == "a" * 64
    monkeypatch.setattr(managed, "_process_start_ticks", lambda pid: ticks + 1)
    assert managed.effective_revision() is None
    monkeypatch.setattr(managed, "_process_start_ticks", lambda pid: ticks)
    path.chmod(0o644)
    assert managed.effective_revision() is None


def test_module_entrypoint_propagates_configuration_failure(monkeypatch):
    import importlib
    import runpy

    entry = importlib.import_module("serverfs_mcp.main")
    monkeypatch.setattr(entry, "main", lambda: 2)
    with pytest.raises(SystemExit) as exc:
        runpy.run_module("serverfs_mcp", run_name="__main__")
    assert exc.value.code == 2


@pytest.mark.parametrize(
    "mutation", [None, "foreign-owner", "bad-scope", "missing-mount", "rw-mount", "wrong-revision"]
)
def test_owned_projection_and_startup(tmp_path, monkeypatch, mutation):
    import os
    from types import SimpleNamespace

    private = tmp_path.resolve() / "policy"
    private.mkdir(mode=0o700)
    root = tmp_path.resolve() / "repo"
    root.mkdir()
    source = private / "serverfs.toml"
    source.touch(mode=0o600)
    source.write_text(
        "[agent]\nenabled = true\n"
        "[[workdirs]]\nalias = 'Repo'\n"
        f"path = '{root}'\n"
        "read_only = true\nagent_mode = 'review'\n"
    )
    captured = capture_candidate(private, protected_directories=())
    owner = managed.OwnedCoreIdentity("core-a", "bridge-a", "a" * 32)
    plan = managed.plan_owned_core(captured, (), owner=owner)
    assert str(root).encode() not in plan.payload
    assert json.loads(plan.payload)["slots"][0]["scope"] == {
        "agent_mode": "review",
        "agent_runtimes": [],
        "repo_ops_enabled": False,
    }
    with pytest.raises(managed.MountPlanError):
        managed.load_core_projection(plan.payload)  # never downgrade
    with pytest.raises(managed.MountPlanError):
        managed.plan_file_core(captured)
    assert not managed.plan_owned_core(captured, plan.bindings, owner=owner).recreate_core
    doc = json.loads(plan.payload)
    env = {"SERVERFS_LINUX_INSTANCE_ID": "core-a", "SERVERFS_LINUX_BRIDGE_ID": "bridge-a"}
    settings = Settings(
        agent_bridge_enabled=True,
        linux_v0250_bridge_binding_file=str(managed.OWNED_BINDING),
    )
    mounts = {
        "/workdirs/01",
        str(managed.OWNED_BINDING.parent),
        str(managed.OWNED_SOCKET.parent),
        str(managed.OWNED_LOCKS),
    }
    if mutation == "foreign-owner":
        env["SERVERFS_LINUX_BRIDGE_ID"] = "other"
    if mutation == "bad-scope":
        doc["slots"][0]["scope"]["agent_runtimes"] = ["codex"]
    if mutation == "missing-mount":
        mounts.remove(str(managed.OWNED_LOCKS))
    raw = json.dumps(doc, sort_keys=True, separators=(",", ":")).encode()
    assert raw == plan.payload or mutation == "bad-scope"
    monkeypatch.setattr(managed, "_mount_points", lambda: mounts)
    monkeypatch.setattr(managed, "_verify_mount", lambda *_args: None)
    monkeypatch.setattr(
        managed.os,
        "statvfs",
        lambda path: SimpleNamespace(f_flag=0 if mutation == "rw-mount" else os.ST_RDONLY),
    )
    monkeypatch.setattr(managed, "_read_installed_projection", lambda: raw)
    monkeypatch.setattr(managed, "CORE_POLICY", private / "core.json")
    with hold_activation(private) as write:
        write(
            ActivationRecord(
                "applied", "f" * 64 if mutation == "wrong-revision" else plan.revision, "b" * 32
            )
        )
        if mutation is not None:
            with pytest.raises(managed.MountPlanError):
                managed.managed_owned_startup(settings, env)
        else:
            actual, registry, revision, observed = managed.managed_owned_startup(settings, env)
            wd = registry.get("Repo")
            assert actual.agent_bridge_enabled and observed == owner and revision == plan.revision
            assert wd.root == Path("/workdirs/01") and wd.read_only and wd.agent_mode == "review"


def test_plain_directory_is_not_a_verified_bind_mount(tmp_path):
    info = tmp_path.stat()
    with pytest.raises(managed.MountPlanError):
        managed._verify_mount(tmp_path, (info.st_dev, info.st_ino), False)
