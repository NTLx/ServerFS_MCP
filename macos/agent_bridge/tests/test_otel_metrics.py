"""Optional OTel mirror must not change local metrics or export private labels."""

import json
import sys
from types import ModuleType, SimpleNamespace

import pytest

from serverfs_agent_bridge.observability import METRIC_CATALOG, BridgeObservationMetrics
from test_observability import _record


class Recorder:
    def __init__(self, *, fail=False):
        self.rows = []
        self.instruments = set()
        self.fail = fail

    def create_counter(self, name, *, unit):
        self.instruments.add(name)
        return Instrument(self, name, unit)

    create_histogram = create_counter


class Instrument:
    def __init__(self, meter, name, unit):
        self.meter, self.name, self.unit = meter, name, unit

    def add(self, value, *, attributes):
        if self.meter.fail:
            raise RuntimeError("private-provider-error")
        self.meter.rows.append((self.name, self.unit, value, attributes))

    record = add


def provider(monkeypatch, meter):
    package = ModuleType("opentelemetry")
    package.metrics = SimpleNamespace(get_meter=lambda name: meter)
    monkeypatch.setitem(sys.modules, "opentelemetry", package)


def snapshot(metrics):
    return metrics.snapshot(SimpleNamespace(list_nonterminal_tasks=lambda: []), [])


def test_default_disabled_and_missing_optional_dependency(monkeypatch, caplog):
    monkeypatch.delenv("SERVERFS_OTEL_METRICS_ENABLED", raising=False)
    meter = Recorder()
    provider(monkeypatch, meter)
    local = BridgeObservationMetrics()
    local.observe_terminal(_record("succeeded"))
    assert local.counters and not meter.instruments
    monkeypatch.setenv("SERVERFS_OTEL_METRICS_ENABLED", "true")
    monkeypatch.setitem(sys.modules, "opentelemetry", None)
    unavailable = BridgeObservationMetrics()
    unavailable.observe_terminal(_record("succeeded"))
    assert snapshot(unavailable) == snapshot(local)
    assert "local metrics remain enabled" in caplog.text


def test_enabled_mirrors_validated_catalog_without_new_store_reads(monkeypatch):
    monkeypatch.setenv("SERVERFS_OTEL_METRICS_ENABLED", "true")
    meter = Recorder()
    provider(monkeypatch, meter)
    observed = BridgeObservationMetrics()
    observed.observe_terminal(_record("succeeded", runtime="acp-secret-profile"))
    observed.observe_lease("acquired", 0.25)
    observed.observe_recovery("reconcile", "success", "safe")
    assert meter.instruments == {
        name for name, definition in METRIC_CATALOG.items() if definition["type"] != "gauge"
    }
    local = snapshot(observed)
    assert len(meter.rows) == 6
    for name, unit, value, attrs in meter.rows:
        definition = METRIC_CATALOG[name]
        assert all(value in definition["labels"][key] for key, value in attrs.items())
        assert unit == ("s" if definition["type"] == "histogram" else "1")
        row = next(
            row for row in local["metrics"] if row["name"] == name and row["labels"] == attrs
        )
        assert row.get("value", row.get("sum")) == value
    assert "sentinel-" not in json.dumps(meter.rows)
    assert "secret-profile" not in json.dumps(meter.rows)
    with pytest.raises(ValueError):
        observed._increment("serverfs_agent_tasks_total", {"secret": "private"})
    observed._observe("serverfs_agent_task_duration_seconds", {}, float("nan"))
    assert len(meter.rows) == 6


def test_failed_provider_leaves_local_observation_unchanged(monkeypatch):
    monkeypatch.setenv("SERVERFS_OTEL_METRICS_ENABLED", "true")
    meter = Recorder(fail=True)
    provider(monkeypatch, meter)
    observed = BridgeObservationMetrics()
    observed.observe_terminal(_record("failed"))
    monkeypatch.delenv("SERVERFS_OTEL_METRICS_ENABLED")
    plain = BridgeObservationMetrics()
    plain.observe_terminal(_record("failed"))
    assert snapshot(observed) == snapshot(plain)


def test_real_optional_sdk_in_memory_collection(monkeypatch):
    api = pytest.importorskip("opentelemetry.metrics")
    sdk = pytest.importorskip("opentelemetry.sdk.metrics")
    export = pytest.importorskip("opentelemetry.sdk.metrics.export")
    reader = export.InMemoryMetricReader()
    provider = sdk.MeterProvider(metric_readers=[reader])
    try:
        monkeypatch.setenv("SERVERFS_OTEL_METRICS_ENABLED", "true")
        monkeypatch.setattr(api, "get_meter", provider.get_meter)
        observed = BridgeObservationMetrics()
        observed.observe_terminal(_record("succeeded", runtime="codex"))
        data = reader.get_metrics_data()
        rows = {
            metric.name: metric
            for resource in data.resource_metrics
            for scope in resource.scope_metrics
            for metric in scope.metrics
        }
        assert rows["serverfs_agent_tasks_total"].data.data_points[0].value == 1
        assert rows["serverfs_agent_task_duration_seconds"].data.data_points[0].sum == 3
        assert dict(rows["serverfs_agent_tasks_total"].data.data_points[0].attributes) == {
            "outcome": "succeeded",
            "runtime_family": "codex",
            "mode": "workspace-write",
        }
    finally:
        provider.shutdown()
