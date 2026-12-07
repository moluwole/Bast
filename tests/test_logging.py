"""`bast.logging`: JSON log lines carrying the request id, the action and actor, the job and the trace."""

import json
import logging
import os
import re
import subprocess
import sys
import textwrap
from collections.abc import Iterator
from datetime import datetime
from io import StringIO
from pathlib import Path
from typing import Any

import pytest

import bast
from bast import _request_id
from bast._context import open_context
from bast.actors import ActorRef
from bast.jobs.drivers.memory import MemoryDriver
from bast.jobs.envelope import Envelope, JobStatus
from bast.jobs.runtime import running_job
from bast.logging import ContextFilter, JsonFormatter
from tests.observability.conftest import Telemetry, otel  # noqa: F401  # otel: the fixture, shared from its directory

REPO = Path(__file__).resolve().parent.parent
HEX32 = re.compile(r"^[0-9a-f]{32}$")
HEX16 = re.compile(r"^[0-9a-f]{16}$")


class Capture:
    """A logger whose lines go through the JSON formatter and the context filter into a buffer."""

    def __init__(self) -> None:
        self.stream = StringIO()
        self.logger = logging.getLogger("tests.bast_logging")
        self.logger.setLevel(logging.DEBUG)
        self.logger.propagate = False
        self.handler = logging.StreamHandler(self.stream)
        self.handler.setFormatter(JsonFormatter())
        self.handler.addFilter(ContextFilter())
        self.logger.addHandler(self.handler)

    def lines(self) -> list[str]:
        return self.stream.getvalue().splitlines()

    def records(self) -> list[dict[str, Any]]:
        return [json.loads(line) for line in self.lines()]

    def last(self) -> dict[str, Any]:
        return self.records()[-1]


@pytest.fixture
def capture() -> Iterator[Capture]:
    cap = Capture()
    yield cap
    cap.logger.removeHandler(cap.handler)


def test_plain_record_shape(capture: Capture) -> None:
    capture.logger.info("hello %s", "world")
    record = capture.last()
    assert set(record) == {"time", "level", "logger", "message"}
    assert record["time"].endswith("Z")
    assert record["level"] == "INFO"
    assert record["logger"] == "tests.bast_logging"
    assert record["message"] == "hello world"


async def test_inside_action_context(capture: Capture) -> None:
    async with open_context(
        actor=bast.system("seed"), org=None, via="rest", label="orders.approve",
        defer_events=False, read_only=False, audit_writes=False,
    ):  # fmt: skip
        capture.logger.info("approving")
    record = capture.last()
    assert record["action"] == "orders.approve"
    assert record["via"] == "rest"
    assert record["actor_type"] == "system"
    assert record["actor_id"] == "seed"
    assert "organization_id" not in record  # no organization on this context


def test_organization_id_field(capture: Capture) -> None:
    from bast._context import Context, _current

    token = _current.set(Context(actor=bast.system("seed"), organization_id=3, label="orders.approve"))
    try:
        capture.logger.info("x")
    finally:
        _current.reset(token)
    assert capture.last()["organization_id"] == 3


async def test_default_label_is_not_an_action(capture: Capture) -> None:
    async with bast.context(actor=bast.system("seed"), org=None):
        capture.logger.info("x")
    record = capture.last()
    assert "action" not in record
    assert record["actor_id"] == "seed"


def test_request_id_field(capture: Capture) -> None:
    token = _request_id.set_request_id("abc")
    try:
        capture.logger.info("inside")
    finally:
        _request_id.reset_request_id(token)
    capture.logger.info("outside")
    inside, outside = capture.records()
    assert inside["request_id"] == "abc"
    assert "request_id" not in outside


def test_accept_request_id() -> None:
    assert _request_id.accept_request_id("abc-DEF_1") == "abc-DEF_1"
    assert _request_id.accept_request_id("a" * 64) == "a" * 64
    for bad in (None, "", "a" * 65, "a b", "x\ny", '{"'):
        assert HEX32.match(_request_id.accept_request_id(bad)), bad


