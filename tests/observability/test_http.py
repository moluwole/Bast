"""The request middleware: request id, one SERVER span per request (not for the probes), request duration."""

import io
import json
import logging
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.trace import SpanKind, StatusCode
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from bast import Bast, Middleware, Settings
from bast import app as bast_app
from bast.hooks import Hooks
from bast.logging import ContextFilter, JsonFormatter
from tests.observability.conftest import Telemetry

pytestmark = pytest.mark.usefixtures("fresh_process")  # each test builds apps: no models left from other tests

APP = "tests.apps.obshttp"
DURATION = "http.server.request.duration"
HEX32 = re.compile(r"[0-9a-f]{32}")


async def _order(request: Request) -> Response:
    return JSONResponse({"id": request.path_params["id"]})


async def _denied(request: Request) -> Response:
    return JSONResponse({"error": "no"}, status_code=401)


@pytest.fixture
def app(monkeypatch: pytest.MonkeyPatch) -> Bast:
    """An app with the observability feature, the two actions, and (as a feature would add) two routes."""
    install = bast_app.install_modules

    def installing(features: frozenset[str], built: Bast) -> Hooks:
        hooks = install(features, built)
        hooks.routes = (
            *hooks.routes,
            Route("/orders/{id}", _order, methods=["GET"]),
            Route("/denied", _denied, methods=["GET"]),
        )
        return hooks

    monkeypatch.setattr(bast_app, "install_modules", installing)
    return Bast(modules=[APP], features=["observability"], settings=Settings())


@asynccontextmanager
async def client_for(app: Bast) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


@pytest.fixture
async def client(app: Bast) -> AsyncIterator[httpx.AsyncClient]:
    async with client_for(app) as c:
        yield c


def points(otel: Telemetry, **attributes: Any) -> list[Any]:
    return [
        p
        for p in otel.metrics().get(DURATION, [])
        if all(p.attributes.get(key) == value for key, value in attributes.items())
    ]


def routeless_404s(otel: Telemetry) -> int:
    """How many 404s the duration histogram has counted so far with no `http.route` attribute."""
    return sum(
        p.count for p in points(otel, **{"http.response.status_code": 404}) if "http.route" not in p.attributes
    )


def server_spans(otel: Telemetry) -> list[ReadableSpan]:
    """The request spans: the action spans under them are the action middleware's (test_actions.py)."""
    return [span for span in otel.spans() if span.kind is SpanKind.SERVER]


def count(otel: Telemetry, **attributes: Any) -> int:
    return sum(p.count for p in points(otel, **attributes))


async def test_request_id_generated(client: httpx.AsyncClient, otel: Telemetry) -> None:
    response = await client.post("/api/obs-say")
    assert HEX32.fullmatch(response.headers["x-request-id"])
    assert server_spans(otel)[0].attributes["bast.request_id"] == response.headers["x-request-id"]  # type: ignore[index]


async def test_request_id_accepted(client: httpx.AsyncClient) -> None:
    response = await client.post("/api/obs-say", headers={"x-request-id": "abc-123_X"})
    assert response.headers["x-request-id"] == "abc-123_X"


async def test_bad_request_id_replaced(client: httpx.AsyncClient) -> None:
    response = await client.post("/api/obs-say", headers={"x-request-id": "bad id\twith spaces"})
    assert HEX32.fullmatch(response.headers["x-request-id"])


async def test_same_id_in_a_log_line_written_inside_the_action(client: httpx.AsyncClient) -> None:
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    handler.addFilter(ContextFilter())
    logger = logging.getLogger("tests.obshttp")
    logger.addHandler(handler)
    try:
        response = await client.post("/api/obs-say", headers={"x-request-id": "req-42"})
    finally:
        logger.removeHandler(handler)
    lines = [json.loads(line) for line in stream.getvalue().splitlines()]
    assert response.headers["x-request-id"] == "req-42"
    assert [line["request_id"] for line in lines if line["message"] == "inside the action"] == ["req-42"]


async def test_request_id_reset_after_the_request(client: httpx.AsyncClient) -> None:
    from bast import _request_id

    await client.post("/api/obs-say")
    assert _request_id.request_id() is None


