"""The `sentry` reporter: what is in the bytes it sends, and what never is."""

import json
import os
import socket
import sys
import threading
import time
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest
import sentry_sdk
from pydantic import SecretStr
from sentry_sdk.envelope import Envelope
from sentry_sdk.transport import Transport

from bast.error_reports import ErrorEvent, ErrorException, ErrorFrame
from bast.error_reports.reporter import reporter_factory
from bast.error_reports.reporters.sentry import SentryReporter, sentry_factory
from bast.errors import ConfigurationError
from bast.settings import Settings

DSN = "https://key-3f1a@errors.example/7"
RAISED = ErrorFrame(file="shop/orders.py", function="handle", line=12, module="shop.orders", in_app=True)
CALLER = ErrorFrame(file="bast/pipeline.py", function="run_action", line=269, module="bast.pipeline", in_app=False)
EVENT = ErrorEvent(
    id="0" * 32, time=datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC), level="error", logger="bast.rest",
    message="Unhandled error in action %s", type="OrderFailed",
    exceptions=(
        ErrorException(type="OrderFailed", module="shop.errors", frames=(CALLER, RAISED)),
        ErrorException(type="KeyError", module=None, frames=(RAISED,)),
    ),
    service="shop", environment="staging", release="1.2", action="create_order", door="rest", actor_type="user",
    request_id="r1", trace_id="a" * 32, span_id="b" * 16, repeats=3, tags={"team": "orders"},
)  # fmt: skip


class Keeping(Transport):
    """Keeps each envelope as the bytes that would be sent."""

    sent: list[bytes] = []

    def capture_envelope(self, envelope: Envelope) -> None:
        self.sent.append(envelope.serialize())


@pytest.fixture(autouse=True)
def kept() -> Iterator[None]:
    Keeping.sent = []
    yield


def sent(event: ErrorEvent = EVENT) -> dict[str, Any]:
    """The event as it leaves the process, when `event` is reported."""
    SentryReporter(DSN, transport=Keeping).send(event)
    [envelope] = Keeping.sent
    _, _, body = envelope.rstrip(b"\n").split(b"\n")
    return json.loads(body)


def test_the_envelope_holds_the_event_and_nothing_else() -> None:
    body = sent()
    sdk = body.pop("sdk")
    assert (sdk["name"], sdk["version"], sdk["integrations"]) == ("sentry.python", sentry_sdk.VERSION, [])
    raised = {"filename": "shop/orders.py", "function": "handle", "lineno": 12, "module": "shop.orders", "in_app": True}
    caller = {
        "filename": "bast/pipeline.py", "function": "run_action", "lineno": 269, "module": "bast.pipeline", "in_app": False,
    }  # fmt: skip
    assert body == {
        "event_id": "0" * 32,
        "timestamp": "2026-01-02T03:04:05+00:00",
        "platform": "python",
        "level": "error",
        "logger": "bast.rest",
        "logentry": {"message": "Unhandled error in action %s"},
        "exception": {
            "values": [  # Sentry's order: the first cause first
                {"type": "KeyError", "stacktrace": {"frames": [raised]}},
                {"type": "OrderFailed", "module": "shop.errors", "stacktrace": {"frames": [caller, raised]}},
            ]
        },
        "environment": "staging",
        "release": "1.2",
        "tags": {
            "action": "create_order", "actor_type": "user", "door": "rest", "repeats": "3", "request_id": "r1",
            "service": "shop", "team": "orders",
        },
        "contexts": {"trace": {"trace_id": "a" * 32, "span_id": "b" * 16}},
    }  # fmt: skip


def test_what_the_app_asked_for_is_sent() -> None:
    frame = replace(RAISED, source="raise OrderFailed")
    error = ErrorException(type="OrderFailed", module=None, frames=(frame,), message="no stock")
    body = sent(replace(EVENT, exceptions=(error,), actor_id="7", organization_id="3", server_name="web-1"))
    [value] = body["exception"]["values"]
    assert value["value"] == "no stock" and value["stacktrace"]["frames"][0]["context_line"] == "raise OrderFailed"
    assert (body["user"], body["server_name"], body["tags"]["organization_id"]) == ({"id": "7"}, "web-1", "3")


def test_a_job_without_an_exception_is_grouped_by_its_error_and_job() -> None:
    event = replace(
        EVENT, type="AttemptsExhausted", exceptions=(), logger="bast.jobs", job="orders.sync", job_id="j1", attempt=4,
        trace_id=None, span_id=None,
    )  # fmt: skip
    body = sent(event)
    assert body["exception"] == {"values": [{"type": "AttemptsExhausted"}]}
    assert body["fingerprint"] == ["bast.jobs", "AttemptsExhausted", "orders.sync"]
    assert body["contexts"] == {"job": {"job_id": "j1"}}
    assert (body["tags"]["job"], body["tags"]["attempt"]) == ("orders.sync", "4")


