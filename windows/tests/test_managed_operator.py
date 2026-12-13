"""Local management CLI contract; platform adapters are independently tested."""

import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from referencing import Registry, Resource

from serverfs_mcp.managed_activation import ActivationBusy, ActivationChanged, ActivationFailed
from serverfs_mcp.managed_operator import (
    OperatorRefusal,
    _empty_task_diagnostics,
    capability_diff_result,
    observe_task_diagnostics,
    preview_result,
    run_operator,
    support_bundle_result,
)
from serverfs_mcp.native_config import NativeConfigError

REVISION = "a" * 64


def _validate_v029_contract(schema_name: str, document: dict) -> None:
    contract_root = Path(__file__).resolve().parents[2] / "contracts" / "v0.29.0"
    schemas = {
        name: json.loads((contract_root / name).read_text(encoding="utf-8"))
        for name in (
            "configuration-preview.schema.json",
            "support-bundle.schema.json",
        )
    }
    registry = Registry().with_resources(
        (schema["$id"], Resource.from_contents(schema)) for schema in schemas.values()
    )
    schema = schemas[schema_name]
    Draft202012Validator.check_schema(schema)
    Draft202012Validator(schema, registry=registry).validate(document)


class Backend:
    bridge_mode = "disabled"
    bridge_id = None

    def __init__(self):
        self.observation = {
            "configured_revision": REVISION,
            "effective_revision": REVISION,
            "configuration_state": "applied",
            "component_state": "ready",
        }
        self.calls = []

    def config_path(self):
        return Path.cwd() / "serverfs.toml"

    def status(self):
        self.calls.append("status")
        return self.observation

    def validate(self):
        self.calls.append("validate")
        return self.observation

    def preview(self):
        self.calls.append("preview")
        return preview_result("fixture", self.observation, container_action="none")

    def restart(self):
        self.calls.append("restart")
        return {"effective_revision": REVISION, "configuration_changed": False}


def invoke(backend, operation, capsys, target="fixture"):
    code = run_operator(lambda _: backend, [operation, "--instance", target, "--json"])
    output = capsys.readouterr()
    assert not output.err
    return code, json.loads(output.out)


def test_preview_is_read_only_and_redacts_revision_values(capsys):
    backend = Backend()
    code, result = invoke(backend, "preview", capsys)

    assert code == 0
    assert result["outcome"] == "ok"
    assert result["configured_matches_effective"] is True
    assert result["change_detected"] is False
    assert result["restart_required"] is False
    assert result["affected_components"] == []
    assert backend.calls == ["preview"]
    assert REVISION not in json.dumps(result)
    _validate_v029_contract("configuration-preview.schema.json", result)


def test_preview_reports_known_and_unknown_impact_without_guessing():
    pending = preview_result(
        "fixture",
        {
            "configured_revision": "b" * 64,
            "effective_revision": REVISION,
            "configuration_state": "pending",
            "component_state": "ready",
        },
        container_action="recreate",
    )
    assert pending["change_detected"] is True
    assert pending["restart_required"] is True
    assert pending["container_recreation_required"] is True
    assert pending["affected_components"] == ["core"]

    unknown = preview_result(
        "fixture",
        {"configuration_state": "unknown", "component_state": "unknown"},
        container_action="unknown",
    )
    assert unknown["change_detected"] is None
    assert unknown["restart_required"] is None
    assert unknown["impact_known"] is False
    assert unknown["container_recreation_required"] is None

    owner = preview_result(
        "fixture",
        {"configuration_state": "unknown", "component_state": "unknown"},
        container_action="unknown",
        reason_code="OWNER_AUTH_REQUIRED",
    )
    assert owner["owner_authorization_required"] is True
    assert owner["outcome"] == "refused"
    for preview in (pending, unknown, owner):
        _validate_v029_contract("configuration-preview.schema.json", preview)


def test_support_bundle_is_redacted_and_keeps_independent_components_unknown(capsys):
    backend = Backend()
    code, result = invoke(backend, "support-bundle", capsys)

    assert code == 0
    assert result["schema_version"] == 1
    assert result["target_id"] == "fixture"
    assert result["bridge"] == {"mode": "disabled", "availability": "disabled"}
    assert result["connectors"] == {
        "ownership": "independent",
        "availability": "not_checked",
        "process_inventory": "not_checked",
        "processes": [],
    }
    assert result["logs"]["status"] == "omitted"
    assert result["configuration_preview"]["target_id"] == "fixture"
    assert REVISION not in json.dumps(result)
    assert backend.calls == ["preview"]
    _validate_v029_contract("support-bundle.schema.json", result)


