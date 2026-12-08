"""Portable tests for named Windows initial private configuration."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    "private_provision",
    Path(__file__).resolve().parents[1] / "deployment/windows/configure-v25-private.py",
)
assert spec is not None and spec.loader is not None
tool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tool)


def core(identity="alpha", port="18890"):
    return (identity, port, "alpha.local", "policy.toml")


@pytest.mark.parametrize(
    ("cores", "bridge", "policy", "mode"),
    [
        ([core()], None, None, "disabled"),
        ([core()], "alpha", None, "owned"),
        ([core(), core("beta", "18891")], "owner", Path("owner.toml"), "shared"),
    ],
)
def test_topology(cores, bridge, policy, mode):
    assert tool.validate_topology(cores, bridge, policy) == mode


@pytest.mark.parametrize(
    ("mode", "flags", "expected"),
    [
        ("disabled", {}, None),
        ("owned", {}, None),
        ("shared", {}, None),
        ("disabled", {"file_only": True}, "managed-file-only"),
        ("owned", {"owned": True}, "managed-owned"),
        ("shared", {"shared": True}, "managed-shared"),
    ],
)
def test_select_policy_mode(mode, flags, expected):
    assert tool.select_policy_mode(mode, **flags) == expected


@pytest.mark.parametrize(
    ("mode", "flags"),
    [
        ("owned", {"file_only": True}),
        ("shared", {"file_only": True}),
        ("disabled", {"owned": True}),
        ("disabled", {"shared": True}),
        ("shared", {"owned": True}),
        ("owned", {"shared": True}),
        ("disabled", {"file_only": True, "owned": True}),
        ("disabled", {"file_only": True, "shared": True}),
        ("owned", {"owned": True, "shared": True}),
    ],
)
def test_select_policy_mode_refuses_conflict(mode, flags):
    with pytest.raises(tool.Refusal):
        tool.select_policy_mode(mode, **flags)


def test_managed_file_only_is_explicit():
    base = ["--core", "alpha", "18890", "alpha.local", "policy.toml"]
    assert not tool.parser().parse_args(base).managed_file_only
    args = tool.parser().parse_args([*base, "--managed-file-only"])
    assert args.managed_file_only and not args.managed_owned
    with pytest.raises(SystemExit):
        tool.parser().parse_args([*base, "--managed-file-only", "--managed-owned"])


def test_managed_shared_outer_cli_is_explicit_and_exclusive():
    base = [
        "--core",
        "alpha",
        "18890",
        "alpha.local",
        "policy.toml",
        "--bridge-id",
        "owner",
        "--bridge-policy",
        "owner.toml",
    ]
    assert not tool.parser().parse_args(base).managed_shared
    args = tool.parser().parse_args([*base, "--managed-shared"])
    assert args.managed_shared and not args.managed_file_only and not args.managed_owned
    for other in ("--managed-owned", "--managed-file-only"):
        with pytest.raises(SystemExit):
            tool.parser().parse_args([*base, "--managed-shared", other])


def test_public_shared_mode_dispatch(monkeypatch, capsys):
    def provision(args):
        assert args.managed_shared
        return {"policy_mode": "managed-shared", "activation": "blocked"}

    monkeypatch.setattr(tool, "provision", provision)
    assert (
        tool.main(
            [
                "--core",
                "alpha",
                "18890",
                "alpha.local",
                "policy.toml",
                "--bridge-id",
                "owner",
                "--bridge-policy",
                "owner.toml",
                "--managed-shared",
            ]
        )
        == 0
    )
    import json

    assert json.loads(capsys.readouterr().out) == {
        "policy_mode": "managed-shared",
        "activation": "blocked",
    }


@pytest.mark.parametrize(
    ("cores", "bridge", "policy"),
    [
        ([core("default")], None, None),
        ([core(), core()], "owner", Path("owner.toml")),
        ([core(), core("beta")], "owner", Path("owner.toml")),
        ([core(), core("beta", "18891")], "alpha", None),
        ([core()], "owner", None),
        ([core()], None, Path("owner.toml")),
        ([core("alpha", "0")], None, None),
        ([core()], "default", Path("owner.toml")),
        ([core(), core("beta", "18891")], None, None),
    ],
)
def test_invalid_topology(cores, bridge, policy):
    with pytest.raises(ValueError):
        tool.validate_topology(cores, bridge, policy)


def test_http_auth_is_independent_and_exact():
    first = tool.http_auth("alpha.local", 18890).decode().splitlines()
    second = tool.http_auth("alpha.local", 18890).decode().splitlines()
    assert first[0].startswith("SERVERFS_HTTP_API_KEY=") and first[0] != second[0]
    assert (
        first[1:]
        == second[1:]
        == [
            "SERVERFS_HTTP_ALLOWED_HOSTS=alpha.local,127.0.0.1:18890",
            "SERVERFS_OAUTH_ENABLED=false",
        ]
    )
    with pytest.raises(ValueError):
        tool.http_auth("bad\nhost", 18890)


def workdir(alias="Repo", repo=False, runtimes=()):
    return {
        "alias": alias,
        "host_path": "C:/fixture",
        "read_only": not repo and not runtimes,
        "agent_mode": "workspace-write" if runtimes else "disabled",
        "agent_runtimes": list(runtimes),
        **({"repo_ops_enabled": True, "repo_actions": {}} if repo else {}),
    }


def test_shared_scope_never_includes_other_alias():
    one = workdir(repo=True)
    two = workdir("Other", runtimes=("claude",))
    aliases, methods = tool.core_scope({"workdirs": [one]}, {"workdirs": [one, two]})
    assert aliases == ("Repo",)
    assert set(methods) == {
        "bridge.ping",
        "runtime.list",
        "repo.inspect",
        "repo.action",
        "repo.commit",
        "repo.push",
    }


@pytest.mark.parametrize("read_only", [True, False])
def test_managed_shared_repo_grant_matches_effective_policy(read_only):
    one = workdir(repo=True) | {"read_only": read_only}
    aliases, methods = tool.core_scope(
        {"workdirs": [one]}, {"workdirs": [one]}, managed_shared=True
    )
    assert aliases == ("Repo",)
    expected = {"bridge.ping", "repo.inspect"}
    if not read_only:
        expected.update(("repo.action", "repo.commit", "repo.push"))
    assert set(methods) == expected


def test_runtime_scope_no_repo_methods():
    one = workdir(runtimes=("claude",))
    aliases, methods = tool.core_scope({"workdirs": [one]}, {"workdirs": [one]})
    assert aliases == ("Repo",)
    assert {"task.submit", "task.get", "task.list", "runtime.models"} <= set(methods)
    assert not any(m.startswith("repo.") for m in methods)


def test_review_mode_grant_is_discovery_only():
    one = workdir()
    one["agent_mode"] = "review"
    assert tool.core_scope({"workdirs": [one]}, {"workdirs": [one]}) == (
        ("Repo",),
        ("bridge.ping", "runtime.list"),
    )


@pytest.mark.parametrize(
    "change",
    [
        {"host_path": "C:/other"},
        {"read_only": True},
        {"agent_mode": "review"},
        {"repo_actions": {"different": {}}},
        {"agent_runtimes": ["claude"]},
    ],
)
def test_mismatched_policy_refused(change):
    one = workdir(repo=True)
    with pytest.raises(tool.Refusal):
        tool.core_scope({"workdirs": [one | change]}, {"workdirs": [one]})


def test_shared_runtime_settings_must_match():
    one = workdir(runtimes=("claude",))
    with pytest.raises(tool.Refusal):
        tool.core_scope(
            {"workdirs": [one], "runtimes": {"claude": {"claude_bin": "one"}}},
            {"workdirs": [one], "runtimes": {"claude": {"claude_bin": "two"}}},
        )


@pytest.mark.parametrize(("mode", "identity"), [("owned", "owner"), ("shared", "peer")])
def test_grant_matches_binding_and_is_unique(mode, identity):
    rev = {"Repo": "a" * 64}
    methods = ("bridge.ping", "runtime.list")
    b, g = tool.grant_pair(identity, "owner", mode, rev, methods)
    b2, _ = tool.grant_pair(identity, "owner", mode, rev, methods)
    assert b["bridge_mode"] == mode
    assert b["instance_id"] == g["core_id"] == identity
    assert b["key_id"] == g["key_id"] and b["secret_hex"] == g["secret_hex"]
    assert b["workdirs"] == g["workdirs"]
    assert b["secret_hex"] != b2["secret_hex"] and len(b["secret_hex"]) == 64


def test_managed_grant_pair_uses_owner_identity_and_native_root_pins():
    revisions = {"Repo": "a" * 64}
    pins = {"Repo": "b" * 64}
    generation = "c" * 32
    methods = ("bridge.ping", "runtime.list")
    binding, grant = tool.managed_grant_pair("owner", "owner", revisions, methods, pins, generation)
    assert binding["schema_version"] == 2 and binding["generation"] == generation
    assert binding["key_id"] == grant["key_id"]
    assert binding["secret_hex"] == grant["secret_hex"]
    assert binding["workdirs"] == [{"alias": "Repo", "policy_sha256": revisions["Repo"]}]
    assert grant["workdirs"] == [{**binding["workdirs"][0], "root_sha256": pins["Repo"]}]
    for core_id, roots, gen in (
        ("peer", pins, generation),
        ("owner", {}, generation),
        ("owner", {"Repo": "not-a-digest"}, generation),
        ("owner", pins, "invalid"),
    ):
        with pytest.raises(tool.Refusal):
            tool.managed_grant_pair(core_id, "owner", revisions, methods, roots, gen)


@pytest.mark.parametrize("mode", ["owned", "shared"])
def test_managed_controller_worker_protocol_stages_blocked_native_owner(tmp_path, mode):
    import json
    import os
    import subprocess
    import sys

    from serverfs_mcp.native_endpoint import current_user_sid
    from serverfs_mcp.windows_private_artifacts import protect_new_file
    from serverfs_mcp.windows_v25.bridge_resources import WindowsBridgeResources

    if sys.platform != "win32":
        pytest.skip("native Windows private owner worker required")
    bridge = Path(__file__).resolve().parents[1] / "agent_bridge"
    worker = bridge / ".venv/Scripts/python.exe"
    if not worker.is_file():
        pytest.skip("Bridge dev interpreter required")
    owner = tmp_path.resolve() / "owner"
    sid = current_user_sid()
    for directory in (owner, owner / "state", owner / "locks"):
        directory.mkdir()
        protect_new_file(directory, sid)
    root = tmp_path.resolve() / "repo"
    root.mkdir()
    generation = "c" * 32
    document = {
        "bridge_id": "owner",
        "core_grants_enabled": True,
        "lease_key": "alias",
        "socket_path": WindowsBridgeResources(sid, "owner").pipe_name,
        "state_dir": str(owner / "state"),
        "lock_dir": str(owner / "locks"),
        "allowed_peer_sid": sid,
        "enable_fake_runtime": True,
        "managed_generation": generation,
        "workdirs": [
            {
                "alias": "Repo",
                "host_path": str(root),
                "read_only": True,
                "agent_mode": "review",
                "agent_runtimes": ["fake"],
            }
        ],
    }
    config = owner / "bridge.json"
    config.write_bytes(tool.json_bytes(document))
    protect_new_file(config, sid)

    def invoke(code, payload=b""):
        # Source-tree integration test. The production worker_call uses -I
        # and the pinned installed runtime, not this developer PYTHONPATH.
        return subprocess.run(
            [str(worker), "-B", "-c", code, str(config)],
            input=payload,
            capture_output=True,
            timeout=20,
            env={**os.environ, "PYTHONPATH": str(bridge / "src")},
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

    measured = invoke(tool._MANAGED_DIGEST)
    assert measured.returncode == 0, "native root measurement failed"
    measurement = json.loads(measured.stdout)["Repo"]
    ids = ("owner",) if mode == "owned" else ("alpha", "beta")
    pairs = [
        tool.managed_grant_pair(
            core_id,
            "owner",
            {"Repo": measurement["revision"]},
            ("bridge.ping",),
            {"Repo": measurement["root"]},
            generation,
            mode=mode,
        )
        for core_id in ids
    ]
    bindings, grants = zip(*pairs, strict=True)
    assert len({b["key_id"] for b in bindings}) == len(ids)
    assert len({b["secret_hex"] for b in bindings}) == len(ids)
    assert all(b["bridge_mode"] == mode and b["generation"] == generation for b in bindings)
    envelope = {
        "schema_version": 3,
        "bridge_id": "owner",
        "generation": generation,
        "grants": list(grants),
    }
    command = tool._MANAGED_PROVISION if mode == "owned" else tool._MANAGED_SHARED_PROVISION
    staged = invoke(command, tool.json_bytes(envelope))
    assert staged.returncode == 0 and staged.stdout.strip() == b"VERIFIED"
    ledger = json.loads((owner / "owner-scope.json").read_text())
    installation = json.loads((owner / "owner-installation.json").read_text())
    journal = json.loads((owner / "state/activation.json").read_text())
    assert ledger["prepared_generation"] == generation
    credentials = [installation] if mode == "owned" else installation["credentials"]
    assert {c["core_id"]: c["secret_hex"] for c in credentials} == {
        b["instance_id"]: b["secret_hex"] for b in bindings
    }
    assert journal["phase"] == "blocked"
    assert invoke(command, tool.json_bytes(envelope)).returncode != 0


def test_native_render_uses_named_resources_and_flat_runtime(tmp_path):
    request = {
        "workdirs": [workdir(runtimes=("claude",))],
        "runtimes": {"claude": {"enabled": True, "use_proxy": False}},
    }
    actual = tool.render_bridge(request, "owner", "sid", tmp_path, "pipe")
    assert actual["bridge_id"] == "owner" and actual["socket_path"] == "pipe"
    assert actual["core_grants_enabled"] is True and actual["lease_key"] == "alias"
    assert actual["claude"] == request["runtimes"]["claude"]
    assert "runtimes" not in actual and actual["enable_fake_runtime"] is False


def test_explicit_proxy_policy_is_preserved_by_named_renderer(tmp_path):
    request = {
        "workdirs": [workdir(runtimes=("claude",))],
        "runtimes": {"claude": {"enabled": True, "use_proxy": True}},
    }
    actual = tool.render_bridge(request, "owner", "sid", tmp_path, "pipe")
    assert actual["claude"]["use_proxy"] is True
    assert "proxy" not in actual  # endpoint arrives only over the private bootstrap


def test_private_proxy_source_refuses_new_peer_and_checkout_roots(tmp_path, monkeypatch):
    from serverfs_mcp import windows_cloudflare_security
    from serverfs_mcp.windows_v25 import storage

    monkeypatch.setattr(windows_cloudflare_security, "_no_reparse_components", lambda p: None)
    monkeypatch.setattr(storage, "check_private", lambda *a, **kw: None)
    checkout = tmp_path / "checkout"
    script = checkout / "deployment/windows/configure-v25-private.py"
    script.parent.mkdir(parents=True)
    script.touch()
    monkeypatch.setattr(tool, "__file__", str(script))
    new_root = tmp_path / "new"
    peer_root = tmp_path / "existing"
    private = tmp_path / "private"
    for directory in (new_root, peer_root, private):
        directory.mkdir()
    raw = b"SERVERFS_AGENT_PROXY_URL=http://127.0.0.1:20170\n"
    for root in (new_root, peer_root, checkout, private):
        (root / "source.env").write_bytes(raw)

    for root in (new_root, peer_root, checkout):
        with pytest.raises(tool.Refusal, match="outside exposed workdirs and checkout"):
            tool.read_private_proxy_source(root / "source.env", [new_root, peer_root], "synthetic")
    normalized = tool.read_private_proxy_source(
        private / "source.env", [new_root, peer_root], "synthetic"
    )
    assert normalized.startswith(raw)
    (private / "source.env").write_bytes(b"x" * 4097)
    with pytest.raises(tool.Refusal, match="oversized"):
        tool.read_private_proxy_source(private / "source.env", [new_root, peer_root], "synthetic")


def test_private_root_boundary(tmp_path):
    home = tmp_path / "ServerFS"
    workdir = home / "v25/instances/alpha/workdirs/Repo"
    workdir.mkdir(parents=True)
    private = home / "v25/instances/alpha/services"
    private.mkdir()
    external = tmp_path / "other"
    external.mkdir()
    tool.disjoint_private_roots([workdir, external], home)
    for forbidden in (tmp_path, home, private, workdir.parent.parent):
        with pytest.raises(tool.Refusal):
            tool.disjoint_private_roots([forbidden], home)


def test_create_only_refuses_existing_bytes(tmp_path):
    path = tmp_path / "secret"
    path.write_bytes(b"keep")
    with pytest.raises(tool.Refusal):
        tool.absent(path)
    assert path.read_bytes() == b"keep"
