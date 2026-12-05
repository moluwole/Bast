"""The `observability` feature: traces, metrics, readiness and structured logs for a running app."""

from typing import Final

from bast.modules import Module


class ObservabilityModule(Module):
    """Installs nothing yet: the later observability steps add their hooks and middleware here."""


MODULE: Final = ObservabilityModule(
    name="observability",
    packages=(("opentelemetry", "otel"),),
    imports=("bast.observability",),
)