def test_support_bundle_collects_native_observations_when_preview_fails(capsys):
    backend = Backend()
    backend.bridge_mode = "owned"
    backend.bridge_id = "owner"
    observed = []

    def fail_preview():
        backend.calls.append("preview")
        raise RuntimeError("private preview failure")

    def support_observations():
        observed.append(True)
        return {
            "source": "windows_task_scheduler",
            "bridge_process": "owner_alive",
            "bridge_admission": "applied",
            "bridge_rpc": "ready",
            "agent_tasks": {
                "availability": "known",
                "active": 1,
                "queued": 0,
                "starting": 0,
                "running": 1,
                "waiting_for_approval": 0,
                "waiting_for_question": 0,
                "pending_interactions": 0,
            },
            "connector_inventory": "known",
            "connectors": [{"provider": "cloudflare", "state": "offline"}],
        }

    backend.preview = fail_preview
    backend.support_observations = support_observations
    code, result = invoke(backend, "support-bundle", capsys)

    assert code == 4
    assert observed == [True]
    assert backend.calls == ["preview"]
    assert result["bridge"] == {"mode": "owned", "availability": "ready"}
    assert result["agent_tasks"] == {
        "availability": "known",
        "active": 1,
        "queued": 0,
        "starting": 0,
        "running": 1,
        "waiting_for_approval": 0,
        "waiting_for_question": 0,
        "pending_interactions": 0,
    }
    assert result["connectors"] == {
        "ownership": "independent",
        "availability": "not_checked",
        "process_inventory": "known",
        "processes": [{"provider": "cloudflare", "state": "offline"}],
    }
    assert "private preview failure" not in json.dumps(result)
    _validate_v029_contract("support-bundle.schema.json", result)


def test_support_bundle_separates_connector_process_observations_from_ingress():
    preview = preview_result(
        "fixture",
        {"configuration_state": "unknown", "component_state": "unknown"},
        container_action="unknown",
    )
    result = support_bundle_result(
        "fixture",
        preview,
        bridge_mode="owned",
        platform_name="linux",
        native_observations={
            "source": "linux_managed",
            "connector_inventory": "known",
            "connectors": [{"provider": "cloudflare", "state": "offline"}],
        },
    )

    assert result["connectors"] == {
        "ownership": "independent",
        "availability": "not_checked",
        "process_inventory": "known",
        "processes": [{"provider": "cloudflare", "state": "offline"}],
    }


def test_support_bundle_bounds_connector_process_observations():
    preview = preview_result(
        "fixture",
        {"configuration_state": "unknown", "component_state": "unknown"},
        container_action="unknown",
    )
    result = support_bundle_result(
        "fixture",
        preview,
        bridge_mode="owned",
        platform_name="linux",
        native_observations={
            "source": "windows_task_scheduler",
            "connector_inventory": "known",
            "connectors": [{"provider": "openai", "state": "running"} for _ in range(17)],
        },
    )

    assert result["connectors"]["process_inventory"] == "truncated"
    assert len(result["connectors"]["processes"]) == 16
    assert result["connectors"]["availability"] == "not_checked"


def test_support_bundle_result_does_not_claim_unobserved_bridge_or_connector_health():
    preview = preview_result(
        "fixture",
        {"configuration_state": "unknown", "component_state": "unknown"},
        container_action="unknown",
    )
    result = support_bundle_result(
        "fixture",
        preview,
        bridge_mode="owned",
        platform_name="linux",
    )

    assert result["bridge"]["availability"] == "not_checked"
    assert result["connectors"]["availability"] == "not_checked"
    assert result["core"]["component_state"] == "unknown"


def test_read_only_verbs(capsys):
    backend = Backend()
    code, result = invoke(backend, "validate", capsys)
    assert code == 0 and result["outcome"] == "ok"
    assert backend.calls == ["validate"]
    assert result["schema_version"] == 1 and result["target_id"] == "fixture"
    assert result["affected_components"] == [{"kind": "core", "id": "fixture"}]
    assert result["components"][0]["state"] == "ready"
    backend.calls.clear()
    code, result = invoke(backend, "status", capsys)
    assert code == 0 and backend.calls == ["status"]
    assert result["affected_components"] == []


def test_config_path_is_local_only(capsys):
    backend = Backend()
    assert run_operator(lambda _: backend, ["config-path", "--instance", "fixture"]) == 0
    assert capsys.readouterr().out.strip() == str(backend.config_path())
    assert backend.calls == []


@pytest.mark.parametrize(
    "error,code,reason",
    [
        (NativeConfigError("secret fixture"), 2, "INVALID_CONFIG"),
        (OperatorRefusal("OWNER_AUTH_REQUIRED"), 3, "OWNER_AUTH_REQUIRED"),
        (ActivationFailed("secret fixture"), 4, "ACTIVATION_FAILED"),
        (ActivationBusy("secret fixture"), 5, "BUSY"),
        (ActivationChanged("secret fixture"), 5, "CONFIG_CHANGED"),
    ],
)
def test_failure_envelope_preserves_observed_old_authority(capsys, error, code, reason):
    backend = Backend()

    def refuse():
        raise error

    backend.restart = refuse
    actual, result = invoke(backend, "restart", capsys)
    assert actual == code and result["reason_code"] == reason
    assert result["effective_revision"] == REVISION
    assert "secret fixture" not in json.dumps(result)


def test_status_cannot_claim_applied_from_disk(capsys):
    backend = Backend()
    backend.observation["component_state"] = "unknown"
    code, result = invoke(backend, "status", capsys)
    assert code == 0
    assert result["configuration_state"] == "unknown"
    assert result["effective_revision"] is None


def test_restart_requires_observed_matching_ready_revision(capsys):
    backend = Backend()
    code, result = invoke(backend, "restart", capsys)
    assert code == 0 and result["configuration_state"] == "applied"
    backend.observation["effective_revision"] = "b" * 64
    code, result = invoke(backend, "restart", capsys)
    assert code == 4 and result["reason_code"] == "GENERATION_MISMATCH"
    backend.observation["configuration_state"] = "pending"
    code, result = invoke(backend, "restart", capsys)
    assert code == 5 and result["reason_code"] == "CONFIG_CHANGED"