async def test_rest_span(client: httpx.AsyncClient, otel: Telemetry) -> None:
    await client.post("/api/obs-say?token=secret", headers={"authorization": "Bearer s3cret"})
    (span,) = server_spans(otel)
    assert span.name == "POST /api/obs-say"
    assert span.kind == SpanKind.SERVER
    attributes = dict(span.attributes or {})
    assert attributes["http.request.method"] == "POST"
    assert attributes["http.route"] == "/api/obs-say"
    assert attributes["http.response.status_code"] == 200
    assert attributes["url.scheme"] == "http"
    assert span.status.status_code != StatusCode.ERROR
    assert "secret" not in repr(attributes) and "s3cret" not in repr(attributes)


async def test_graphql_span(client: httpx.AsyncClient, otel: Telemetry) -> None:
    await client.post("/graphql", json={"query": "{ __typename }"})
    (span,) = server_spans(otel)
    assert span.name == "POST /graphql"
    assert (span.attributes or {})["http.route"] == "/graphql"


async def test_route_template_not_the_path(client: httpx.AsyncClient, otel: Telemetry) -> None:
    before = count(otel, **{"http.route": "/orders/{id}"})
    response = await client.get("/orders/7")
    assert response.status_code == 200
    (span,) = server_spans(otel)
    assert span.name == "GET /orders/{id}"
    assert (span.attributes or {})["http.route"] == "/orders/{id}"
    assert count(otel, **{"http.route": "/orders/{id}"}) == before + 1
    assert not [p for p in otel.metrics()[DURATION] if "7" in repr(dict(p.attributes))]


async def test_traceparent_is_the_parent(client: httpx.AsyncClient, otel: Telemetry) -> None:
    trace_id = "0af7651916cd43dd8448eb211c80319c"
    parent = "b7ad6b7169203331"
    await client.post("/api/obs-say", headers={"traceparent": f"00-{trace_id}-{parent}-01"})
    (span,) = server_spans(otel)
    assert format(span.context.trace_id, "032x") == trace_id  # type: ignore[union-attr]
    assert span.parent is not None and format(span.parent.span_id, "016x") == parent


async def test_no_span_for_probes_but_they_are_counted(client: httpx.AsyncClient, otel: Telemetry) -> None:
    health = count(otel, **{"http.route": "/health"})
    ready = count(otel, **{"http.route": "/ready"})
    assert (await client.get("/health")).status_code == 200
    assert (await client.get("/ready")).status_code == 200
    assert server_spans(otel) == []
    assert count(otel, **{"http.route": "/health"}) == health + 1
    assert count(otel, **{"http.route": "/ready"}) == ready + 1


async def test_probes_get_a_request_id(client: httpx.AsyncClient) -> None:
    assert HEX32.fullmatch((await client.get("/health")).headers["x-request-id"])


async def test_401_gets_a_request_id(client: httpx.AsyncClient, otel: Telemetry) -> None:
    response = await client.get("/denied")
    assert response.status_code == 401
    assert HEX32.fullmatch(response.headers["x-request-id"])
    (span,) = server_spans(otel)
    assert (span.attributes or {})["http.response.status_code"] == 401
    assert span.status.status_code != StatusCode.ERROR  # a 4xx is not a server error


async def test_options_request_gets_a_request_id(client: httpx.AsyncClient) -> None:
    # Not a CORS preflight (CORS is off here): a plain OPTIONS reaches the request middleware.
    response = await client.options("/api/obs-say", headers={"x-request-id": "pre-1"})
    assert response.headers["x-request-id"] == "pre-1"


async def test_unmatched_route_has_no_route_attribute(client: httpx.AsyncClient, otel: Telemetry) -> None:
    before = routeless_404s(otel)  # metrics are cumulative across the tests of a process: compare the delta
    response = await client.get("/nope/12345")
    assert response.status_code == 404
    assert HEX32.fullmatch(response.headers["x-request-id"])
    (span,) = server_spans(otel)
    assert span.name == "GET"
    assert "http.route" not in (span.attributes or {})
    for point in otel.metrics()[DURATION]:
        assert "12345" not in repr(dict(point.attributes))
    assert routeless_404s(otel) - before == 1


