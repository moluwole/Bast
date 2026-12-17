"""The action middleware: one INTERNAL span per action a door runs, and the action duration."""

import asyncio
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.trace import SpanKind, StatusCode

from bast import Bast, Settings, policies
from bast._action_chain import ActionCall
from bast._context import Actor, ActorType, context, system
from bast.hooks import get_hooks
from bast.jobs import worker
from bast.jobs.runtime import runtime
from bast.observability.actions import action_telemetry
from tests.observability.conftest import Telemetry
from tests.support.mcp import TOOLBOX, mcp_client, running

pytestmark = pytest.mark.usefixtures("fresh_process")  # each test builds an app: no actions left from other tests

APP = "tests.apps.obshttp"
DURATION = "bast.action.duration"
SECRET_TEXT = "needle-in-the-action-input"
KEYS = {"bast.action", "bast.via", "bast.outcome"}


@pytest.fixture
def app() -> Bast:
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


def action_spans(otel: Telemetry) -> list[ReadableSpan]:
    return [span for span in otel.spans() if span.kind is SpanKind.INTERNAL]


def points(otel: Telemetry, **attributes: Any) -> list[Any]:
    return [
        p
        for p in otel.metrics().get(DURATION, [])
        if all(p.attributes.get(key) == value for key, value in attributes.items())
    ]


def count(otel: Telemetry, **attributes: Any) -> int:
    return sum(p.count for p in points(otel, **attributes))


async def test_rest_action_span_is_under_the_http_span(client: httpx.AsyncClient, otel: Telemetry) -> None:
    assert (await client.post("/api/obs-say")).status_code == 200
    [span] = action_spans(otel)
    assert span.name == "obs_say"
    assert span.attributes is not None
    assert dict(span.attributes) == {
        "bast.action": "obs_say",
        "bast.via": "rest",
        "bast.actor_type": "anonymous",
        "bast.outcome": "succeeded",
    }
    assert span.status.status_code is not StatusCode.ERROR
    [http_span] = [s for s in otel.spans() if s.kind is SpanKind.SERVER]
    assert span.parent is not None and span.parent.span_id == http_span.context.span_id
    assert span.context.trace_id == http_span.context.trace_id


async def test_duration_recorded_with_exactly_three_attributes(client: httpx.AsyncClient, otel: Telemetry) -> None:
    before = count(otel, **{"bast.action": "obs_say"})
    await client.post("/api/obs-say")
    await client.post("/api/obs-say")
    [point] = points(otel, **{"bast.action": "obs_say", "bast.via": "rest", "bast.outcome": "succeeded"})
    assert set(point.attributes) == KEYS
    assert count(otel, **{"bast.action": "obs_say"}) - before == 2
    metric = next(
        m
        for r in otel.reader.get_metrics_data().resource_metrics  # type: ignore[union-attr]
        for s in r.scope_metrics
        for m in s.metrics
        if m.name == DURATION
    )
    assert metric.unit == "s"


@pytest.mark.parametrize(
    ("path", "action", "outcome", "status"),
    [
        ("/api/obs-deny", "obs_deny", "denied", 403),
        ("/api/obs-invalid", "obs_invalid", "invalid", 422),
        ("/api/obs-missing", "obs_missing", "invalid", 404),
    ],
)
async def test_refusals_set_the_outcome_and_leave_the_status(
    client: httpx.AsyncClient, otel: Telemetry, path: str, action: str, outcome: str, status: int
) -> None:
    assert (await client.post(path)).status_code == status
    [span] = action_spans(otel)
    assert span.name == action
    assert span.attributes is not None
    assert span.attributes["bast.outcome"] == outcome
    assert "error.type" not in span.attributes
    assert span.status.status_code is StatusCode.UNSET
    assert span.events == ()
    assert count(otel, **{"bast.action": action, "bast.outcome": outcome}) == 1


async def test_failure_is_an_error_with_the_class_name_only(client: httpx.AsyncClient, otel: Telemetry) -> None:
    assert (await client.post("/api/obs-break")).status_code == 500
    span = next(s for s in action_spans(otel) if s.name == "obs_break")
    assert span.attributes is not None
    assert span.attributes["bast.outcome"] == "failed"
    assert span.attributes["error.type"] == "RuntimeError"
    assert span.status.status_code is StatusCode.ERROR
    assert span.status.description is None
    assert span.events == ()
    assert count(otel, **{"bast.action": "obs_break", "bast.outcome": "failed"}) == 1


