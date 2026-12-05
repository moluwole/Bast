"""The tracer and meter Bast records through: named "bast", versioned with Bast, and fetched from the global
OpenTelemetry providers at call time, so an SDK the app configures after this module is imported is used."""

from opentelemetry import metrics, trace
from opentelemetry.metrics import Meter
from opentelemetry.trace import Tracer

from bast import __version__

NAME = "bast"
"""The instrumentation scope name of Bast's tracer and meter."""


def tracer() -> Tracer:
    """Bast's tracer from the current global tracer provider (a no-op tracer when no SDK is set)."""
    return trace.get_tracer(NAME, __version__)


def meter() -> Meter:
    """Bast's meter from the current global meter provider (a no-op meter when no SDK is set)."""
    return metrics.get_meter(NAME, __version__)
