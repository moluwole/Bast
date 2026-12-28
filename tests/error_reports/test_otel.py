"""The `otel` reporter: what is in the log record it hands to OpenTelemetry, and what never is."""

import logging
import subprocess
import sys
import threading
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from opentelemetry.logs import SeverityNumber
from opentelemetry.sdk.logs import LoggerProvider, ReadableLogRecord
from opentelemetry.sdk.logs.export import InMemoryLogRecordExporter, SimpleLogRecordProcessor

import bast
from bast.error_reports import ErrorEvent, ErrorException, ErrorFrame, flush, register_error_reporter, report_error
from bast.error_reports.reporter import reporter_factory
from bast.error_reports.reporters.otel import STACK_SIZE, OtelReporter
from bast.errors import ConfigurationError
from bast.settings import Settings
from tests.error_reports.test_doors import DOORS, running
from tests.support.error_reports import reported, reporting_app, reporting_settings

pytestmark = pytest.mark.usefixtures("fresh_process")  # only Bast's own models, as in an app of its own

RAISED = ErrorFrame(file="shop/orders.py", function="handle", line=12, module="shop.orders", in_app=True)
CALLER = ErrorFrame(file="bast/pipeline.py", function="run_action", line=269, module="bast.pipeline", in_app=False)
EVENT = ErrorEvent(
    id="0" * 32, time=datetime(2026, 1, 2, 3, 4, 5, 6, tzinfo=UTC), level="error", logger="bast.rest",
    message="Unhandled error in action %s", type="OrderFailed",
    exceptions=(
        ErrorException(type="OrderFailed", module="shop.errors", frames=(CALLER, RAISED)),
        ErrorException(type="KeyError", module=None, frames=(RAISED,)),
    ),
    service="shop", environment="staging", release="1.2", action="create_order", door="rest", actor_type="user",
    request_id="r1", trace_id="a" * 32, span_id="b" * 16, trace_sampled=True, repeats=3, tags={"team": "orders"},
)  # fmt: skip
STACK = """\
Traceback (most recent call last):
  File "shop/orders.py", line 12, in handle
KeyError

Traceback (most recent call last):
  File "bast/pipeline.py", line 269, in run_action
  File "shop/orders.py", line 12, in handle
shop.errors.OrderFailed"""


class Sdk:
    """An OpenTelemetry SDK that keeps what it would export."""

    def __init__(self) -> None:
        self.exporter = InMemoryLogRecordExporter()
        self.provider = LoggerProvider(shutdown_on_exit=False)
        self.provider.add_log_record_processor(SimpleLogRecordProcessor(self.exporter))

    def records(self) -> list[ReadableLogRecord]:
        return list(self.exporter.get_finished_logs())


@pytest.fixture
def sdk() -> Sdk:
    return Sdk()


def sent(sdk: Sdk, event: ErrorEvent = EVENT) -> ReadableLogRecord:
    OtelReporter(provider=sdk.provider).send(event)
    [record] = sdk.records()
    return record


def attributes(sdk: Sdk, event: ErrorEvent) -> dict[str, Any]:
    return dict(sent(sdk, event).log_record.attributes or {})


# --- the record -------------------------------------------------------------------------------------


def test_the_record_holds_the_event_and_nothing_else(sdk: Sdk) -> None:
    found = sent(sdk)
    record, scope = found.log_record, found.instrumentation_scope
    assert dict(record.attributes or {}) == {
        "exception.type": "shop.errors.OrderFailed",
        "exception.stacktrace": STACK,
        "error.kind": "shop.errors.OrderFailed",
        "error.stack": STACK,
        "team": "orders",
        "bast.event_id": "0" * 32,
        "bast.logger": "bast.rest",
        "bast.service": "shop",
        "bast.environment": "staging",
        "bast.release": "1.2",
        "bast.action": "create_order",
        "bast.via": "rest",
        "bast.actor_type": "user",
        "bast.request_id": "r1",
        "bast.repeats": 3,
    }
    assert (record.body, record.event_name) == ("Unhandled error in action %s", "exception")
    assert (record.severity_number, record.severity_text) == (SeverityNumber.ERROR, "ERROR")
    assert record.timestamp == 1_767_323_045_000_006_000
    assert record.exception is None
    assert scope is not None and (scope.name, scope.version) == ("bast", bast.__version__)