async def test_the_original_error_reaches_the_door(client: httpx.AsyncClient, otel: Telemetry) -> None:
    response = await client.post("/api/obs-deny")
    assert response.json()["error"]["code"] == "forbidden"  # the middleware re-raised the refusal untouched


async def test_graphql_two_root_fields_two_spans_one_http_span(client: httpx.AsyncClient, otel: Telemetry) -> None:
    query = f'query {{ obsSay {{ ok }} obsEcho(text: "{SECRET_TEXT}") {{ ok }} }}'
    response = await client.post("/graphql", json={"query": query})
    assert response.status_code == 200 and "errors" not in response.json(), response.text
    spans = action_spans(otel)
    assert sorted(s.name for s in spans) == ["obs_echo", "obs_say"]
    assert {s.attributes["bast.via"] for s in spans if s.attributes} == {"graphql"}
    [http_span] = [s for s in otel.spans() if s.kind is SpanKind.SERVER]
    assert {s.parent.span_id for s in spans if s.parent} == {http_span.context.span_id}


async def test_no_input_or_identity_in_any_attribute(client: httpx.AsyncClient, otel: Telemetry) -> None:
    headers = {"x-token-note": "tok-SECRET-123", "x-forwarded-for": "4242"}  # headers the action never needs
    await client.post("/api/obs-echo", json={"text": SECRET_TEXT}, headers=headers)
    await client.post("/api/obs-deny", headers=headers)
    await client.post("/api/obs-break", headers=headers)
    needles = (SECRET_TEXT, "4242", "tok-SECRET-123", sys.modules[APP].FAILURE_MESSAGE)
    spans = action_spans(otel)
    assert len(spans) == 3
    for span in spans:
        assert span.attributes is not None
        shown = " ".join(f"{k}={v}" for k, v in span.attributes.items()) + span.name
        assert not any(needle in shown for needle in needles), shown
    for point in points(otel):
        assert not any(needle in str(dict(point.attributes)) for needle in needles)


async def test_cancellation_is_re_raised_and_is_no_outcome(app: Bast, otel: Telemetry) -> None:
    call = ActionCall(
        action="obs_cancelled",
        via="rest",
        actor=system("test"),
        organization_id=None,
        headers={},
        client=None,
        client_address=None,
        input={},
    )

    async def cancelled() -> Any:
        raise asyncio.CancelledError

    before = count(otel, **{"bast.action": "obs_cancelled"})
    with pytest.raises(asyncio.CancelledError):
        await action_telemetry(call, cancelled)
    [span] = action_spans(otel)
    assert span.status.status_code is StatusCode.UNSET
    assert span.attributes is not None and "error.type" not in span.attributes and "bast.outcome" not in span.attributes
    assert count(otel, **{"bast.action": "obs_cancelled"}) == before


async def test_value_is_returned_unchanged(app: Bast, otel: Telemetry) -> None:
    call = ActionCall(
        action="obs_value", via="tool", actor=system("test"), organization_id=None, headers={}, client=None, client_address=None, input={}
    )
    sentinel = object()
    calls = 0

    async def call_next() -> Any:
        nonlocal calls
        calls += 1
        return sentinel

    assert await action_telemetry(call, call_next) is sentinel
    assert calls == 1


async def test_tool_door_via_is_tool(settings: Settings, otel: Telemetry) -> None:
    sys.modules.pop(TOOLBOX, None)
    policies._policies.pop("toolbox.refused", None)  # pyright: ignore[reportPrivateUsage]
    kernel = settings.model_copy(update={"database_url": None, "app_key": None})
    toolbox = Bast(modules=[TOOLBOX], features=("mcp", "observability"), settings=kernel)
    async with running(toolbox), mcp_client(toolbox) as mcp:
        await mcp.call_tool("echo", {"text": "hi"})
    span = next(s for s in action_spans(otel) if s.name == "echo")
    assert span.attributes is not None
    assert span.attributes["bast.via"] == "tool"
    assert span.attributes["bast.outcome"] == "succeeded"