def test_missing_explicit_instance_or_legacy_default_refused(capsys):
    backend = Backend()
    code, result = invoke(backend, "status", capsys, target="default")
    assert code == 3 and result["reason_code"] == "COMPONENT_NOT_INSTALLED"
    assert backend.calls == []
    code, result = invoke(backend, "validate", capsys, target="BAD/ID")
    assert code == 2 and result["reason_code"] == "INVALID_CONFIG"


@pytest.mark.parametrize("operation", ["preview", "support-bundle"])
def test_preview_failure_keeps_contract_and_redacts_invalid_target(capsys, operation):
    def absent(_target):
        raise OperatorRefusal("COMPONENT_NOT_INSTALLED")

    for target, expected_code, expected_target, reason in (
        ("fixture", 3, "fixture", "COMPONENT_NOT_INSTALLED"),
        ("/private/secret", 2, "invalid", "INVALID_CONFIG"),
    ):
        code = run_operator(absent, [operation, "--instance", target])
        output = capsys.readouterr()
        result = json.loads(output.out)
        preview = result if operation == "preview" else result["configuration_preview"]
        assert code == expected_code
        assert preview["target_id"] == expected_target
        assert preview["reason_code"] == reason
        assert preview["restart_required"] is None
        assert preview["active_task_conflicts"] == "not_checked"
        assert "/private/secret" not in output.out


def test_preview_never_invents_effective_state_or_task_conflicts():
    result = preview_result(
        "fixture",
        {"configuration_state": "applied", "component_state": "ready"},
        container_action="none",
    )
    assert result["outcome"] == "unknown"
    assert result["configured_matches_effective"] is None
    assert result["restart_required"] is None
    assert result["container_action"] == "unknown"

    result = preview_result(
        "fixture",
        {"configuration_state": "pending", "component_state": "stopped"},
        container_action="recreate",
        reason_code="BUSY",
    )
    assert result["outcome"] == "blocked"
    assert result["active_task_conflicts"] == "not_checked"
    assert result["restart_required"] is None
    assert result["container_recreation_required"] is None

    result = preview_result(
        "fixture",
        {"configuration_state": "invalid", "component_state": "stopped"},
        container_action="create",
    )
    assert result["outcome"] == "refused"
    assert result["reason_code"] == "INVALID_CONFIG"
    assert result["restart_required"] is None


def test_capability_diff_uses_live_effective_projection_and_marks_bridge_impact():
    from types import SimpleNamespace

    candidate = SimpleNamespace(
        settings=SimpleNamespace(bridge_required=True),
        workdirs=(
            SimpleNamespace(
                alias="repo",
                access="read-write",
                read_only=False,
                policy=SimpleNamespace(binary_transfer_enabled=True, repo_ops_enabled=True),
                agent_mode="workspace-write",
                agent_runtimes=frozenset({"codex"}),
            ),
            SimpleNamespace(
                alias="docs",
                access="read-only",
                read_only=True,
                policy=SimpleNamespace(binary_transfer_enabled=False, repo_ops_enabled=False),
                agent_mode="disabled",
                agent_runtimes=frozenset(),
            ),
        ),
    )
    effective = {
        "components": {"agent_bridge": {"configured": True}},
        "capabilities": {
            "filesystem": {"read": True, "write": False, "binary_transfer": False},
            "agent_delegation": {"configured": False},
            "repo_ops": {"configured": False},
        },
        "workdirs": [
            {
                "alias": "repo",
                "access": "read-only",
                "binary_transfer": False,
                "repo_ops": False,
                "agent": {"enabled": False, "mode": "disabled", "runtimes": []},
            },
            {
                "alias": "legacy",
                "access": "read-only",
                "binary_transfer": False,
                "repo_ops": False,
                "agent": {"enabled": False, "mode": "disabled", "runtimes": []},
            },
        ],
    }

    diff = capability_diff_result(candidate, effective)
    assert diff["status"] == "available"
    assert diff["source"] == "authenticated_local_mcp_resource"
    assert diff["direction"] == "effective_to_configured"
    assert diff["added_workdirs"] == ["docs"]
    assert diff["removed_workdirs"] == ["legacy"]
    assert any(
        item["alias"] == "repo" and item["field"] == "agent.mode" for item in diff["changes"]
    )
    assert any(
        item["field"] == "capabilities.filesystem.write"
        and item["before"] is False
        and item["after"] is True
        for item in diff["changes"]
    )
    preview = preview_result(
        "fixture",
        {
            "configuration_state": "pending",
            "component_state": "ready",
            "configured_revision": "b" * 64,
            "effective_revision": "a" * 64,
        },
        container_action="restart",
        capability_diff=diff,
    )
    assert preview["affected_components"] == ["core", "bridge"]
    assert preview["before_after_capability_diff"] == diff
    assert "read-write" in json.dumps(diff)
    assert "/private" not in json.dumps(diff)


