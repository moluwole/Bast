"""Observability: traces, metrics, health and readiness for a running app (the `observability` feature).

Everything here is off unless the app lists `observability` in its features, and OpenTelemetry is only the
API (`pip install 'Bast[otel]'`): without an SDK configured by the app, every span and metric is a no-op.
"""
