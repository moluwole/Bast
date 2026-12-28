"""What the `otel` reporter needs of the app's OpenTelemetry, checked when the app starts to serve."""

import asyncio
import logging
from collections.abc import Iterator
from importlib import import_module
from types import SimpleNamespace
from typing import Any

import click
import pytest
from click.testing import CliRunner

from bast import Bast, cli, report_error
from bast.cli import _closing  # pyright: ignore[reportPrivateUsage]
from bast.error_reports import register_error_reporter
from bast.error_reports.reporters.otel import OtelReporter
from bast.errors import ConfigurationError
from tests.error_reports.test_otel import Sdk
from tests.support.error_reports import reported, reporting_app, reporting_settings

pytestmark = pytest.mark.usefixtures("fresh_process")

NO_SDK = (
    "The otel error reporter has nowhere to send errors: no OpenTelemetry SDK with a log exporter is set up. "
    "Set a LoggerProvider with one before the app starts, or take otel out of ERROR_REPORTERS"
)
TWICE = (
    "OpenTelemetry's own logging handler sends this app's errors too, so each arrives twice, and that copy holds the "
    "exception's message. Keep errors off it, handler.addFilter(lambda record: record.levelno < logging.ERROR), or take "
    "otel out of ERROR_REPORTERS"
)


class LoggingHandler(logging.Handler):
    """Stands in for the one of opentelemetry-instrumentation-logging, which Bast does not depend on."""

    __module__ = "opentelemetry.instrumentation.logging.handler"

    def emit(self, record: logging.LogRecord) -> None: ...


@pytest.fixture
def otel_app() -> Iterator[Any]:
    """Builds an app on the `otel` reporter, with an SDK or without."""
    with reported():

        def build(sdk: Sdk | None = None) -> Bast:
            provider = None if sdk is None else sdk.provider
            register_error_reporter("otel", lambda settings: OtelReporter(provider=provider))
            return reporting_app(settings=reporting_settings(error_reporters=["otel"]))

        yield build


@pytest.fixture
def handler() -> Iterator[LoggingHandler]:
    found = LoggingHandler()
    logging.getLogger().addHandler(found)
    yield found
    logging.getLogger().removeHandler(found)


async def serve(app: Bast, times: int = 1) -> None:
    for _ in range(times):
        async with app._starlette.router.lifespan_context(app._starlette):  # pyright: ignore[reportPrivateUsage]
            pass


async def nothing() -> str:
    return "done"


def warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == "bast.error_reports"]


async def test_a_server_without_an_sdk_does_not_start(otel_app: Any) -> None:
    app = otel_app()
    with pytest.raises(ConfigurationError) as caught:
        await serve(app)
    assert str(caught.value) == NO_SDK


async def test_a_long_running_command_without_an_sdk_does_not_start(otel_app: Any) -> None:
    with pytest.raises(click.ClickException) as caught:
        await _closing(otel_app(), nothing(), lasting=True)
    assert caught.value.message == NO_SDK


async def test_a_short_command_without_an_sdk_warns_and_runs(otel_app: Any, caplog: pytest.LogCaptureFixture) -> None:
    assert await _closing(otel_app(), nothing()) == "done"
    assert warnings(caplog) == [NO_SDK]


@pytest.mark.parametrize(
    "arguments,lasting",
    [(["worker"], True), (["scheduler"], True), (["jobs:failed"], False)],
)
def test_the_worker_and_the_scheduler_are_the_long_running_commands(
    arguments: list[str], lasting: bool, monkeypatch: pytest.MonkeyPatch
) -> None:

    asked: list[bool] = []

    async def closing(app: Any, work: Any, *, lasting: bool = False) -> Any:
        work.close()
        asked.append(lasting)
        return []

    app = SimpleNamespace(config_package=None)

    def queue_app(ctx: Any, what: str) -> tuple[str, Any]:
        return "shop:app", app

    monkeypatch.setattr(cli, "_queue_app", queue_app)
    monkeypatch.setattr(cli, "_closing", closing)
    monkeypatch.setattr(import_module("bast.jobs.runtime"), "runtime", lambda: SimpleNamespace(schedule=["entry"]))
    result = CliRunner().invoke(cli.main, arguments)
    assert (asked, result.exception) == ([lasting], None), result.output


@pytest.mark.parametrize("value", ["true", " TRUE "])
async def test_an_sdk_turned_off_on_purpose_is_no_problem(
    value: str, otel_app: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("OTEL_SDK_DISABLED", value)
    await serve(otel_app())
    assert warnings(caplog) == []


async def test_an_sdk_is_all_it_needs(otel_app: Any, caplog: pytest.LogCaptureFixture) -> None:
    await serve(otel_app(Sdk()))
    assert warnings(caplog) == []


async def test_an_app_that_is_mounted_warns_once_and_answers(otel_app: Any, caplog: pytest.LogCaptureFixture) -> None:
    import httpx

    app = otel_app()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://shop") as client:
        for _ in range(2):
            assert (await client.get("/health")).status_code == 200
    assert warnings(caplog) == [NO_SDK]


def test_report_error_warns_once_and_never_raises(otel_app: Any, caplog: pytest.LogCaptureFixture) -> None:
    otel_app()
    for _ in range(3):
        report_error(LookupError())
    assert warnings(caplog) == [NO_SDK]


async def test_opentelemetrys_own_handler_is_warned_about_once(
    otel_app: Any, handler: LoggingHandler, caplog: pytest.LogCaptureFixture
) -> None:
    await serve(otel_app(Sdk()))
    report_error(LookupError())
    assert warnings(caplog) == [TWICE]


@pytest.mark.parametrize("name", ["filter", "level"])
async def test_a_handler_that_takes_no_errors_is_fine(
    name: str, otel_app: Any, handler: LoggingHandler, caplog: pytest.LogCaptureFixture
) -> None:
    if name == "filter":
        handler.addFilter(lambda record: record.levelno < logging.ERROR)
    else:
        handler.setLevel(logging.CRITICAL + 1)
    await serve(otel_app(Sdk()))
    assert warnings(caplog) == []


async def test_a_filter_that_fails_on_the_check_does_not_stop_the_app(
    otel_app: Any, handler: LoggingHandler, caplog: pytest.LogCaptureFixture
) -> None:
    def broken(record: logging.LogRecord) -> bool:
        return record.levelno < logging.ERROR or record.__dict__["tenant"] == "x"

    handler.addFilter(broken)
    await serve(otel_app(Sdk()))
    assert warnings(caplog) == [TWICE]


async def test_a_handler_on_a_logger_of_its_own_is_found(
    otel_app: Any, caplog: pytest.LogCaptureFixture
) -> None:
    logger = logging.getLogger("bast.rest")
    found = LoggingHandler()
    logger.addHandler(found)
    try:
        await serve(otel_app(Sdk()))
    finally:
        logger.removeHandler(found)
    assert warnings(caplog) == [TWICE]


async def test_the_handler_is_the_apps_business_when_otel_is_off(
    handler: LoggingHandler, caplog: pytest.LogCaptureFixture
) -> None:
    with reported():
        await serve(reporting_app())
    assert warnings(caplog) == []


def test_a_reporter_of_the_apps_own_may_take_the_name(caplog: pytest.LogCaptureFixture) -> None:
    from bast.error_reports import MemoryReporter

    with reported():
        register_error_reporter("otel", lambda settings: MemoryReporter())
        asyncio.run(serve(reporting_app(settings=reporting_settings(error_reporters=["otel"]))))
    assert warnings(caplog) == []