async def test_server_error_marks_the_span_without_the_message(client: httpx.AsyncClient, otel: Telemetry) -> None:
    from tests.apps.obshttp import FAILURE_MESSAGE

    response = await client.post("/api/obs-break")
    assert response.status_code == 500
    assert "x-request-id" in response.headers
    (span,) = server_spans(otel)
    assert span.status.status_code == StatusCode.ERROR
    assert span.status.description is None
    assert (span.attributes or {})["error.type"] == "500"
    assert (span.attributes or {})["http.response.status_code"] == 500
    assert span.events == ()
    assert FAILURE_MESSAGE not in repr(span.attributes)


async def test_exception_from_the_inner_app_is_reraised(otel: Telemetry) -> None:
    from bast.observability.http import RequestTelemetry

    async def inner(scope: Any, receive: Any, send: Any) -> None:
        raise ValueError("secret detail")

    wrapped = RequestTelemetry(inner)
    scope = {"type": "http", "method": "GET", "path": "/x", "headers": [], "scheme": "http", "query_string": b""}
    with pytest.raises(ValueError):
        await wrapped(scope, None, None)  # type: ignore[arg-type]
    (span,) = server_spans(otel)
    assert span.status.status_code == StatusCode.ERROR
    assert (span.attributes or {})["error.type"] == "ValueError"
    assert "secret detail" not in repr(span.attributes) and span.events == ()
    from bast import _request_id

    assert _request_id.request_id() is None


async def test_duration_attributes_are_bounded(client: httpx.AsyncClient, otel: Telemetry) -> None:
    await client.get("/orders/99?email=a@b.c", headers={"cookie": "sid=zzz"})
    allowed = {"http.request.method", "http.route", "http.response.status_code"}
    for point in otel.metrics()[DURATION]:
        assert set(point.attributes) <= allowed
    assert otel.metrics()[DURATION][0].sum >= 0


@pytest.mark.parametrize("kind", ["lifespan", "websocket"])
async def test_non_http_scopes_pass_through(kind: str, otel: Telemetry) -> None:
    from bast import _request_id
    from bast.observability.http import RequestTelemetry

    seen: list[Any] = []

    async def inner(scope: Any, receive: Any, send: Any) -> None:
        seen.extend([scope, receive, send, _request_id.request_id()])

    async def receive() -> Any:
        return {}

    async def send(message: Any) -> None:
        return None

    scope = {"type": kind}
    before = sum(p.count for p in otel.metrics().get(DURATION, []))
    await RequestTelemetry(inner)(scope, receive, send)
    assert seen[0] is scope and seen[1] is receive and seen[2] is send
    assert seen[3] is None
    assert server_spans(otel) == []
    assert sum(p.count for p in otel.metrics().get(DURATION, [])) == before


async def test_unknown_method_is_other(client: httpx.AsyncClient, otel: Telemetry) -> None:
    response = await client.request("FOO", "/api/obs-say")
    assert "x-request-id" in response.headers
    (span,) = server_spans(otel)
    assert span.name.startswith("_OTHER")
    assert (span.attributes or {})["http.request.method"] == "_OTHER"
    assert "http.request.method_original" not in (span.attributes or {})
    assert "FOO" not in repr(span.name) + repr(dict(span.attributes or {}))
    assert points(otel, **{"http.request.method": "_OTHER"})
    assert not [p for p in otel.metrics()[DURATION] if "FOO" in repr(dict(p.attributes))]


async def test_cancellation_is_not_an_error(otel: Telemetry) -> None:
    import asyncio

    from bast import _request_id
    from bast.observability.http import RequestTelemetry

    async def inner(scope: Any, receive: Any, send: Any) -> None:
        raise asyncio.CancelledError

    scope = {"type": "http", "method": "GET", "path": "/x", "headers": [], "scheme": "http", "query_string": b""}
    before = count(otel, **{"http.request.method": "GET"})
    with pytest.raises(asyncio.CancelledError):
        await RequestTelemetry(inner)(scope, None, None)  # type: ignore[arg-type]
    (span,) = server_spans(otel)
    assert span.status.status_code != StatusCode.ERROR
    assert "error.type" not in (span.attributes or {})
    assert count(otel, **{"http.request.method": "GET"}) == before + 1
    assert _request_id.request_id() is None