@pytest.mark.parametrize(
    ("count", "runtime_changed", "truncated"),
    [(10, False, False), (15, False, True), (15, True, True)],
)
def test_preview_preserves_bridge_impact_when_diff_is_bounded(count, runtime_changed, truncated):
    from types import SimpleNamespace

    def workdir(alias, runtime=None):
        return SimpleNamespace(
            alias=alias,
            access="read-write" if runtime else "read-only",
            policy=SimpleNamespace(binary_transfer_enabled=False, repo_ops_enabled=False),
            agent_mode="workspace-write" if runtime else "disabled",
            agent_runtimes=frozenset({runtime}) if runtime else frozenset(),
        )

    def effective_workdir(alias, runtime=None):
        return {
            "alias": alias,
            "access": "read-write" if runtime else "read-only",
            "binary_transfer": False,
            "repo_ops": False,
            "agent": {
                "enabled": bool(runtime),
                "mode": "workspace-write" if runtime else "disabled",
                "runtimes": [runtime] if runtime else [],
            },
        }

    candidate = SimpleNamespace(
        settings=SimpleNamespace(bridge_required=True),
        workdirs=(
            *(workdir(f"new{i:02d}") for i in range(count)),
            workdir("z", "claude" if runtime_changed else "codex"),
        ),
    )
    effective = {
        "components": {"agent_bridge": {"configured": True}},
        "capabilities": {
            "filesystem": {"read": True, "write": True, "binary_transfer": False},
            "agent_delegation": {"configured": True},
            "repo_ops": {"configured": False},
        },
        "workdirs": [
            *(effective_workdir(f"old{i:02d}") for i in range(count)),
            effective_workdir("z", "codex"),
        ],
    }
    diff = capability_diff_result(candidate, effective)

    assert diff["truncated"] is truncated
    assert diff["change_count"] == count * 14 + int(runtime_changed)
    assert len(diff["changes"]) == min(128, count * 12 + int(runtime_changed))
    assert len(diff["added_workdirs"]) == len(diff["removed_workdirs"]) == count
    result = preview_result(
        "fixture",
        {
            "configuration_state": "pending",
            "component_state": "ready",
            "configured_revision": "b" * 64,
            "effective_revision": REVISION,
        },
        container_action="restart",
        capability_diff=diff,
    )
    assert result["affected_components"] == (["core", "bridge"] if runtime_changed else ["core"])
    if runtime_changed:
        assert {
            "scope": "workdir",
            "alias": "z",
            "field": "agent.runtimes",
            "before": ["codex"],
            "after": ["claude"],
        } in diff["changes"]


def test_preview_defaults_to_unknown_capability_diff_without_live_evidence():
    result = preview_result(
        "fixture",
        {"configuration_state": "unknown", "component_state": "unknown"},
        container_action="unknown",
    )
    assert result["before_after_capability_diff"]["status"] == "not_checked"
    assert result["before_after_capability_diff"]["source"] == "none"
    assert result["before_after_capability_diff"]["changes"] == []


def test_stale_preview_discards_capability_diff():
    result = preview_result(
        "fixture",
        {"configuration_state": "pending", "component_state": "ready"},
        container_action="unknown",
        reason_code="CONFIG_CHANGED",
        capability_diff={"status": "available"},
    )
    assert result["before_after_capability_diff"]["status"] == "not_checked"
    assert result["affected_components"] == []


def test_support_bundle_captures_only_allowlisted_native_evidence(capsys):
    backend = Backend()
    backend.bridge_mode = "owned"
    backend.bridge_id = "bridge"
    backend.support_observations = lambda: {
        "source": "linux_managed",
        "bridge_process": "owner_alive",
        "bridge_admission": "applied",
        "bridge_rpc": "ready",
        "connector_inventory": "known",
        "connectors": [
            {"provider": "cloudflare", "state": "running", "private_path": "/private/secret"},
            {"provider": "openai", "state": "SECRET_TOKEN"},
        ],
        "credential": "SECRET_TOKEN",
    }
    code, result = invoke(backend, "support-bundle", capsys)
    assert code == 0
    assert result["native_observations"] == {
        "runtime_readiness": {"availability": "not_checked", "runtimes": []},
        "guard_presence": {"availability": "not_checked", "checked": None, "present": None},
        "owner_guard_inventory": {
            "availability": "not_checked",
            "configured_alias_count": None,
            "recognized_guard_artifact_count": None,
            "matched_guard_artifact_count": None,
            "unmatched_guard_artifact_count": None,
        },
        "source": "linux_managed",
        "bridge_process": "owner_alive",
        "bridge_admission": "applied",
        "bridge_rpc": "ready",
        "connector_inventory": "known",
        "connectors": [
            {"provider": "cloudflare", "state": "running"},
            {"provider": "openai", "state": "not_verified"},
        ],
        "agent_tasks": {
            "availability": "not_checked",
            "active": None,
            "queued": None,
            "starting": None,
            "running": None,
            "waiting_for_approval": None,
            "waiting_for_question": None,
            "pending_interactions": None,
        },
        "agent_diagnostics": {
            "availability": "not_checked",
            "tasks_sampled": None,
            "tasks_available": None,
            "tasks_not_retained": None,
            "truncated": False,
            "operation_counts": None,
            "operation_duration_seconds": None,
            "lease_outcomes": None,
            "recovery_outcomes": None,
            "terminal_outcomes": None,
        },
    }
    assert "SECRET_TOKEN" not in json.dumps(result)
    assert "/private/secret" not in json.dumps(result)
    assert result["connectors"]["availability"] == "not_checked"
    _validate_v029_contract("support-bundle.schema.json", result)
    assert result["bridge"]["availability"] == "ready"
    assert result["agent_tasks"]["availability"] == "not_checked"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            {"availability": "known", "checked": 2, "present": 1, "payload": "PRIVATE"},
            {"availability": "known", "checked": 2, "present": 1},
        ),
        (
            {"availability": "known", "checked": 1, "present": 2},
            {"availability": "not_verified", "checked": None, "present": None},
        ),
        (
            {"availability": "known", "checked": True, "present": 0},
            {"availability": "not_verified", "checked": None, "present": None},
        ),
        (
            {"availability": "known", "checked": 17, "present": 0},
            {"availability": "not_verified", "checked": None, "present": None},
        ),
        (
            {"availability": "not_applicable", "checked": 1, "present": 1},
            {"availability": "not_applicable", "checked": None, "present": None},
        ),
    ],
)
def test_support_bundle_guard_metadata_is_bounded_and_redacted(raw, expected, capsys):
    backend = Backend()
    backend.support_observations = lambda: {
        "source": "linux_managed",
        "guard_presence": raw,
    }

    code, result = invoke(backend, "support-bundle", capsys)

    assert code == 0
    assert result["native_observations"]["guard_presence"] == expected
    assert "PRIVATE" not in json.dumps(result)


