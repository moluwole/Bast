"""An error event is in the trace of the action that failed, though the error is logged after the action's span has
ended (and, over a WebSocket, with no other span open)."""

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from opentelemetry import trace
from opentelemetry.trace import NonRecordingSpan, SpanContext, TraceFlags

from bast import Bast
from bast._context import remember_span, system
from bast.error_reports import report_error
from bast.observability.actions import action_telemetry
from tests.error_reports.test_doors import DOORS, running
from tests.observability.conftest import Telemetry
from tests.support.error_reports import reported, reporting_app

pytestmark = pytest.mark.usefixtures("fresh_process")

KEPT = ("a" * 32, "b" * 16, True)


@pytest.mark.parametrize("name", ["rest", "graphql", "tool", "websocket", "page_action", "policy"])
async def test_the_event_names_the_actions_span(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, otel: Telemetry
) -> None:
    async with running(tmp_path, monkeypatch) as run:
        otel.exporter.clear()
        await DOORS[name].fail(run)
        [event] = run.sent()
        [span] = [span for span in otel.spans() if span.name == DOORS[name].action]
    assert span.context is not None
    assert (event.trace_id, event.span_id, event.trace_sampled) == (
        format(span.context.trace_id, "032x"), format(span.context.span_id, "016x"), True,
    )  # fmt: skip


async def test_an_action_the_apps_code_ran_inside_another_counts_to_the_outer_ones_span(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, otel: Telemetry
) -> None:
    """`run_action` opens no span."""
    async with running(tmp_path, monkeypatch) as run:
        otel.exporter.clear()
        await DOORS["nested_action"].fail(run)
        [event] = run.sent()
        [span] = [span for span in otel.spans() if span.name == "explode_inside"]
    assert span.context is not None
    assert (event.action, event.span_id) == ("explode", format(span.context.span_id, "016x"))


async def test_an_error_outside_an_action_names_the_requests_span(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, otel: Telemetry
) -> None:
    async with running(tmp_path, monkeypatch) as run:
        otel.exporter.clear()
        await DOORS["middleware"].fail(run)
        [event] = run.sent()
        [span] = otel.spans()
    assert span.context is not None and event.span_id == format(span.context.span_id, "016x")


async def test_a_trace_that_is_not_sampled_is_said_to_be_so() -> None:
    context = trace.set_span_in_context(NonRecordingSpan(SpanContext(1, 2, False, TraceFlags.get_default())))
    with reported() as events:
        reporting_app()
        with trace.use_span(trace.get_current_span(context)):
            report_error(LookupError())
        report_error(LookupError())
        inside, outside = events.sent()
    assert (inside.trace_id, inside.trace_sampled) == (f"{1:032x}", False)
    assert (outside.trace_id, outside.span_id, outside.trace_sampled) == (None, None, None)


def test_a_kept_span_is_used_once() -> None:
    """An app may keep an exception and raise it again: the second failure is not in the first one's trace."""
    error = LookupError()
    with reported() as events:
        reporting_app()
        remember_span(error, KEPT)
        report_error(error)
        vars(error).pop("__bast_reported__")  # as when more than `ONCE_FOR` seconds have passed
        report_error(error)
        first, second = events.sent()
    assert (first.trace_id, first.span_id, first.trace_sampled) == KEPT
    assert second.trace_id is None


def test_the_span_of_a_cause_counts() -> None:
    """A door may wrap what the action raised."""
    cause, error = LookupError(), RuntimeError()
    error.__cause__ = cause
    with reported() as events:
        reporting_app()
        remember_span(cause, KEPT)
        report_error(error)
        [event] = events.sent()
    assert (event.trace_id, event.span_id) == KEPT[:2]


def test_a_span_kept_in_another_trace_does_not_count() -> None:
    """An app may keep an error, and raise another from it in a later request."""
    context = trace.set_span_in_context(NonRecordingSpan(SpanContext(1, 2, False, TraceFlags.get_default())))
    saved, error = LookupError(), RuntimeError()
    error.__cause__ = saved
    with reported() as events:
        reporting_app()
        remember_span(saved, KEPT)
        with trace.use_span(trace.get_current_span(context)):
            report_error(error)
        [event] = events.sent()
    assert (event.trace_id, event.span_id) == (f"{1:032x}", f"{2:016x}")


async def test_nothing_is_kept_on_an_exception_with_reporting_off(otel: Telemetry) -> None:
    error = LookupError()

    async def fail() -> Any:
        raise error

    Bast(features=[])
    call: Any = SimpleNamespace(action="x", via="rest", actor=system("test"))
    with pytest.raises(LookupError):
        await action_telemetry(call, fail)
    assert vars(error) == {}


async def test_only_plain_ids_are_kept_on_an_exception(otel: Telemetry) -> None:
    error = LookupError()

    async def fail() -> Any:
        raise error

    call: Any = SimpleNamespace(action="x", via="rest", actor=system("test"))
    with reported():
        reporting_app()
        with pytest.raises(LookupError):
            await action_telemetry(call, fail)
    [kept] = vars(error).values()
    assert [type(each) for each in kept] == [str, str, bool]
