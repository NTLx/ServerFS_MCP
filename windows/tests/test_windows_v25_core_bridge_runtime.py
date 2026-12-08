"""Synthetic Windows v25 Core owner -> independent Bridge client wiring.

No process, native Core listener, real Bridge IPC, Task Scheduler, endpoint or
credential access. The real CLI parser and main dispatch are exercised;
only the final serve handler is replaced by a recording fake.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from serverfs_mcp.windows_v25 import runtime
from test_windows_v25_core_bridge_binding import _fixtures


def _require_private_owner_fixture(state, sid):
    """Classify the hosted administrator's known refusal, not a native pass."""
    import os

    from serverfs_mcp.windows_cloudflare_security import (
        _read_windows_file_sddl,
        _sddl_sections,
    )
    from serverfs_mcp.windows_v25 import storage

    if (
        os.environ.get("GITHUB_ACTIONS") == "true"
        and os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
        and sid.endswith("-500")
    ):
        owner = _sddl_sections(_read_windows_file_sddl(state).strip()).get("O")
        if owner in {"BA", "S-1-5-32-544"} and owner != sid:
            with pytest.raises(storage.StorageError, match="owner/DACL is unverified"):
                storage.check_private(state, directory=True, sid=sid)
            pytest.skip("hosted administrator private-owner refusal; ordinary user required")
    storage.check_private(state, directory=True, sid=sid)


def _run(tmp_path: Path, monkeypatch, *, with_bridge: bool, env=None, auth=None):
    from serverfs_mcp import cli, native_config
    from serverfs_mcp.windows_v25 import core_bridge_binding, isolation, readiness, storage

    core, peer, doc = _fixtures(tmp_path)
    state = []
    workdirs = [SimpleNamespace(alias="Repo")]
    wiring = object()

    monkeypatch.setattr(
        runtime,
        "_core_configuration",
        lambda _: (
            tmp_path / "policy" / "serverfs.toml",
            {"SERVERFS_HTTP_API_KEY": "synthetic", **(auth or {})},
        ),
    )
    monkeypatch.setattr(
        native_config,
        "load_native_config",
        lambda _: (workdirs, SimpleNamespace(bridge_required=with_bridge, log_level="INFO")),
    )

    class FakeBinding:
        managed_generation = None

        def build_wiring(self, *, log_level):
            state.append(("build-wiring", log_level))
            return wiring

    def load_binding(_core, actual_workdirs):
        assert _core == core and actual_workdirs == workdirs
        state.append("load-binding")
        return FakeBinding()

    monkeypatch.setattr(core_bridge_binding, "load_native_core_bridge_binding", load_binding)
    monkeypatch.setattr(isolation, "assert_core_isolation", lambda *_args: None)
    monkeypatch.setattr(storage, "core_inventory", lambda: ())
    monkeypatch.setattr(storage, "root", lambda iid=None: tmp_path / "instances" / str(iid))
    monkeypatch.setattr(readiness, "publish", lambda _core: state.append("publish"))
    monkeypatch.setattr(runtime.os, "environ", {"PATH": "synthetic", **(env or {})})
    captured = []

    def fake_serve(args, *, agent_wiring_override=None, managed_admission_check=None):
        assert managed_admission_check is None
        captured.append((args, agent_wiring_override))
        return 0

    monkeypatch.setattr(cli, "cmd_serve", fake_serve)
    return runtime.run_core(core), state, captured, wiring


def test_nondefault_agent_core_injects_v2_client_without_env_credentials(tmp_path, monkeypatch):
    result, state, cli_calls, wiring = _run(tmp_path, monkeypatch, with_bridge=True)
    assert result == 0
    assert state == ["load-binding", ("build-wiring", "INFO"), "publish"]
    assert len(cli_calls) == 1
    args, supplied_wiring = cli_calls[0]
    assert args.command == "serve"
    assert args.transport == "streamable-http"
    assert args.config == tmp_path / "policy" / "serverfs.toml"
    assert supplied_wiring is wiring
    assert "synthetic" not in repr(supplied_wiring)


