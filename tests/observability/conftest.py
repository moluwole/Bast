"""The `otel` fixture: an in-memory OpenTelemetry SDK the observability tests read spans and metrics from."""

from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import pytest
from opentelemetry import metrics, trace
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter


@dataclass(frozen=True)
class Telemetry:
    """What the SDK recorded: finished spans, and metric data points by instrument name."""

    exporter: InMemorySpanExporter
    reader: InMemoryMetricReader

    def spans(self) -> list[ReadableSpan]:
        """The finished spans since the test began."""
        return list(self.exporter.get_finished_spans())

    def metrics(self) -> dict[str, list[Any]]:
        """The metric data points recorded so far, by instrument name."""
        points: dict[str, list[Any]] = {}
        data = self.reader.get_metrics_data()
        for resource in data.resource_metrics if data else ():
            for scope in resource.scope_metrics:
                for metric in scope.metrics:
                    points.setdefault(metric.name, []).extend(metric.data.data_points)
        return points


_telemetry: Telemetry | None = None


def _install() -> Telemetry:
    """Set the SDK providers as the global ones, once per process (OpenTelemetry refuses a second set; under
    pytest-xdist each worker is its own process)."""
    global _telemetry
    if _telemetry is None:
        exporter = InMemorySpanExporter()
        tracer_provider = TracerProvider()
        tracer_provider.add_span_processor(SimpleSpanProcessor(exporter))
        trace.set_tracer_provider(tracer_provider)
        reader = InMemoryMetricReader()
        metrics.set_meter_provider(MeterProvider(metric_readers=[reader]))
        _telemetry = Telemetry(exporter, reader)
    return _telemetry


@pytest.fixture
def otel() -> Iterator[Telemetry]:
    """The in-memory SDK, with the finished spans cleared. Metrics are cumulative across the tests of a process
    (the providers are global and set once): use unique instrument names, or compare deltas."""
    telemetry = _install()
    telemetry.exporter.clear()
    yield telemetry