def test_the_record_is_in_the_events_trace_whatever_thread_sends_it(sdk: Sdk) -> None:
    thread = threading.Thread(target=sent, args=(sdk,))
    thread.start()
    thread.join()
    [found] = sdk.records()
    record = found.log_record
    assert (record.trace_id, record.span_id) == (int("a" * 32, 16), int("b" * 16, 16))
    assert record.trace_flags == 1


def test_an_unsampled_trace_is_marked_so(sdk: Sdk) -> None:
    assert sent(sdk, replace(EVENT, trace_sampled=False)).log_record.trace_flags == 0


def test_an_event_without_a_trace_does_not_take_the_threads_own(sdk: Sdk) -> None:
    """A free-threaded Python starts a thread in the context of the request that started it."""
    from opentelemetry import trace
    from opentelemetry.trace import NonRecordingSpan, SpanContext

    with trace.use_span(NonRecordingSpan(SpanContext(1, 2, False))):
        record = sent(sdk, replace(EVENT, trace_id=None, span_id=None, trace_sampled=None)).log_record
    assert (record.trace_id, record.span_id) == (0, 0)


def test_a_critical_error_is_fatal(sdk: Sdk) -> None:
    record = sent(sdk, replace(EVENT, level="critical")).log_record
    assert (record.severity_number, record.severity_text) == (SeverityNumber.FATAL, "FATAL")


def test_what_the_app_asked_for_is_sent(sdk: Sdk) -> None:
    frame = replace(RAISED, source="raise OrderFailed")
    error = ErrorException(type="OrderFailed", module=None, frames=(frame,), message="no stock")
    found = attributes(
        sdk, replace(EVENT, exceptions=(error,), actor_id="7", organization_id="3", server_name="web-1")
    )
    assert found["exception.message"] == found["error.message"] == "no stock"
    assert found["error.stack"].endswith("in handle\n    raise OrderFailed\nOrderFailed: no stock")
    assert (found["bast.actor_id"], found["bast.organization_id"], found["bast.server_name"]) == ("7", "3", "web-1")


def test_a_job_without_an_exception_names_its_error(sdk: Sdk) -> None:
    event = replace(EVENT, type="AttemptsExhausted", exceptions=(), job="orders.sync", job_id="j1", attempt=4)
    found = attributes(sdk, event)
    assert found["exception.type"] == found["error.kind"] == "AttemptsExhausted"
    assert (found["bast.job"], found["bast.job_id"], found["bast.attempt"]) == ("orders.sync", "j1", 4)
    assert "exception.stacktrace" not in found and "error.stack" not in found


def test_an_error_without_an_exception_says_where_it_was_logged(sdk: Sdk) -> None:
    where = ErrorFrame(file="stock.py", function="load", line=7, module=None, in_app=True)
    record = sent(sdk, replace(EVENT, type=None, exceptions=(), logged_in=where)).log_record
    found = dict(record.attributes or {})
    assert record.event_name is None and "exception.type" not in found and "error.kind" not in found
    assert (found["code.file.path"], found["code.function.name"], found["code.line.number"]) == ("stock.py", "load", 7)


def test_hook_tags_do_not_replace_basts(sdk: Sdk) -> None:
    found = attributes(sdk, replace(EVENT, tags={"bast.action": "x", "exception.type": "y", "team": "z"}))
    assert (found["bast.action"], found["exception.type"], found["team"]) == (
        "create_order", "shop.errors.OrderFailed", "z",
    )  # fmt: skip


def test_a_long_stack_keeps_both_ends(sdk: Sdk) -> None:
    """Loki refuses a record with more than 64 KB of attributes, and the stack is in it twice."""
    first = replace(EVENT.exceptions[1], type="RootCause", message="é" * 40_000)
    found = attributes(sdk, replace(EVENT, exceptions=(EVENT.exceptions[0], first)))
    stack = found["error.stack"]
    assert len(stack.encode()) <= STACK_SIZE
    assert stack.startswith("Traceback") and "RootCause" in stack and stack.endswith("shop.errors.OrderFailed")
    assert "\n[...]\n" in stack


def test_text_that_cannot_be_encoded_does_not_lose_the_batch(sdk: Sdk) -> None:
    """OTLP is UTF-8: one lone surrogate would raise in the exporter, for every record beside it."""
    error = replace(EVENT.exceptions[0], message="bad \ud800")
    event = replace(EVENT, message="m \ud800", exceptions=(error,), tags={"t\ud800": "\ud800"})
    record = sent(sdk, event).log_record
    assert str(record.body) == "m ?"
    for name, value in (record.attributes or {}).items():
        name.encode()
        str(value).encode()