async def test_job_fields(capture: Capture) -> None:
    job = Envelope(
        job_id="job-1", name="record_run", queue="default", inputs={},
        actor=ActorRef(type="system", id="test", organization_id=None), organization_id=None, max_retries=3,
        timeout=60, enqueued_at=1.0, not_before=1.0, attempt=2,
    )  # fmt: skip
    driver = MemoryDriver(status_retention=3600, visibility_margin=30)
    with running_job(driver, job, JobStatus.queued(job)):
        capture.logger.info("running")
    record = capture.last()
    assert record["job"] == "record_run"
    assert record["job_id"] == "job-1"
    assert record["attempt"] == job.attempt + 1
    capture.logger.info("after")
    assert "job" not in capture.last()


def test_trace_ids_when_span_active(capture: Capture, otel: Telemetry) -> None:
    from bast.observability.telemetry import tracer

    capture.logger.info("before")
    with tracer().start_as_current_span("s"):
        capture.logger.info("inside")
    before, inside = capture.records()
    assert "trace_id" not in before
    assert HEX32.match(inside["trace_id"])
    assert HEX16.match(inside["span_id"])
    assert otel.spans()[0].name == "s"


def test_injection_stays_one_line(capture: Capture) -> None:
    capture.logger.info('a\n"}{x', extra={"weird": object(), "when": datetime.now()})
    assert len(capture.lines()) == 1
    record = capture.last()
    assert record["message"] == 'a\n"}{x'
    assert isinstance(record["weird"], str)
    assert isinstance(record["when"], str)


def test_exception_fields(capture: Capture) -> None:
    try:
        raise ValueError("boom")
    except ValueError:
        capture.logger.exception("failed")
    assert len(capture.lines()) == 1
    record = capture.last()
    assert record["exc_type"] == "ValueError"
    assert "ValueError" in record["traceback"]


def test_stack_info_is_written_as_stack(capture: Capture) -> None:
    capture.logger.warning("where am i", stack_info=True)
    record = capture.last()
    assert len(capture.lines()) == 1
    assert record["stack"].startswith("Stack (most recent call last):")
    assert "test_stack_info_is_written_as_stack" in record["stack"]
    capture.logger.warning("no stack")
    assert "stack" not in capture.last()


@pytest.mark.usefixtures("fresh_process")
async def test_no_input_or_header_in_any_log_line() -> None:
    """Whatever a request carries (an action's input, a header), the lines logged while it runs, context fields
    included, never hold it."""
    import httpx

    marker = "needle-in-the-log-marker"
    stream = StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    handler.addFilter(ContextFilter())
    root = logging.getLogger()
    level = root.level
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    try:
        app = bast.Bast(modules=["tests.apps.obshttp"], features=["observability"], settings=bast.Settings())
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            headers = {"x-note": marker, "authorization": f"Bearer {marker}", "cookie": f"s={marker}"}
            await client.post("/api/obs-echo", json={"text": marker}, headers=headers)
            await client.post("/api/obs-say", headers=headers)
            await client.post("/api/obs-deny", json={"text": marker}, headers=headers)
            await client.post("/api/obs-break", json={"text": marker}, headers=headers)
    finally:
        root.removeHandler(handler)
        root.setLevel(level)
    lines = stream.getvalue().splitlines()
    assert any(json.loads(line).get("action") for line in lines), lines  # the context fields were on the lines
    assert marker not in stream.getvalue()


def test_filter_never_raises_without_app() -> None:
    env = {key: value for key, value in os.environ.items() if not key.startswith("PYTEST_")}
    code = textwrap.dedent(
        """
        import logging, sys
        from bast.logging import CONTEXT_FIELDS, ContextFilter

        record = logging.LogRecord("x", logging.INFO, "x.py", 1, "m", None, None)
        assert ContextFilter().filter(record) is True
        assert not [f for f in CONTEXT_FIELDS if hasattr(record, f)], vars(record)
        assert "opentelemetry" not in sys.modules
        """
    )
    result = subprocess.run(
        [sys.executable, "-c", code], check=False, capture_output=True, text=True, cwd=REPO, env=env
    )
    assert result.returncode == 0, result.stdout + result.stderr