def test_active_task_observation_aggregates_only_allowlisted_counts():
    from serverfs_mcp.managed_operator import observe_active_tasks

    class Client:
        async def call(self, method, params):
            assert method == "task.list"
            assert params["status"] == "active" and params["limit"] == 100
            if params["workdir"] == "docs":
                return {
                    "tasks": [
                        {"task_id": "private-id", "status": "running", "pending_interaction": None},
                        {
                            "task_id": "another-private-id",
                            "status": "waiting_for_approval",
                            "pending_interaction": "approval",
                        },
                    ],
                    "next_cursor": None,
                }
            return {
                "tasks": [
                    {"task_id": "secret", "status": "queued", "pending_interaction": "question"}
                ],
                "next_cursor": None,
            }

    result = observe_active_tasks({"docs": Client(), "repo": Client()}, ["docs", "repo"])
    assert result == {
        "availability": "known",
        "active": 3,
        "queued": 1,
        "starting": 0,
        "running": 1,
        "waiting_for_approval": 1,
        "waiting_for_question": 0,
        "pending_interactions": 2,
    }
    assert "private-id" not in json.dumps(result)
    assert observe_active_tasks({}, [])["availability"] == "not_applicable"


def test_active_task_observation_fails_closed_on_partial_or_invalid_pages():
    from serverfs_mcp.managed_operator import observe_active_tasks

    class Client:
        async def call(self, method, params):
            return {
                "tasks": [{"task_id": "secret", "status": "running", "pending_interaction": None}],
                "next_cursor": "opaque-private-cursor",
            }

    result = observe_active_tasks({"docs": Client()}, ["docs"])
    assert result["availability"] == "truncated"
    assert result["active"] == 1
    assert "opaque-private-cursor" not in json.dumps(result)

    class InvalidClient:
        async def call(self, method, params):
            return {"tasks": [{"status": "unknown"}], "next_cursor": None}

    result = observe_active_tasks({"docs": InvalidClient()}, ["docs"])
    assert result["availability"] == "not_verified"


def test_task_diagnostics_are_core_scoped_bounded_and_redacted():
    class Client:
        def __init__(self):
            self.calls = []

        async def call(self, method, params):
            self.calls.append((method, params))
            if method == "task.list":
                return {
                    "tasks": [
                        {
                            "task_id": "agt_private_1",
                            "workdir": "Repo",
                            "created_at": "2026-12-13T10:00:00+00:00",
                        }
                    ],
                    "next_cursor": None,
                }
            return {
                "catalog_version": 1,
                "disposition": "available",
                "task_id": "agt_private_1",
                "runtime_family": "codex",
                "status": "succeeded",
                "completeness": "complete",
                "operations": [
                    {"kind": "agent.queue_wait", "duration_seconds": 0.5, "sequence": 0},
                    {
                        "kind": "agent.lease_acquire",
                        "duration_seconds": 0.2,
                        "sequence": 1,
                        "outcome": "acquired",
                    },
                    {"kind": "agent.execution", "duration_seconds": 3.0, "sequence": 2},
                ],
                "terminal_seal": {
                    "outcome": "succeeded",
                    "reason_code": "ok",
                    "wall_clock_seconds": 3.7,
                    "terminal_completed_at": 123.0,
                    "completeness": "complete",
                },
                "rollups": {
                    "wall_clock_seconds": 3.7,
                    "accounted_seconds": 3.7,
                    "unaccounted_seconds": 0.0,
                    "active_execution_seconds": 3.0,
                    "external_wait_seconds": 0.0,
                    "acquired_lease_wait_seconds": 0.2,
                },
            }

    client = Client()
    result = observe_task_diagnostics({"Repo": client}, ["Repo"])
    assert result["availability"] == "known"
    assert result["tasks_sampled"] == result["tasks_available"] == 1
    assert result["tasks_not_retained"] == 0
    assert result["operation_counts"]["agent.execution"] == 1
    assert result["operation_duration_seconds"]["agent.execution"] == 3.0
    assert result["lease_outcomes"]["acquired"] == 1
    assert result["terminal_outcomes"]["succeeded"] == 1
    assert client.calls[1] == ("diagnostics.task", {"task_id": "agt_private_1", "workdir": "Repo"})
    assert "agt_private_1" not in json.dumps(result)
    assert "Repo" not in json.dumps(result)