# --- privacy, through a real error ------------------------------------------------------------------


def test_no_exception_text_and_no_full_path_with_every_option_off(sdk: Sdk, tmp_path: Path) -> None:
    """Through a cause and a group; the SDK would write both if it were given the exception."""
    code = tmp_path / "home-of-ada" / "stock.py"
    code.parent.mkdir()
    code.write_text("def load():\n    raise KeyError('mark-cause')  # mark-source\n")
    space: dict[str, Any] = {"__name__": "stock"}
    exec(compile(code.read_text(), str(code), "exec"), space)

    def fail() -> None:
        try:
            space["load"]()
        except KeyError as exc:
            inner = ValueError("mark-member")
            inner.add_note("mark-note")
            try:
                raise RuntimeError("mark-context")
            except RuntimeError:
                try:
                    raise inner
                except ValueError as member:
                    raise ExceptionGroup("mark-group", [member, OSError("mark-second")]) from exc

    with reported():
        register_error_reporter("memory", lambda settings: OtelReporter(provider=sdk.provider))
        reporting_app()
        try:
            fail()
        except ExceptionGroup as group:
            report_error(group)
        assert flush(5)
    [found] = sdk.records()
    text = found.to_json()
    assert "mark-" not in text
    for path in ("home-of-ada", str(tmp_path), str(Path(__file__).parent), str(Path.home())):
        assert path not in text
    stack = str((found.log_record.attributes or {})["error.stack"])
    assert [name for name in ("KeyError", "RuntimeError", "ValueError", "OSError", "ExceptionGroup") if name not in stack] == []
    assert 'File "stock.py", line 2, in load' in stack


