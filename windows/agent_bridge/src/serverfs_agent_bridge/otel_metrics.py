"""Optional OTel adapter for the existing closed Bridge metric catalog.

The operator may supply an OpenTelemetry provider in this process. No SDK,
exporter, network setup, or dependency on the Core environment is introduced.
"""

from __future__ import annotations

import logging
import os
from typing import Any


def create_instruments(catalog: dict[str, dict[str, Any]]) -> dict[str, Any]:
    if os.getenv("SERVERFS_OTEL_METRICS_ENABLED", "").strip().lower() not in {
        "1",
        "true",
        "yes",
        "on",
    }:
        return {}
    try:
        from opentelemetry import metrics

        meter = metrics.get_meter("serverfs.agent_bridge")
        instruments = {}
        for name, definition in catalog.items():
            if definition["type"] == "counter":
                instruments[name] = meter.create_counter(name, unit="1")
            elif definition["type"] == "histogram":
                instruments[name] = meter.create_histogram(name, unit="s")
        # No observable gauge callback: the existing queue snapshot reads the
        # live private store; do not introduce exporter-thread SQLite access.
        return instruments
    except Exception:
        logging.getLogger(__name__).warning(
            "Optional ServerFS Bridge OTel metrics unavailable; local metrics remain enabled"
        )
        return {}


def emit(
    instruments: dict[str, Any], name: str, method: str, labels: dict[str, str], value: float
) -> None:
    instrument = instruments.get(name)
    if instrument is not None:
        try:
            getattr(instrument, method)(value, attributes=dict(labels))
        except Exception:
            # The existing validated local observation has already committed.
            pass
