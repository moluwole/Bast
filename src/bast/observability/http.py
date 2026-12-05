"""The request middleware: a request id, one SERVER span per request, and the request duration.

`RequestTelemetry` is the outermost feature middleware after built-in CORS, so it sees every HTTP request, the probes
and the JSON 500s included, except a CORS preflight, which the CORS layer answers before it. Per request it

- accepts the caller's `X-Request-Id` if it is safe to log, else makes one, holds it as the current request id for the
  whole call (every log line of the request carries it) and puts it on the response;
- opens a SERVER span, a child of the trace in the request's `traceparent` if it has one, named `"{method} {route}"`
  with the route as the router matched it (`/api/orders/{id}`, never `/api/orders/7`); a request no route matched is
  just `"{method}"` and has no `http.route`; none for `/health` and `/ready`, which are polled;
- records `http.server.request.duration` (seconds) for every request.

Attributes are the method, the route template, the status code, the scheme and the request id; never a path with ids,
a query string, a header or an exception's message. A 5xx, or an exception from the app, sets the span status to ERROR
with no description and `error.type` (the status code, or the exception's class name). An exception raised before
any response starts records the duration with no status code. A method outside the standard nine is `_OTHER`, and a
cancelled request (a client that went away) is not an error.
"""

import asyncio
import time
from contextlib import AbstractContextManager, nullcontext

from opentelemetry.propagate import extract
from opentelemetry.trace import Span, SpanKind, Status, StatusCode
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from bast import _request_id
from bast.observability.telemetry import meter, tracer

_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "DELETE", "PATCH", "OPTIONS", "CONNECT", "TRACE"})
_OTHER = "_OTHER"
_PROBES = frozenset({"/health", "/ready"})
_REQUEST_ID_HEADER = b"x-request-id"


class RequestTelemetry:
    """ASGI middleware: request id, SERVER span and duration for each HTTP request; other scopes pass through."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self._duration = meter().create_histogram(
            "http.server.request.duration", unit="s", description="Seconds an HTTP request took to serve"
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers: list[tuple[bytes, bytes]] = list(scope["headers"])
        incoming = next(
            (value.decode("latin-1") for name, value in headers if name.lower() == _REQUEST_ID_HEADER), None
        )
        request_id = _request_id.accept_request_id(incoming)
        method = scope["method"] if scope["method"] in _METHODS else _OTHER  # a client picks the text: bound it
        status: int | None = None

        async def send_with_id(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                kept = [(n, v) for n, v in message.get("headers", ()) if n.lower() != _REQUEST_ID_HEADER]
                message = {**message, "headers": [*kept, (_REQUEST_ID_HEADER, request_id.encode("ascii"))]}
            await send(message)

        token = _request_id.set_request_id(request_id)
        started = time.perf_counter()
        try:
            with self._span(scope, headers, method, request_id) as span:
                try:
                    await self.app(scope, receive, send_with_id)
                except BaseException as exc:
                    if span is not None and not isinstance(exc, asyncio.CancelledError):  # a disconnect is no error
                        span.set_attribute("error.type", type(exc).__name__)
                        span.set_status(Status(StatusCode.ERROR))  # the class only: the message can hold anything
                    raise
                finally:
                    if span is not None:
                        _describe(span, scope, method, status)
                if span is not None and status is not None and status >= 500:
                    span.set_attribute("error.type", str(status))
                    span.set_status(Status(StatusCode.ERROR))
        finally:
            _request_id.reset_request_id(token)
            attributes: dict[str, str | int] = {"http.request.method": method}
            route = _route(scope)
            if route is not None:
                attributes["http.route"] = route
            if status is not None:
                attributes["http.response.status_code"] = status
            self._duration.record(time.perf_counter() - started, attributes)

    @staticmethod
    def _span(
        scope: Scope, headers: list[tuple[bytes, bytes]], method: str, request_id: str
    ) -> AbstractContextManager[Span | None]:
        """The request's SERVER span (current while it is open), or nothing for a probe. Its parent is the trace
        the request's headers carry, if any; its name and route are set when the call is over (the router has
        matched by then)."""
        if _is_probe(scope):
            return nullcontext()
        carrier = {name.decode("latin-1").lower(): value.decode("latin-1") for name, value in headers}
        return tracer().start_as_current_span(
            method,
            context=extract(carrier=carrier),
            kind=SpanKind.SERVER,
            attributes={
                "http.request.method": method,
                "url.scheme": scope.get("scheme", "http"),
                "bast.request_id": request_id,
            },
            record_exception=False,
            set_status_on_exception=False,
        )


def _describe(span: Span, scope: Scope, method: str, status: int | None) -> None:
    """Name the span and set the attributes that are only known once the app has answered."""
    route = _route(scope)
    if route is not None:
        span.update_name(f"{method} {route}")
        span.set_attribute("http.route", route)
    if status is not None:
        span.set_attribute("http.response.status_code", status)


def _route(scope: Scope) -> str | None:
    """The template of the route the router matched (`/api/orders/{id}`), or None when none did."""
    path = getattr(scope.get("route"), "path", None)
    return path if isinstance(path, str) else None


def _is_probe(scope: Scope) -> bool:
    path: str = scope["path"]
    root_path: str = scope.get("root_path", "")
    if root_path and path.startswith(root_path):
        path = path[len(root_path) :]
    return path in _PROBES