async def test_a_websocket_actions_error_is_in_its_trace_at_sentry_and_at_otel(
    sdk: Sdk, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    from bast.error_reports.reporters.sentry import SentryReporter
    from tests.error_reports.test_sentry import DSN, Keeping

    spans = InMemorySpanExporter()
    tracing = TracerProvider(shutdown_on_exit=False)
    tracing.add_span_processor(SimpleSpanProcessor(spans))

    def tracer(name: str, version: str) -> trace.Tracer:
        return tracing.get_tracer(name, version)

    monkeypatch.setattr(trace, "get_tracer", tracer)
    monkeypatch.setattr(Keeping, "sent", [])
    async with running(tmp_path, monkeypatch) as run:
        await DOORS["websocket"].fail(run)
        [event] = run.sent()
    SentryReporter(DSN, transport=Keeping).send(event)
    OtelReporter(provider=sdk.provider).send(event)
    [span] = [each for each in spans.get_finished_spans() if each.name == "explode"]
    assert span.context is not None
    ids = {"trace_id": format(span.context.trace_id, "032x"), "span_id": format(span.context.span_id, "016x")}
    [envelope] = Keeping.sent
    assert json.loads(envelope.rstrip(b"\n").split(b"\n")[2])["contexts"]["trace"] == ids
    [found] = sdk.records()
    assert (found.log_record.trace_id, found.log_record.span_id) == (span.context.trace_id, span.context.span_id)


# --- turning it on, and off -------------------------------------------------------------------------


def test_the_name_otel_builds_it() -> None:
    assert isinstance(reporter_factory("otel")(Settings()), OtelReporter)


def test_it_is_refused_without_the_extra(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "opentelemetry.logs", None)
    monkeypatch.delattr("opentelemetry.logs", raising=False)
    with pytest.raises(ConfigurationError) as caught:
        reporter_factory("otel")(Settings())
    assert str(caught.value) == (
        "ERROR_REPORTERS names otel, but opentelemetry-api 1.46 or later is not installed: pip install 'Bast[otel]'"
    )


def test_an_sdk_set_up_after_the_app_is_used() -> None:
    code = """
from bast import Bast, report_error
from bast.error_reports import flush
from bast.settings import Settings
from opentelemetry.logs import set_logger_provider
from opentelemetry.sdk.logs import LoggerProvider
from opentelemetry.sdk.logs.export import InMemoryLogRecordExporter, SimpleLogRecordProcessor
Bast(features=[], settings=Settings(error_reporters=["otel"]))
exporter = InMemoryLogRecordExporter()
provider = LoggerProvider()
provider.add_log_record_processor(SimpleLogRecordProcessor(exporter))
set_logger_provider(provider)
report_error(LookupError())
assert flush()
print([str(each.log_record.attributes["error.kind"]) for each in exporter.get_finished_logs()])
"""
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert done.stdout.strip() == "['LookupError']", done.stderr


class Provider:
    """Stands in for the app's SDK where a test needs to see or steer its flush."""

    def __init__(self, answer: bool = True) -> None:
        self.answer = answer
        self.asked: list[int] = []

    def force_flush(self, timeout_millis: int) -> bool:
        self.asked.append(timeout_millis)
        return self.answer


def test_closing_flushes_the_apps_sdk_and_leaves_it_running(sdk: Sdk) -> None:
    reporter = OtelReporter(provider=sdk.provider)
    reporter.close(1)
    reporter.send(EVENT)
    assert len(sdk.records()) == 1


@pytest.mark.parametrize("answer", [True, False])
def test_a_flush_that_did_not_finish_is_logged(answer: bool, caplog: pytest.LogCaptureFixture) -> None:
    provider: Any = Provider(answer)
    OtelReporter(provider=provider).close(1.5)
    assert provider.asked == [1500]
    lines = [r.getMessage() for r in caplog.records if r.name == "bast.error_reports"]
    assert lines == ([] if answer else ["OpenTelemetry did not confirm that the last error events were sent"])


def test_an_exporter_that_fails_makes_no_new_event(caplog: pytest.LogCaptureFixture) -> None:
    """The SDK logs the failure as an ERROR; reporting that would fail, and log, again."""
    from opentelemetry.sdk.logs.export import BatchLogRecordProcessor

    class Broken(InMemoryLogRecordExporter):
        tries = 0

        def export(self, batch: Any) -> Any:
            Broken.tries += len(batch)
            raise OSError("no route")

    provider = LoggerProvider(shutdown_on_exit=False)
    provider.add_log_record_processor(BatchLogRecordProcessor(Broken(), schedule_delay_millis=10_000))
    with reported():
        register_error_reporter("memory", lambda settings: OtelReporter(provider=provider))
        reporting_app()
        logging.getLogger("shop").error("x")
        assert flush(5)
        for _ in range(3):
            provider.force_flush()
            assert flush(5)
    provider.shutdown()
    assert Broken.tries == 1
    assert any(r.name.startswith("opentelemetry.") and r.levelno == logging.ERROR for r in caplog.records)


def test_both_tools_get_the_event_when_one_fails(sdk: Sdk) -> None:
    class Down:
        def send(self, event: ErrorEvent) -> None:
            raise OSError

        def close(self, timeout: float) -> None: ...

    with reported():
        register_error_reporter("memory", lambda settings: Down())
        register_error_reporter("otel", lambda settings: OtelReporter(provider=sdk.provider))
        reporting_app(settings=reporting_settings(error_reporters=["memory", "otel"]))
        report_error(LookupError())
        assert flush(5)
    assert len(sdk.records()) == 1


def test_the_time_is_exact(sdk: Sdk) -> None:
    later = EVENT.time + timedelta(microseconds=1)
    assert sent(sdk, replace(EVENT, time=later)).log_record.timestamp == 1_767_323_045_000_007_000


def test_a_close_asks_the_apps_global_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = Provider()
    monkeypatch.setattr("opentelemetry.logs.get_logger_provider", lambda: provider)
    OtelReporter().close(1)
    assert provider.asked == [1000]


def test_a_close_ends_in_time_though_the_sdk_does_not(caplog: pytest.LogCaptureFixture) -> None:
    """The SDK's own flush takes as long as its exporter does, whatever it is asked."""
    stop = threading.Event()

    class Slow(Provider):
        def force_flush(self, timeout_millis: int) -> bool:
            return stop.wait(10)

    slow: Any = Slow()
    began = time.monotonic()
    OtelReporter(provider=slow).close(0.1)
    assert time.monotonic() - began < 5
    stop.set()
    assert "did not confirm" in caplog.text


def test_a_flush_that_raises_is_logged_by_its_class(caplog: pytest.LogCaptureFixture) -> None:
    class Broken(Provider):
        def force_flush(self, timeout_millis: int) -> bool:
            raise ValueError("mark-secret")

    broken: Any = Broken()
    OtelReporter(provider=broken).close(1)
    assert "did not confirm" in caplog.text and "ValueError" in caplog.text and "mark-secret" not in caplog.text