def test_nondefault_file_only_core_reuses_unmodified_v1_cli_signature(tmp_path, monkeypatch):
    result, state, cli_calls, wiring = _run(tmp_path, monkeypatch, with_bridge=False)
    assert result == 0
    assert state == ["publish"]
    assert len(cli_calls) == 1
    args, supplied_wiring = cli_calls[0]
    assert args.command == "serve"
    assert args.transport == "streamable-http"
    assert args.config == tmp_path / "policy" / "serverfs.toml"
    assert supplied_wiring is None


@pytest.mark.parametrize("with_bridge", [False, True])
@pytest.mark.parametrize(
    "stored,ambient", [("true", "false"), ("false", "true"), ("true", None), ("false", None)]
)
def test_private_core_metrics_setting_overrides_ambient(
    tmp_path, monkeypatch, with_bridge, stored, ambient
):
    flag = "SERVERFS_OTEL_METRICS_ENABLED"
    env = {} if ambient is None else {flag: ambient}
    result, _, _, _ = _run(
        tmp_path, monkeypatch, with_bridge=with_bridge, env=env, auth={flag: stored}
    )
    assert result == 0
    assert runtime.os.environ[flag] == stored
    assert flag not in runtime._minimal_env(openai=False)
    assert flag not in runtime._minimal_env(openai=True)


@pytest.mark.parametrize("with_bridge", [False, True])
@pytest.mark.parametrize("value", [None, " true ", "YES", "1", "on", "false", "invalid"])
def test_managed_core_preserves_only_explicit_metrics_opt_in(
    tmp_path, monkeypatch, with_bridge, value
):
    from opentelemetry import metrics

    from serverfs_mcp import otel_metrics
    from test_otel_metrics import Recorder

    flag = "SERVERFS_OTEL_METRICS_ENABLED"
    env = {
        "OTEL_EXPORTER_OTLP_HEADERS": "synthetic-private-exporter",
        "OTEL_EXPORTER_OTLP_ENDPOINT": "https://example.invalid",
        "OTEL_METRICS_EXPORTER": "otlp",
        "SERVERFS_HTTP_API_KEY": "ambient-key-must-not-win",
        "SERVERFS_AGENT_PROXY_URL": "synthetic-private-proxy",
        "CONTROL_PLANE_API_KEY": "synthetic-private-control",
        "SERVERFS_OTEL_UNRECOGNIZED": "true",
    }
    if value is not None:
        env[flag] = value
    recorder = Recorder()
    otel_metrics._instruments.cache_clear()
    monkeypatch.setattr(metrics, "get_meter", lambda name: recorder)
    try:
        result, _, _, _ = _run(tmp_path, monkeypatch, with_bridge=with_bridge, env=env)
        assert result == 0
        enabled = value is not None and value.strip().lower() in {"true", "yes", "1", "on"}
        assert runtime.os.environ.get(flag) == ("true" if enabled else None)
        assert runtime.os.environ["SERVERFS_HTTP_API_KEY"] == "synthetic"
        assert not set(env).intersection(runtime.os.environ) - {flag, "SERVERFS_HTTP_API_KEY"}
        otel_metrics.observe_tool("read_text_file", 12, True)
        assert len(recorder.rows) == (2 if enabled else 0)
        for _, _, _, labels in recorder.rows:
            assert labels == {"tool": "read_text_file", "outcome": "success"}
        assert flag not in runtime._minimal_env(openai=False)
        assert flag not in runtime._minimal_env(openai=True)
    finally:
        otel_metrics._instruments.cache_clear()