def test_a_critical_error_is_fatal_at_sentry() -> None:
    assert sent(replace(EVENT, level="critical"))["level"] == "fatal"


def test_hook_tags_do_not_replace_basts() -> None:
    assert sent(replace(EVENT, tags={"action": "x", "team": "y"}))["tags"]["action"] == "create_order"


def test_the_sdk_adds_nothing_from_the_machine(monkeypatch: pytest.MonkeyPatch) -> None:
    marked = {"RELEASE": "mark-1", "ENVIRONMENT": "mark-2", "DSN": "https://mark-3@mark.example/1"}
    for name, value in {**marked, "DEBUG": "true", "SPOTLIGHT": "true", "KEEP_ALIVE": "true"}.items():
        monkeypatch.setenv(f"SENTRY_{name}", value)
    reporter = SentryReporter(DSN, transport=Keeping)
    client = reporter._client  # pyright: ignore[reportPrivateUsage]
    reporter.send(replace(EVENT, release=None))
    [envelope] = Keeping.sent
    body = json.loads(envelope.rstrip(b"\n").split(b"\n")[2])
    assert not {"release", "server_name", "user", "modules", "breadcrumbs", "request", "extra", "threads"} & set(body)
    for value in ("mark", socket.gethostname(), os.getcwd(), "key-3f1a", str(sys.argv[0])):
        assert value.encode() not in envelope
    assert client.spotlight is None and client.options["debug"] is False and client.integrations == {}


def test_the_apps_own_sentry_client_is_not_touched() -> None:
    """An app may run Sentry itself, for tracing say: Bast neither replaces its client nor takes what it set."""
    scope = sentry_sdk.get_global_scope()
    before = scope.client
    own = sentry_sdk.Client(dsn=DSN, default_integrations=False, transport=Keeping)
    scope.set_client(own)
    scope.set_tag("own", "tag")
    try:
        assert "own" not in sent()["tags"]
        assert sentry_sdk.get_client() is own
    finally:
        scope.remove_tag("own")
        scope.set_client(before)


@pytest.mark.parametrize("version", ["2.78.0", "3.0.0", "4.0.0"])
def test_another_version_is_refused(version: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sentry_sdk, "VERSION", version)
    with pytest.raises(ConfigurationError) as caught:
        SentryReporter(DSN, transport=Keeping)
    assert str(caught.value) == (
        f"The sentry error reporter needs sentry-sdk 3.1 or a later 3 release, not {version}: pip install 'Bast[sentry]'"
    )


@pytest.mark.parametrize("version", ["3.1.0", "3.10.2", "3.2.0a1"])
def test_later_releases_of_the_series_are_taken(version: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sentry_sdk, "VERSION", version)
    SentryReporter(DSN, transport=Keeping)


def test_a_dsn_without_the_package_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "sentry_sdk", None)
    with pytest.raises(ConfigurationError) as caught:
        reporter_factory("sentry")(Settings(sentry_dsn=SecretStr(DSN)))
    assert str(caught.value) == "SENTRY_DSN is set, but sentry-sdk is not installed: pip install 'Bast[sentry]'"


@pytest.mark.parametrize("dsn", ["key-3f1a", "https://errors.example/key-3f1a", "ftp://key-3f1a@errors.example/7"])
def test_a_bad_dsn_is_refused_without_its_value(dsn: str) -> None:
    with pytest.raises(ConfigurationError) as caught:
        sentry_factory(Settings(sentry_dsn=SecretStr(dsn)))
    error = caught.value
    assert str(error) == "SENTRY_DSN is not a valid DSN: copy it from the project's settings (Client Keys)"
    assert error.__cause__ is None and error.__context__ is None


def test_a_blank_dsn_is_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SENTRY_DSN", "")
    assert reporter_factory("sentry")(Settings()) is None


def test_a_dsn_builds_the_reporter(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SENTRY_DSN", DSN)
    reporter = reporter_factory("sentry")(Settings())
    assert isinstance(reporter, SentryReporter)
    reporter.close(0.1)


def test_close_stops_waiting_after_its_timeout() -> None:
    """A tracker that accepts the connection and never answers must not hold up the shutdown."""
    with socket.create_server(("127.0.0.1", 0)) as server:
        port = server.getsockname()[1]
        accepted: list[socket.socket] = []
        threading.Thread(target=lambda: accepted.append(server.accept()[0]), daemon=True).start()
        reporter = SentryReporter(f"http://key@127.0.0.1:{port}/7")
        reporter.send(EVENT)
        started = time.monotonic()
        reporter.close(0.3)
        assert time.monotonic() - started < 2
        for each in accepted:
            each.close()