JOBS_APP = "tests.apps.obsjobs"


async def test_a_job_run_has_a_job_span_and_no_action_span(otel: Telemetry) -> None:
    sys.modules.pop(JOBS_APP, None)
    Bast(modules=[JOBS_APP], features=["observability", "jobs"], settings=Settings(queue_driver="memory"))
    try:
        async with context(actor=system("test"), org=None):
            await getattr(sys.modules[JOBS_APP], "ObsQuiet").dispatch()
        stop = asyncio.Event()
        await asyncio.wait_for(
            worker.work(runtime(), ("default",), concurrency=1, stop=stop, report=lambda line: stop.set(), wait=0.01),
            timeout=10,
        )
    finally:
        await runtime().close()
    assert [s.name for s in otel.spans() if s.name == "job obs_quiet"] == ["job obs_quiet"]
    assert action_spans(otel) == []


def test_feature_installs_the_middleware_only_when_on(app: Bast) -> None:
    assert action_telemetry in get_hooks().action_middleware
    Bast(modules=[APP], features=[], settings=Settings())  # a second app, without the feature, resets the hooks
    assert action_telemetry not in get_hooks().action_middleware


async def test_actor_kind_is_recorded_and_the_actor_id_is_not(otel: Telemetry) -> None:
    """A user and an API key as the caller: `bast.actor_type` says which, and neither id (nor organization, header
    or input) is in any span attribute or metric attribute."""
    needles = ("user-id-7788", "key-id-9911", "4321", "tok-SECRET-456", SECRET_TEXT)
    kinds: list[tuple[ActorType, str]] = [("user", "user-id-7788"), ("api_key", "key-id-9911")]
    for actor_type, actor_id in kinds:
        call = ActionCall(
            action=f"obs_as_{actor_type}",
            via="rest",
            actor=Actor(type=actor_type, id=actor_id, roles=frozenset({"admin"})),
            organization_id=4321,
            headers={"authorization": "tok-SECRET-456"},
            client="203.0.113.9",
            client_address="203.0.113.9",
            input={"text": SECRET_TEXT},
        )

        async def call_next() -> str:
            return "done"

        await action_telemetry(call, call_next)
    spans = {s.name: s for s in action_spans(otel)}
    assert spans["obs_as_user"].attributes is not None
    assert spans["obs_as_user"].attributes["bast.actor_type"] == "user"
    assert spans["obs_as_api_key"].attributes is not None
    assert spans["obs_as_api_key"].attributes["bast.actor_type"] == "api_key"
    shown = [repr(dict(s.attributes or {})) + s.name for s in spans.values()]
    shown += [repr(dict(p.attributes)) for p in points(otel)]
    assert not any(needle in text for needle in needles for text in shown)


async def test_unauthenticated_is_the_outcome_denied(app: Bast, otel: Telemetry) -> None:
    from bast.errors import Unauthenticated

    call = ActionCall(
        action="obs_unauth", via="rest", actor=system("test"), organization_id=None, headers={}, client=None, client_address=None, input={}
    )

    async def refuse() -> Any:
        raise Unauthenticated("no")

    with pytest.raises(Unauthenticated):
        await action_telemetry(call, refuse)
    [span] = [s for s in action_spans(otel) if s.name == "obs_unauth"]
    assert span.attributes is not None and span.attributes["bast.outcome"] == "denied"
    assert span.status.status_code is StatusCode.UNSET
    assert count(otel, **{"bast.action": "obs_unauth", "bast.outcome": "denied"}) == 1


async def test_an_organization_that_is_not_the_callers_is_the_outcome_denied(app: Bast, otel: Telemetry) -> None:
    """`OrganizationNotFound` is a NotFound for the client, but a refused caller for operators: probing
    organization ids counts as denied, not invalid."""
    from bast.hooks import OrganizationNotFound

    call = ActionCall(
        action="obs_org", via="rest", actor=system("test"), organization_id=1, headers={}, client=None, client_address=None, input={}
    )

    async def refuse() -> Any:
        raise OrganizationNotFound(system("test"))

    with pytest.raises(OrganizationNotFound):
        await action_telemetry(call, refuse)
    assert count(otel, **{"bast.action": "obs_org", "bast.outcome": "denied"}) == 1