@pytest.mark.parametrize("phase", ["applied", "blocked", "denied", "changed"])
def test_managed_core_requires_exact_owner_gate_and_signed_ping(tmp_path, monkeypatch, phase):
    import hashlib

    from serverfs_mcp import managed_activation
    from serverfs_mcp.native_endpoint import current_user_sid
    from serverfs_mcp.windows_private_artifacts import protect_new_file
    from serverfs_mcp.windows_v25 import storage

    state = tmp_path.resolve() / "owner" / "state"
    state.parent.mkdir()
    state.mkdir()
    sid = current_user_sid()
    protect_new_file(state.parent, sid)
    protect_new_file(state, sid)
    _require_private_owner_fixture(state, sid)
    generation = "a" * 32
    revision = hashlib.sha256(
        b"serverfs-owner-generation-v1\0" + bytes.fromhex(generation)
    ).hexdigest()
    transaction = "b" * 32
    with managed_activation.hold_activation(state, sid=sid) as write:
        write(
            managed_activation.ActivationRecord(
                "blocked" if phase == "blocked" else "applied", revision, transaction
            )
        )
    manifest = SimpleNamespace(instance_id="owner", sid=sid)
    binding = SimpleNamespace(
        bridge_mode="owned",
        bridge_id="owner",
        managed_generation=generation,
        policy_revisions=(("Repo", "c" * 64), ("Other", "d" * 64)),
    )
    monkeypatch.setattr(storage, "home", lambda *_: state.parent)
    calls = []

    class Client:
        async def call(self, method, params):
            calls.append((method, params))
            if phase == "changed":
                with managed_activation.hold_activation(state, sid=sid) as write:
                    write(managed_activation.ActivationRecord("blocked", revision, "e" * 32))
            return {"status": "denied" if phase == "denied" else "ok"}

    if phase == "applied":
        runtime._require_managed_core_peer_ready(manifest, binding, (object(), Client()))
        assert calls == [
            ("bridge.ping", {"workdir": "Repo"}),
            ("bridge.ping", {"workdir": "Other"}),
        ]
    else:
        with pytest.raises((runtime.RuntimeErrorV25, managed_activation.ActivationError)):
            runtime._require_managed_core_peer_ready(manifest, binding, (object(), Client()))
        if phase == "blocked":
            assert not calls


def test_managed_shared_core_uses_probe_token_only_for_pending_owner_commit(tmp_path, monkeypatch):
    import hashlib

    from serverfs_mcp import managed_activation
    from serverfs_mcp.native_endpoint import current_user_sid
    from serverfs_mcp.windows_private_artifacts import protect_new_file
    from serverfs_mcp.windows_v25 import storage

    state = tmp_path.resolve() / "bridge" / "state"
    state.parent.mkdir()
    state.mkdir()
    sid = current_user_sid()
    protect_new_file(state.parent, sid)
    protect_new_file(state, sid)
    _require_private_owner_fixture(state, sid)
    generation = "a" * 32
    revision = hashlib.sha256(
        b"serverfs-owner-generation-v1\0" + bytes.fromhex(generation)
    ).hexdigest()
    transaction = "b" * 32
    manifest = SimpleNamespace(instance_id="core-a", sid=sid)
    binding = SimpleNamespace(
        bridge_mode="shared",
        bridge_id="bridge-a",
        managed_generation=generation,
        policy_revisions=(("Repo", "c" * 64), ("Other", "d" * 64)),
    )
    monkeypatch.setattr(storage, "home", lambda *_: state.parent)
    calls = []

    class Client:
        async def call(self, method, params):
            calls.append((method, params))
            return {"status": "ok"}

    with managed_activation.hold_activation(state, sid=sid) as write:
        write(managed_activation.ActivationRecord("blocked", revision, transaction))
        write(managed_activation.ActivationRecord("authorized", revision, transaction))
        managed_activation.ensure_shared_commit_required(state, sid=sid)
        managed_activation.write_shared_commit(
            state,
            managed_activation.SharedCommitRecord("pending", revision, ("core-a",), transaction),
            sid=sid,
        )
        token = managed_activation.write_shared_probe_token(state, transaction, sid=sid)

        runtime._require_managed_core_peer_ready(manifest, binding, (object(), Client()))
        assert calls == [
            ("bridge.ping", {"workdir": "Repo", "managed_probe_token": token}),
            ("bridge.ping", {"workdir": "Other", "managed_probe_token": token}),
        ]

        write(managed_activation.ActivationRecord("applied", revision, transaction))
        managed_activation.write_shared_commit(
            state,
            managed_activation.SharedCommitRecord("committed", revision, ("core-a",), transaction),
            sid=sid,
        )
        calls.clear()
        runtime._require_managed_core_peer_ready(manifest, binding, (object(), Client()))
        assert calls == [
            ("bridge.ping", {"workdir": "Repo"}),
            ("bridge.ping", {"workdir": "Other"}),
        ]
