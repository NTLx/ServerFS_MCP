"""Opt-in Core metrics use bounded labels, not audit payloads."""

import json
import time

import pytest
from opentelemetry import metrics

from serverfs_mcp import otel_metrics
from serverfs_mcp.agent_tools import _audit_agent
from serverfs_mcp.repo_tools import _audit_repo
from serverfs_mcp.tools import _audit


class Recorder:
    def __init__(self):
        self.rows = []

    def create_counter(self, name, *, unit):
        return Instrument(self.rows, name, unit)

    def create_histogram(self, name, *, unit):
        return Instrument(self.rows, name, unit)


class Instrument:
    def __init__(self, rows, name, unit):
        self.rows, self.name, self.unit = rows, name, unit

    def add(self, value, *, attributes):
        self.rows.append((self.name, self.unit, value, attributes))

    record = add


@pytest.fixture(autouse=True)
def reset():
    otel_metrics._instruments.cache_clear()
    yield
    otel_metrics._instruments.cache_clear()


def test_default_disabled_and_invalid_opt_in(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("disabled metrics must not initialize instruments")

    monkeypatch.setattr(metrics, "get_meter", unexpected)
    monkeypatch.delenv("SERVERFS_OTEL_METRICS_ENABLED", raising=False)
    otel_metrics.observe_tool("read_text_file", 12, True)
    monkeypatch.setenv("SERVERFS_OTEL_METRICS_ENABLED", "mistyped")
    otel_metrics.observe_tool("read_text_file", 12, True)


def test_real_audit_boundaries_export_only_allowlisted_labels(monkeypatch):
    recorder = Recorder()
    monkeypatch.setenv("SERVERFS_OTEL_METRICS_ENABLED", "true")
    monkeypatch.setattr(metrics, "get_meter", lambda name: recorder)
    start = time.monotonic()
    _audit("read_text_file", start, success=True, workdir="secret-alias", path="private/path")
    _audit_agent(
        "submit_agent_task",
        start,
        success=False,
        task_id="secret-task-id",
        error_code="secret-error",
    )
    _audit_repo("inspect_repo", start, success=True, prompt="secret-prompt")
    _audit("preview_edit_text_file", start, success=True, path="secret-preview")
    _audit("read_image", start, success=False, path="secret-image")
    assert len(recorder.rows) == 10
    assert {row[0] for row in recorder.rows} == {
        "serverfs.core.tool.calls",
        "serverfs.core.tool.duration",
    }
    assert {tuple(sorted(row[3].items())) for row in recorder.rows} == {
        (("outcome", "success"), ("tool", "read_text_file")),
        (("outcome", "failure"), ("tool", "submit_agent_task")),
        (("outcome", "success"), ("tool", "inspect_repo")),
        (("outcome", "success"), ("tool", "preview_edit_text_file")),
        (("outcome", "failure"), ("tool", "read_image")),
    }
    assert all(row[2] >= 0 for row in recorder.rows)
    assert all(row[1] == ("1" if row[0].endswith("calls") else "s") for row in recorder.rows)
    assert "secret-" not in json.dumps(recorder.rows)
    for tool, duration, success in [
        ("secret-unknown", 1, True),
        ("read_text_file", float("nan"), True),
        ("read_text_file", -1, True),
        ("read_text_file", 1, 1),
    ]:
        otel_metrics.observe_tool(tool, duration, success)
    assert len(recorder.rows) == 10


def test_provider_failure_cannot_break_audit(monkeypatch):
    monkeypatch.setenv("SERVERFS_OTEL_METRICS_ENABLED", "true")

    def fail(*args, **kwargs):
        raise RuntimeError("private-provider-error")

    monkeypatch.setattr(metrics, "get_meter", fail)
    _audit("read_text_file", time.monotonic(), success=True)
    monkeypatch.setattr(metrics, "get_meter", lambda name: Recorder())
    otel_metrics._instruments.cache_clear()
    count, duration = otel_metrics._instruments()
    monkeypatch.setattr(count, "add", fail)
    _audit_agent("get_agent_task", time.monotonic(), success=False)


def test_actual_api_no_provider_path(monkeypatch):
    monkeypatch.setenv("SERVERFS_OTEL_METRICS_ENABLED", "true")
    otel_metrics.observe_tool("read_text_file", 15, True)
    assert otel_metrics._instruments() is not None


def test_real_optional_sdk_in_memory_collection(monkeypatch):
    sdk = pytest.importorskip("opentelemetry.sdk.metrics")
    export = pytest.importorskip("opentelemetry.sdk.metrics.export")
    reader = export.InMemoryMetricReader()
    provider = sdk.MeterProvider(metric_readers=[reader])
    try:
        monkeypatch.setenv("SERVERFS_OTEL_METRICS_ENABLED", "true")
        monkeypatch.setattr(metrics, "get_meter", provider.get_meter)
        otel_metrics.observe_tool("read_text_file", 125, True)
        data = reader.get_metrics_data()
        rows = [
            metric
            for resource in data.resource_metrics
            for scope in resource.scope_metrics
            for metric in scope.metrics
        ]
        assert {metric.name for metric in rows} == {
            "serverfs.core.tool.calls",
            "serverfs.core.tool.duration",
        }
        points = {metric.name: metric.data.data_points[0] for metric in rows}
        assert points["serverfs.core.tool.calls"].value == 1
        assert points["serverfs.core.tool.duration"].sum == 0.125
        for point in points.values():
            assert dict(point.attributes) == {"tool": "read_text_file", "outcome": "success"}
    finally:
        provider.shutdown()