def test_task_diagnostics_partial_and_truncated_states_are_distinct():
    from serverfs_mcp.managed_operator import _safe_task_diagnostics

    class Client:
        async def call(self, method, params):
            if method == "task.list":
                return {
                    "tasks": [
                        {
                            "task_id": "agt_private_1",
                            "workdir": "Repo",
                            "created_at": "2026-12-13T10:00:00+00:00",
                        }
                    ],
                    "next_cursor": "opaque-cursor",
                }
            return {
                "catalog_version": 1,
                "disposition": "not_retained",
                "reason": "evicted",
            }

    result = observe_task_diagnostics({"Repo": Client()}, ["Repo"])
    assert result["availability"] == "partial"
    assert result["tasks_sampled"] == 1
    assert result["tasks_available"] == 0
    assert result["tasks_not_retained"] == 1
    assert result["truncated"] is True
    assert result["operation_counts"] is not None
    sanitized = _safe_task_diagnostics(result)
    assert sanitized["availability"] == "partial"
    assert sanitized["truncated"] is True


def test_task_diagnostics_rejects_malformed_remote_projection():
    class Client:
        async def call(self, method, params):
            if method == "task.list":
                return {
                    "tasks": [
                        {
                            "task_id": "agt_private_1",
                            "workdir": "Repo",
                            "created_at": "2026-12-13T10:00:00+00:00",
                        }
                    ],
                    "next_cursor": None,
                }
            return {
                "catalog_version": 1,
                "disposition": "available",
                "task_id": "agt_private_1",
            }

    result = observe_task_diagnostics({"Repo": Client()}, ["Repo"])
    assert result == _empty_task_diagnostics("not_verified")


def test_task_diagnostics_rejects_mismatched_terminal_seal():
    class Client:
        async def call(self, method, params):
            if method == "task.list":
                return {
                    "tasks": [
                        {
                            "task_id": "agt_private_1",
                            "workdir": "Repo",
                            "created_at": "2026-12-13T10:00:00+00:00",
                        }
                    ],
                    "next_cursor": None,
                }
            return {
                "catalog_version": 1,
                "disposition": "available",
                "task_id": "agt_private_1",
                "runtime_family": "codex",
                "status": "succeeded",
                "completeness": "complete",
                "operations": [],
                "terminal_seal": {
                    "outcome": "failed",
                    "reason_code": "degraded",
                    "wall_clock_seconds": 1.0,
                    "terminal_completed_at": 123.0,
                    "completeness": "complete",
                },
                "rollups": {},
            }

    result = observe_task_diagnostics({"Repo": Client()}, ["Repo"])
    assert result == _empty_task_diagnostics("not_verified")


def test_task_diagnostics_sanitizer_rejects_inconsistent_aggregates():
    from serverfs_mcp.managed_operator import _safe_task_diagnostics

    kinds = (
        "agent.queue_wait",
        "agent.lease_acquire",
        "agent.runtime_start",
        "agent.execution",
        "agent.waiting_external",
        "agent.finalization",
        "agent.recovery",
    )
    valid = {
        "availability": "known",
        "tasks_sampled": 1,
        "tasks_available": 1,
        "tasks_not_retained": 0,
        "truncated": False,
        "operation_counts": {kind: 0 for kind in kinds},
        "operation_duration_seconds": {kind: 0.0 for kind in kinds},
        "lease_outcomes": {"acquired": 0, "busy": 0, "failure": 0},
        "recovery_outcomes": {"success": 0, "failure": 0, "unknown": 0},
        "terminal_outcomes": {
            "cancelled": 0,
            "failed": 0,
            "interrupted": 0,
            "succeeded": 1,
        },
    }
    assert _safe_task_diagnostics(valid) == valid
    assert _safe_task_diagnostics([]) == _empty_task_diagnostics("not_verified")

    inconsistent = json.loads(json.dumps(valid))
    inconsistent["tasks_available"] = 0
    inconsistent["tasks_not_retained"] = 1
    assert _safe_task_diagnostics(inconsistent) == _empty_task_diagnostics("not_verified")

    inconsistent = json.loads(json.dumps(valid))
    inconsistent["lease_outcomes"]["acquired"] = 1
    assert _safe_task_diagnostics(inconsistent) == _empty_task_diagnostics("not_verified")

    inconsistent = json.loads(json.dumps(valid))
    inconsistent["terminal_outcomes"]["succeeded"] = 2
    assert _safe_task_diagnostics(inconsistent) == _empty_task_diagnostics("not_verified")

    inconsistent = json.loads(json.dumps(valid))
    inconsistent["availability"] = "truncated"
    assert _safe_task_diagnostics(inconsistent) == _empty_task_diagnostics("not_verified")


