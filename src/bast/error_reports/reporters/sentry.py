"""The `sentry` reporter (the `sentry` extra): sends events to Sentry, or to a server that takes Sentry's events.

It uses the SDK as a transport only. The client is Bast's own, never the SDK's global one, so an app may run its own
`sentry_sdk.init` beside it. It has no integration, and every option is set here by name: one left out would fall back
to a `SENTRY_*` variable, the host's name or the code's directory, which the event did not have.
"""

import logging
import re
import time
from typing import TYPE_CHECKING, Any, Final

from bast.error_reports.event import ErrorEvent, ErrorException, ErrorFrame
from bast.errors import ConfigurationError

if TYPE_CHECKING:
    from bast.settings import Settings

logger = logging.getLogger("bast.error_reports")

_WARN_EVERY: Final = 60.0
"""Seconds between two warnings that Sentry did not take events, for one reason."""

_SERIES: Final = re.compile(r"3\.([1-9]\d*)\b")
"""The releases whose options and event handling this file was checked against (the `sentry` extra's range)."""

_COLLECT_NOTHING: Final[dict[str, Any]] = {
    "user_info": False,
    "cookies": {"mode": "off"},
    "http_headers": {"request": {"mode": "off"}},
    "http_bodies": [],
    "url_query_params": {"mode": "off"},
    "graphql": {"document": False, "variables": False},
    "gen_ai": {"inputs": False, "outputs": False},
    "mcp": {"inputs": False, "outputs": False},
    "database_query_data": False,
    "queues": False,
    "stack_frame_variables": False,
    "frame_context_lines": 0,
}


class SentryReporter:
    """Sends each event with a client of its own to the project of `dsn`; `transport` replaces the SDK's, for a test."""

    def __init__(self, dsn: str, *, environment: str = "", transport: Any = None) -> None:
        try:
            import sentry_sdk
        except ImportError:
            sentry_sdk = None
        if sentry_sdk is None:
            raise ConfigurationError("SENTRY_DSN is set, but sentry-sdk is not installed: pip install 'Bast[sentry]'")
        if _SERIES.match(sentry_sdk.VERSION) is None:
            raise ConfigurationError(
                "The sentry error reporter needs sentry-sdk 3.1 or a later 3 release, "
                f"not {sentry_sdk.VERSION}: pip install 'Bast[sentry]'"
            )
        client: Any = None
        try:
            client = sentry_sdk.Client(
                dsn=dsn,
                environment=environment,
                release="",
                server_name="",
                default_integrations=False,
                auto_enabling_integrations=False,
                integrations=[],
                data_collection=_COLLECT_NOTHING,  # pyright: ignore[reportArgumentType]
                max_request_body_size="never",
                attach_stacktrace=False,
                auto_session_tracking=False,
                send_client_reports=False,
                enable_backpressure_handling=False,
                traces_sample_rate=None,
                spotlight=False,
                debug=False,
                keep_alive=False,
                before_send=_without_blanks,
                transport=transport or _transport(),
            )
        except ValueError:  # the SDK's message quotes the DSN
            pass
        if client is None:  # raised outside the `except`, so the DSN is not in its __context__ either
            raise ConfigurationError("SENTRY_DSN is not a valid DSN: copy it from the project's settings (Client Keys)")
        self._client = client

    def send(self, event: ErrorEvent) -> None:
        """Queue `event` in the SDK's transport, which sends it from a thread of its own."""
        self._client.capture_event(to_sentry(event))  # no scope: what the app put in Sentry's own scopes stays out

    def close(self, timeout: float) -> None:
        """Send what is queued, for at most `timeout` seconds."""
        self._client.close(timeout=timeout)


def _transport() -> Any:
    """The SDK's own transport class, with one change: an event that is refused or does not arrive is logged. The SDK
    says so only in its debug output, so a wrong DSN would lose every error unseen."""
    from sentry_sdk.transport import HttpTransport

    class Transport(HttpTransport):
        def __init__(self, options: Any) -> None:
            super().__init__(options)
            self._warned: dict[str, float] = {}

        def on_dropped_event(self, _reason: str) -> None:
            now = time.monotonic()
            last = self._warned.get(_reason)
            if last is None or now - last >= _WARN_EVERY:
                self._warned[_reason] = now
                logger.warning("Sentry did not take an error event: %s", _reason)

    return Transport


def sentry_factory(settings: "Settings") -> SentryReporter | None:
    """The reporter for `SENTRY_DSN`; None when it is not set."""
    if settings.sentry_dsn is None:
        return None
    return SentryReporter(
        settings.sentry_dsn.get_secret_value(), environment=settings.sentry_environment or settings.app_env
    )


def _without_blanks(event: Any, hint: Any) -> Any:
    """The SDK writes its own `release` and `server_name` into an event that has none; ours are blank, so they go."""
    for name in ("release", "server_name"):
        if not event.get(name):
            event.pop(name, None)
    return event


def to_sentry(event: ErrorEvent) -> dict[str, Any]:
    """`event` in Sentry's event format. Values someone may search by are tags."""
    body: dict[str, Any] = {
        "event_id": event.id,
        "timestamp": event.time.isoformat(),
        "platform": "python",
        "level": "fatal" if event.level == "critical" else "error",
        "logger": event.logger,
        "logentry": {"message": event.message},
        "environment": event.environment,
        "release": event.release,
        "server_name": event.server_name,
        "tags": _tags(event),
    }
    if event.exceptions:
        body["exception"] = {"values": [_exception(each) for each in reversed(event.exceptions)]}
    elif event.type is not None:
        # No frames to group by: its name and its job tell one from another, as in the throttle.
        body["exception"] = {"values": [{"type": event.type}]}
        body["fingerprint"] = [event.logger, event.type, event.job or ""]
    if event.logged_in is not None:
        frames = {"frames": [_frame(event.logged_in)]}
        body["threads"] = {"values": [{"stacktrace": frames, "current": True, "crashed": False}]}
    if event.actor_id is not None:
        body["user"] = {"id": event.actor_id}
    contexts: dict[str, dict[str, str]] = {}
    if event.trace_id is not None and event.span_id is not None:
        contexts["trace"] = {"trace_id": event.trace_id, "span_id": event.span_id}
    if event.job_id is not None:
        contexts["job"] = {"job_id": event.job_id}
    if contexts:
        body["contexts"] = contexts
    return body


def _tags(event: ErrorEvent) -> dict[str, str]:
    """The hook's tags, then Bast's, which win."""
    own = {
        "service": event.service,
        "action": event.action,
        "door": event.door,
        "actor_type": event.actor_type,
        "organization_id": event.organization_id,
        "job": event.job,
        "attempt": event.attempt,
        "request_id": event.request_id,
        "repeats": event.repeats or None,
    }
    return {**event.tags, **{name: str(value) for name, value in own.items() if value is not None}}


def _exception(error: ErrorException) -> dict[str, Any]:
    value: dict[str, Any] = {"type": error.type}
    if error.module is not None:
        value["module"] = error.module
    if error.message is not None:
        value["value"] = error.message
    if error.frames:
        value["stacktrace"] = {"frames": [_frame(frame) for frame in error.frames]}
    return value


def _frame(frame: ErrorFrame) -> dict[str, Any]:
    found: dict[str, Any] = {
        "filename": frame.file,
        "function": frame.function,
        "lineno": frame.line,
        "module": frame.module,
        "in_app": frame.in_app,
        "context_line": frame.source,
    }
    return {name: value for name, value in found.items() if value is not None}