async def test_feature_off_has_no_middleware() -> None:
    app = Bast(modules=[APP], features=[], settings=Settings())
    async with client_for(app) as c:
        response = await c.post("/api/obs-say")
    assert "x-request-id" not in response.headers


async def test_cors_is_outside_and_answers_preflights_before_the_request_middleware(otel: Telemetry) -> None:
    origin = "https://app.example.com"
    app = Bast(modules=[APP], features=["observability"], settings=Settings(cors_allowed_origins=[origin]))
    names = [entry.cls.__name__ for entry in app.middleware]
    assert names == ["CorsLayer", "RequestTelemetry", "CrossSiteGuard"]  # the guard inside, so refusals are measured
    before = count(otel, **{"http.request.method": "OPTIONS"})
    async with client_for(app) as client:
        preflight = await client.options(
            "/api/obs-say", headers={"Origin": origin, "Access-Control-Request-Method": "POST"}
        )
        plain = await client.get("/api/obs-say", headers={"Origin": origin, "x-request-id": "cors-1"})
    assert preflight.status_code == 204 and "x-request-id" not in preflight.headers
    assert count(otel, **{"http.request.method": "OPTIONS"}) == before  # the preflight was never measured
    assert plain.headers["x-request-id"] == "cors-1"  # the CORS layer passes the id through
    assert plain.headers["access-control-allow-origin"] == origin


async def test_cross_site_refusal_is_observed_like_an_action_403(client: httpx.AsyncClient, otel: Telemetry) -> None:
    """The cross-site guard sits inside the request middleware: a refusal gets a request id, a SERVER span and a
    duration point, as an action's 403 does. It is refused before routing, so it has no `http.route`."""
    forbidden = {"http.request.method": "POST", "http.response.status_code": 403}
    before = count(otel, **forbidden)
    denied = await client.post("/api/obs-deny")
    refused = await client.post(
        "/api/obs-say", headers={"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site", "x-request-id": "csrf-1"}
    )
    assert denied.status_code == refused.status_code == 403
    assert refused.json()["error"]["message"] == "Cross-site request refused"
    assert HEX32.fullmatch(denied.headers["x-request-id"]) and refused.headers["x-request-id"] == "csrf-1"
    by_id = {(span.attributes or {})["bast.request_id"]: span for span in server_spans(otel)}
    for request_id in (denied.headers["x-request-id"], "csrf-1"):
        span = by_id[request_id]
        assert (span.attributes or {})["http.response.status_code"] == 403
        assert span.status.status_code != StatusCode.ERROR
    assert "http.route" not in (by_id["csrf-1"].attributes or {})
    assert count(otel, **forbidden) == before + 2


async def test_cross_site_guard_is_the_innermost_feature_middleware(monkeypatch: pytest.MonkeyPatch) -> None:
    """CORS outermost, then every module's own request middleware, then the guard, then the app's middleware."""

    class Outer:
        def __init__(self, app: Any) -> None:
            self.app = app

        async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
            await self.app(scope, receive, send)

    class Own(Outer):
        pass

    install = bast_app.install_modules

    def installing(features: frozenset[str], built: Bast) -> Hooks:
        hooks = install(features, built)
        hooks.middleware = (*hooks.middleware, Middleware(Outer))
        return hooks

    monkeypatch.setattr(bast_app, "install_modules", installing)
    app = Bast(
        modules=[APP],
        features=["observability"],
        settings=Settings(cors_allowed_origins=["https://app.example.com"]),
        middleware=[Own],
    )
    names = [entry.cls.__name__ for entry in app.middleware]
    assert names == ["CorsLayer", "RequestTelemetry", "Outer", "CrossSiteGuard", "Own"]