def test_support_bundle_exposes_only_aggregate_agent_task_counts(capsys):
    backend = Backend()
    backend.bridge_mode = "owned"
    backend.bridge_id = "bridge"
    backend.support_observations = lambda: {
        "source": "linux_managed",
        "bridge_rpc": "ready",
        "connector_inventory": "known",
        "connectors": [],
        "agent_tasks": {
            "availability": "known",
            "active": 1,
            "queued": 0,
            "starting": 0,
            "running": 1,
            "waiting_for_approval": 0,
            "waiting_for_question": 0,
            "pending_interactions": 0,
            "task_id": "private-task-id",
            "prompt": "private prompt",
        },
    }

    code, result = invoke(backend, "support-bundle", capsys)

    expected = {
        "availability": "known",
        "active": 1,
        "queued": 0,
        "starting": 0,
        "running": 1,
        "waiting_for_approval": 0,
        "waiting_for_question": 0,
        "pending_interactions": 0,
    }
    assert code == 0
    assert result["agent_tasks"] == expected
    assert result["native_observations"]["agent_tasks"] == expected
    assert "private-task-id" not in json.dumps(result)
    assert "private prompt" not in json.dumps(result)


def test_support_bundle_limits_native_inventory_and_survives_probe_failure(capsys):
    backend = Backend()
    backend.support_observations = lambda: {
        "source": "windows_task_scheduler",
        "connector_inventory": "known",
        "connectors": [{"provider": "openai", "state": "offline"}] * 17,
    }
    code, result = invoke(backend, "support-bundle", capsys)
    assert code == 0
    assert result["native_observations"]["connector_inventory"] == "truncated"
    assert len(result["native_observations"]["connectors"]) == 16

    def fail():
        raise OSError("private native path")

    backend.support_observations = fail
    code, result = invoke(backend, "support-bundle", capsys)
    assert code == 0
    assert result["native_observations"]["source"] == "none"
    assert result["native_observations"]["connector_inventory"] == "not_checked"
    assert "private native path" not in json.dumps(result)


def test_support_bundle_rejects_unrecognized_bridge_rpc_status(capsys) -> None:
    backend = Backend()
    backend.bridge_mode = "owned"
    backend.bridge_id = "bridge"
    backend.support_observations = lambda: {
        "source": "linux_managed",
        "bridge_process": "owner_alive",
        "bridge_admission": "applied",
        "bridge_rpc": "private-path:/secret",
        "connector_inventory": "known",
        "connectors": [],
    }

    code, result = invoke(backend, "support-bundle", capsys)

    assert code == 0
    assert result["bridge"]["availability"] == "not_checked"
    assert result["native_observations"]["bridge_rpc"] == "not_checked"
    assert "private-path" not in str(result)


def test_preview_refuses_conflicting_revision_and_capability_evidence():
    revision = "a" * 64
    capability_diff = {
        "status": "available",
        "change_count": 1,
        "changes": [
            {
                "scope": "capability",
                "field": "capabilities.filesystem.write",
                "before": False,
                "after": True,
            }
        ],
    }
    result = preview_result(
        "blue",
        {
            "configuration_state": "applied",
            "component_state": "ready",
            "configured_revision": revision,
            "effective_revision": revision,
        },
        container_action="restart",
        capability_diff=capability_diff,
    )
    assert result["outcome"] == "unknown"
    assert result["reason_code"] == "NOT_VERIFIED"
    assert result["configuration_state"] == "unknown"
    assert result["configured_matches_effective"] is None
    assert result["change_detected"] is None
    assert result["restart_required"] is None
    assert result["impact_known"] is False
    assert result["container_action"] == "unknown"
    assert result["container_recreation_required"] is None
    assert result["affected_components"] == ["core"]

    pending = preview_result(
        "blue",
        {
            "configuration_state": "pending",
            "component_state": "ready",
            "configured_revision": revision,
            "effective_revision": revision,
        },
        container_action="restart",
        capability_diff=capability_diff,
    )
    assert pending["outcome"] == "unknown"
    assert pending["reason_code"] == "NOT_VERIFIED"
    assert pending["restart_required"] is None
    assert pending["impact_known"] is False


def test_preview_task_state_refusal_is_distinct_from_authorization_and_quiescence():
    from serverfs_mcp.managed_operator import preview_task_state_refusal

    for exit_code, reason, conflict in (
        (6, "ACTIVE_TASK_CONFLICT", "detected"),
        (7, "DURABLE_TASK_STATE_BLOCKED", "not_checked"),
    ):
        refusal = preview_task_state_refusal(exit_code, "")
        assert refusal is not None and refusal.reason == reason
        result = preview_result(
            "fixture",
            {"configuration_state": "invalid", "component_state": "ready"},
            container_action="not_applicable",
            reason_code=refusal.reason,
        )
        assert result["outcome"] == "blocked"
        assert result["configuration_state"] == "unknown"
        assert result["active_task_conflicts"] == conflict
        assert result["owner_authorization_required"] is None
        assert result["restart_required"] is None
    assert preview_task_state_refusal(2, "") is None
    assert preview_task_state_refusal(6, "untrusted") is None


