"""Signed discovery must scope provider probes and recheck current authorization."""

from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest

from serverfs_agent_bridge.adapters.fake import FakeAdapter
from serverfs_agent_bridge.models import RuntimeInfo
from serverfs_agent_bridge.policy import PolicyRegistry
from test_core_retry_admission import signed_fixture
from test_runtime_reliability import make_service


def fixture(tmp_path):
    service = make_service(tmp_path)
    request, dispatch, verifier = signed_fixture(service, tmp_path, include_verifier=True)
    grants = tuple(
        replace(g, methods=g.methods | {"runtime.models"}) for g in verifier._grants.values()
    )
    verifier.replace_grants(grants)
    return service, request, dispatch, verifier, grants


@pytest.mark.asyncio
async def test_plain_model_catalog_and_scope(tmp_path, monkeypatch):
    service, request, dispatch, _, _ = fixture(tmp_path)
    calls = []
    adapter = service.adapters["fake"]
    other = FakeAdapter()
    service.adapters["other"] = other

    async def models():
        calls.append("models")
        return {"runtime": "fake", "status": "ok", "models": []}

    async def forbidden_probe():
        calls.append("outside-probe")
        return RuntimeInfo(name="other", available=True)

    monkeypatch.setattr(adapter, "list_models", models)
    monkeypatch.setattr(other, "probe", forbidden_probe)
    try:
        plain = await dispatch(request(1, method="runtime.models", runtime="fake"))
        assert plain["ok"], plain
        assert plain["result"]["runtime"] == "fake"
        assert calls == ["models"]
        foreign = await dispatch(
            request(2, method="runtime.models", runtime="other", task_prompt="synthetic")
        )
        assert foreign["error"]["code"] == "CORE_NOT_AUTHORIZED", foreign
        assert calls == ["models"]
        malformed = await dispatch(
            request(3, method="runtime.models", runtime="fake", path="child")
        )
        assert malformed["error"]["code"] == "INVALID_REQUEST", malformed
        assert calls == ["models"]
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_model_outside_scope_never_probed(tmp_path, monkeypatch):
    service, request, dispatch, _, _ = fixture(tmp_path)
    observed = []
    other = FakeAdapter()
    service.adapters["other"] = other

    async def forbidden_probe():
        observed.append(True)
        return RuntimeInfo(name="other", available=True)

    monkeypatch.setattr(other, "probe", forbidden_probe)
    try:
        result = await dispatch(
            request(1, method="runtime.models", runtime="other", task_prompt="synthetic")
        )
        assert not observed
        assert result["error"]["code"] == "CORE_NOT_AUTHORIZED"
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_runtime_catalog_does_not_probe_other_workdirs(tmp_path, monkeypatch):
    service, request, dispatch, _, _ = fixture(tmp_path)
    observed = []
    other = FakeAdapter()
    service.adapters["other"] = other

    async def forbidden_probe():
        observed.append(True)
        return RuntimeInfo(name="other", available=True)

    monkeypatch.setattr(other, "probe", forbidden_probe)
    try:
        result = await dispatch(request(1, method="runtime.list"))
        assert result["ok"], result
        assert [row["name"] for row in result["result"]["runtimes"]] == ["fake"]
        assert not observed
        assert "signed_v2_capabilities" not in result["result"]
    finally:
        await service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["runtime.list", "runtime.models"])
@pytest.mark.parametrize(
    "change", ["rotate", "remove", "readd", "remove-method", "policy-removed", "refresh"]
)
async def test_discovery_rechecks_grant_after_provider_await(tmp_path, monkeypatch, method, change):
    service, request, dispatch, verifier, grants = fixture(tmp_path)
    adapter = service.adapters["fake"]
    owner = next(g for g in grants if g.core_id == "alpha")
    peers = tuple(g for g in grants if g.core_id != "alpha")
    observed = []

    async def change_grant():
        await asyncio.sleep(0)
        observed.append(True)
        if change == "rotate":
            verifier.replace_grants((*peers, replace(owner, secret=b"Z" * 32)))
        elif change == "remove":
            verifier.replace_grants(peers)
        elif change == "readd":
            verifier.replace_grants(peers)
            verifier.replace_grants(grants)
        elif change == "remove-method":
            verifier.replace_grants((*peers, replace(owner, methods=owner.methods - {method})))
        elif change == "policy-removed":
            service.policies = PolicyRegistry([])
        else:
            verifier.replace_grants(grants)

    original_probe = adapter.probe

    async def probe():
        result = await original_probe()
        await change_grant()
        return result

    async def models():
        await change_grant()
        return {"runtime": "fake", "status": "ok", "models": []}

    if method == "runtime.list":
        monkeypatch.setattr(adapter, "probe", probe)
    else:
        monkeypatch.setattr(adapter, "list_models", models)
    try:
        kwargs = {"runtime": "fake"} if method == "runtime.models" else {}
        envelope = request(1, method=method, **kwargs)
        response = await dispatch(envelope)
        assert observed == [True], response
        if change == "refresh":
            assert response["ok"], response
        else:
            assert response["error"]["code"] == "CORE_NOT_AUTHORIZED", response
            assert "result" not in response
        assert (await dispatch(envelope))["error"]["code"] == "CORE_NOT_AUTHORIZED"
    finally:
        await service.close()
