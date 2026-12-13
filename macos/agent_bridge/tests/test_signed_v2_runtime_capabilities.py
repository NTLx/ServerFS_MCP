"""Signed runtime negotiation never confuses a provider name with retry authority."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from serverfs_agent_bridge.adapters import FakeAdapter
from serverfs_agent_bridge.adapters.codex import CodexAdapter
from serverfs_agent_bridge.config import CodexSettings
from serverfs_agent_bridge.core_grants import CoreGrant, core_workdir_policy_digest
from serverfs_agent_bridge.models import AgentMode, RuntimeInfo
from serverfs_agent_bridge.policy import PolicyRegistry
from test_codex_identity import Connection
from test_core_grants_protocol import _dispatch, _server, _signed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "accepted",
        "missing-identity",
        "unavailable",
        "proxy",
        "review-only",
        "no-submit-grant",
        "submit-revoked",
        "list-revoked",
        "policy-changed",
        "policy-removed",
        "key-rotated",
        "key-revoked-restored",
        "same-key-refresh",
    ],
)
async def test_signed_runtime_advertisement_is_scoped(tmp_path: Path, monkeypatch, case):
    server, store = _server(tmp_path)
    service = server.service
    policy = replace(service.policies.get("Repo"), runtimes=frozenset({"codex"}))
    if case == "review-only":
        policy = replace(policy, mode=AgentMode.REVIEW)
    service.policies = PolicyRegistry([policy])
    revision = core_workdir_policy_digest(policy)
    verifier = server.core_grant_verifier
    methods = frozenset({"runtime.list", "task.submit"})
    if case == "no-submit-grant":
        methods = frozenset({"runtime.list"})
    grant = CoreGrant("alpha", "key-a", bytes(range(32)), (("Repo", revision),), methods)
    verifier.replace_grants((grant,))

    home = tmp_path / "codex-home"
    home.mkdir()
    adapter = CodexAdapter(
        CodexSettings(enabled=True, codex_home=home, use_proxy=(case == "proxy")),
        state_dir=tmp_path / "state",
    )
    service.adapters = {"codex": adapter, "fake": FakeAdapter()}
    observed = []

    async def probe():
        return RuntimeInfo(name="codex", available=case != "unavailable")

    class Wire(Connection):
        async def connect(self):
            observed.append(self)

        async def close(self):
            pass

        async def request(self, method, params):
            if method == "account/read" and self.account_reads == 0:
                if case == "submit-revoked":
                    verifier.replace_grants((replace(grant, methods=frozenset({"runtime.list"})),))
                elif case == "list-revoked":
                    verifier.replace_grants(())
                elif case == "policy-changed":
                    service.policies = PolicyRegistry([replace(policy, mode=AgentMode.REVIEW)])
                elif case == "policy-removed":
                    service.policies = PolicyRegistry([])
                elif case == "key-rotated":
                    verifier.replace_grants((replace(grant, secret=bytes(range(32, 64))),))
                elif case == "key-revoked-restored":
                    verifier.replace_grants(())
                    verifier.replace_grants((grant,))
                elif case == "same-key-refresh":
                    verifier.replace_grants((replace(grant),))
            return await super().request(method, params)

    def wire():
        conn = Wire(home)
        if case == "missing-identity":
            conn.account["userId"] = None
        return conn

    out_of_scope_probes = []

    async def forbidden_probe():
        out_of_scope_probes.append(True)
        raise AssertionError("outside-scope runtime must not be probed")

    monkeypatch.setattr(service.adapters["fake"], "probe", forbidden_probe)
    monkeypatch.setattr(adapter, "probe", probe)
    monkeypatch.setattr(adapter, "_new_unix_connection", wire)
    try:
        response = await _dispatch(server, _signed(server))
        if case in (
            "list-revoked",
            "policy-changed",
            "policy-removed",
            "key-rotated",
            "key-revoked-restored",
        ):
            assert response["error"]["code"] == "CORE_NOT_AUTHORIZED"
        else:
            assert response["ok"], response
            result = response["result"]
            assert [row["name"] for row in result["runtimes"]] == ["codex"]
            assert all("signed_v2_idempotency" not in row for row in result["runtimes"])
            if case in ("accepted", "same-key-refresh"):
                assert result["signed_v2_capabilities"] == {
                    "codex": {"signed_v2_idempotency": True}
                }
            else:
                assert "signed_v2_capabilities" not in result
        assert len(observed) == int(
            case
            in (
                "accepted",
                "missing-identity",
                "submit-revoked",
                "list-revoked",
                "policy-changed",
                "policy-removed",
                "key-rotated",
                "key-revoked-restored",
                "same-key-refresh",
            )
        )
        if observed:
            assert all(
                method
                in {"account/read", "config/read", "configRequirements/read", "modelProvider/list"}
                for method, _ in observed[0].calls
            )
        with store._connect() as con:
            assert con.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0
        assert not out_of_scope_probes
        assert "synthetic-user" not in str(response)
        assert str(home) not in str(response)
        assert "signed_v2_continuation" not in str(response)
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_v1_catalog_has_no_v2_negotiation(tmp_path: Path, monkeypatch):
    server, _ = _server(tmp_path, v2_only=False)
    service = server.service
    adapter = CodexAdapter(
        CodexSettings(enabled=True, codex_home=tmp_path), state_dir=tmp_path / "state"
    )
    service.adapters = {"codex": adapter}

    async def probe():
        return RuntimeInfo(name="codex", available=True)

    def forbidden():
        raise AssertionError("v1 must not run identity negotiation")

    monkeypatch.setattr(adapter, "probe", probe)
    monkeypatch.setattr(adapter, "_new_unix_connection", forbidden)
    try:
        result = await server._dispatch("runtime.list", {})
        assert result["runtimes"][0]["name"] == "codex"
        assert "signed_v2_capabilities" not in result
    finally:
        await service.close()