def test_runtime_readiness_reports_only_allowlisted_local_status():
    from serverfs_mcp.managed_operator import observe_runtime_readiness

    calls = []

    class Client:
        def __init__(self, alias, entries):
            self.alias = alias
            self.entries = entries

        async def call(self, method, params):
            assert method == "runtime.list"
            assert params == {}
            calls.append(self.alias)
            return {
                "runtimes": self.entries,
                "signed_v2_capabilities": {"codex": {"private": "secret"}},
            }

    result = observe_runtime_readiness(
        {
            "docs": Client(
                "docs",
                [
                    {"name": "codex", "available": True, "version": "private-version"},
                    {"name": "claude", "available": False},
                ],
            ),
            "repo": Client("repo", [{"name": "codex", "available": True}]),
        },
        ["docs", "repo"],
    )

    assert result == {
        "availability": "known",
        "runtimes": [
            {"name": "claude", "available": False},
            {"name": "codex", "available": True},
        ],
    }
    assert set(calls) == {"docs", "repo"}
    assert "private-version" not in json.dumps(result)
    assert "secret" not in json.dumps(result)


def test_runtime_readiness_windows_scope_is_explicit_per_workdir():
    from serverfs_mcp.managed_operator import observe_runtime_readiness

    calls = []

    class Client:
        async def call(self, method, params):
            assert method == "runtime.list"
            calls.append(params["workdir"])
            return {"runtimes": [{"name": "codex", "available": True}]}

    client = Client()
    result = observe_runtime_readiness(
        {"docs": client, "repo": client},
        ["docs", "repo"],
        explicit_workdir=True,
    )

    assert result == {
        "availability": "known",
        "runtimes": [{"name": "codex", "available": True}],
    }
    assert set(calls) == {"docs", "repo"}


def test_runtime_readiness_fails_closed_on_partial_or_conflicting_probes():
    from serverfs_mcp.managed_operator import observe_runtime_readiness

    class GoodClient:
        async def call(self, method, params):
            return {"runtimes": [{"name": "codex", "available": True}]}

    class FailedClient:
        async def call(self, method, params):
            raise RuntimeError("private provider path")

    assert observe_runtime_readiness({}, []) == {
        "availability": "not_applicable",
        "runtimes": [],
    }
    partial = observe_runtime_readiness(
        {"docs": GoodClient(), "repo": FailedClient()}, ["docs", "repo"]
    )
    assert partial == {"availability": "not_verified", "runtimes": []}

    class ConflictingClient:
        async def call(self, method, params):
            return {"runtimes": [{"name": "codex", "available": False}]}

    conflict = observe_runtime_readiness(
        {"docs": GoodClient(), "repo": ConflictingClient()}, ["docs", "repo"]
    )
    assert conflict == {"availability": "not_verified", "runtimes": []}


def test_support_bundle_sanitizes_runtime_readiness():
    preview = preview_result(
        "fixture",
        {"configuration_state": "unknown", "component_state": "unknown"},
        container_action="unknown",
    )
    result = support_bundle_result(
        "fixture",
        preview,
        bridge_mode="owned",
        platform_name="linux",
        native_observations={
            "source": "linux_managed",
            "runtime_readiness": {
                "availability": "known",
                "runtimes": [{"name": "codex", "available": True, "version": "private-version"}],
            },
        },
    )

    assert result["native_observations"]["runtime_readiness"] == {
        "availability": "known",
        "runtimes": [{"name": "codex", "available": True}],
    }
    assert "private-version" not in json.dumps(result)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            {
                "availability": "known",
                "configured_alias_count": 3,
                "recognized_guard_artifact_count": 4,
                "matched_guard_artifact_count": 2,
                "unmatched_guard_artifact_count": 2,
                "private_names": ["SECRET"],
            },
            {
                "availability": "known",
                "configured_alias_count": 3,
                "recognized_guard_artifact_count": 4,
                "matched_guard_artifact_count": 2,
                "unmatched_guard_artifact_count": 2,
            },
        ),
        (
            {
                "availability": "known",
                "configured_alias_count": 1,
                "recognized_guard_artifact_count": 2,
                "matched_guard_artifact_count": 2,
                "unmatched_guard_artifact_count": 0,
            },
            {
                "availability": "not_verified",
                "configured_alias_count": None,
                "recognized_guard_artifact_count": None,
                "matched_guard_artifact_count": None,
                "unmatched_guard_artifact_count": None,
            },
        ),
        (
            {
                "availability": "known",
                "configured_alias_count": True,
                "recognized_guard_artifact_count": 0,
                "matched_guard_artifact_count": 0,
                "unmatched_guard_artifact_count": 0,
            },
            {
                "availability": "not_verified",
                "configured_alias_count": None,
                "recognized_guard_artifact_count": None,
                "matched_guard_artifact_count": None,
                "unmatched_guard_artifact_count": None,
            },
        ),
        (
            {"availability": "not_applicable", "configured_alias_count": 1},
            {
                "availability": "not_applicable",
                "configured_alias_count": None,
                "recognized_guard_artifact_count": None,
                "matched_guard_artifact_count": None,
                "unmatched_guard_artifact_count": None,
            },
        ),
    ],
)
def test_support_bundle_owner_guard_inventory_is_bounded_and_redacted(raw, expected):
    from serverfs_mcp.managed_operator import _safe_owner_guard_inventory

    result = _safe_owner_guard_inventory(raw)
    assert result == expected
    assert "SECRET" not in json.dumps(result)
