"""Turning error reporting on: the settings, the hook, and the app's start and stop."""

import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from bast import Bast
from bast import hooks as bast_hooks
from bast.error_reports import ErrorEvent, register_error_reporter
from bast.error_reports.handler import build_error_reports
from bast.errors import ConfigurationError
from bast.settings import Settings
from tests.support.error_reports import Events, reported, reporting_app, reporting_settings

pytestmark = pytest.mark.usefixtures("fresh_process")  # only Bast's own models, as in an app of its own


@pytest.fixture
def events() -> Iterator[Events]:
    with reported() as found:
        yield found


def _serving(app: Bast) -> Any:
    return app._starlette.router.lifespan_context(app._starlette)  # pyright: ignore[reportPrivateUsage]


def test_reporting_is_off_without_a_dsn() -> None:
    Bast(features=[])
    assert bast_hooks.get_hooks().error_reports is None


def test_reporting_can_be_turned_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ERROR_REPORTERS", "[]")
    assert Settings().error_reporters == []


def test_the_defaults() -> None:
    settings = Settings()
    assert (settings.error_reporters, settings.sentry_dsn, settings.sentry_environment, settings.sentry_release) == (
        ["sentry"], None, None, None,
    )  # fmt: skip
    assert (settings.error_reports_include, settings.error_reports_window, settings.error_reports_loggers) == ([], 60, [])


def test_import_bast_loads_no_reporting_code() -> None:
    code = "import bast, sys; print([m for m in sys.modules if 'error_reports' in m or 'sentry' in m])"
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert done.stdout.strip() == "[]", done.stderr


@pytest.mark.parametrize(
    "variable,value,rule",
    [
        ("ERROR_REPORTS_INCLUDE", "actor_ids,l0cals",
         "names something that cannot be added; the names are exception_messages, log_arguments, source_lines, "
         "actor_ids, server_name"),
        ("ERROR_REPORTS_WINDOW", "-17", "greater than or equal to 0"),
        ("ERROR_REPORTS_WINDOW", "inf", "finite"),
    ],
)  # fmt: skip
def test_a_bad_setting_is_refused_without_its_value(
    monkeypatch: pytest.MonkeyPatch, variable: str, value: str, rule: str
) -> None:
    monkeypatch.setenv(variable, value)
    with pytest.raises(ConfigurationError) as caught:
        Settings()
    assert variable in str(caught.value) and rule in str(caught.value) and value not in str(caught.value)


def test_the_settings_reach_the_event(events: Events) -> None:
    import logging

    reporting_app(
        settings=reporting_settings(
            app_name="shop", app_env="staging", sentry_release="1.2", error_reports_include=["log_arguments"],
            error_reports_loggers=["shop"],
        )
    )  # fmt: skip
    logging.getLogger("shop.orders").error("order %d", 7)
    [event] = events.sent()
    assert (event.service, event.environment, event.release, event.message) == ("shop", "staging", "1.2", "order 7")


def test_sentry_environment_wins_over_app_env(events: Events) -> None:
    import logging

    reporting_app(settings=reporting_settings(app_env="staging", sentry_environment="eu-staging"))
    logging.getLogger("shop").error("x")
    assert events.sent()[0].environment == "eu-staging"


def test_an_unknown_reporter_stops_the_app() -> None:
    with pytest.raises(ConfigurationError, match="Unknown error reporter 'sentri'"):
        reporting_app(settings=reporting_settings(error_reporters=["sentri"]))


def drop(event: ErrorEvent, error: BaseException | None) -> ErrorEvent | None:
    return None


def test_the_hook_is_an_argument_of_the_app(events: Events) -> None:
    import logging

    reporting_app(error_report_hook=drop)
    logging.getLogger("shop").error("x")
    assert events.sent() == []


def test_the_hook_can_be_in_config_app(events: Events, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import logging

    package = tmp_path / "hookconfig"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "app.py").write_text("def error_report_hook(event, error):\n    return None\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    reporting_app(config_package="hookconfig")
    logging.getLogger("shop").error("x")
    assert events.sent() == []


async def _async_hook(event: ErrorEvent, error: BaseException | None) -> ErrorEvent | None:
    return event


class _AsyncHook:
    async def __call__(self, event: ErrorEvent, error: BaseException | None) -> ErrorEvent | None:
        return event


class _AsyncReporter:
    async def send(self, event: ErrorEvent) -> None: ...

    def close(self, timeout: float) -> None: ...


@pytest.mark.parametrize("reporter", [_AsyncReporter(), object(), "reporter"])
def test_a_reporter_that_cannot_be_called_is_refused(reporter: Any) -> None:
    with reported():
        register_error_reporter("memory", lambda settings: reporter)
        with pytest.raises(ConfigurationError) as caught:
            reporting_app()
    assert str(caught.value) == (
        "The error reporter 'memory' must have the methods send(event) and close(timeout), neither of them async: "
        "Bast calls them on a thread of its own"
    )


@pytest.mark.parametrize("hook", [_async_hook, _AsyncHook(), "drop", ErrorEvent])
def test_a_hook_that_cannot_be_called_is_refused(hook: Any) -> None:
    with pytest.raises(ConfigurationError) as caught:
        Bast(features=[], error_report_hook=hook)  # with no reporter on, too: the mistake shows before production
    assert str(caught.value) == (
        "error_report_hook must be a function, not async: def hook(event, error) -> event, or None to drop it"
    )


async def test_an_error_while_shutting_down_is_reported(events: Events) -> None:
    async def failing() -> None:
        raise RuntimeError

    app = reporting_app()
    hooks = bast_hooks.get_hooks()
    hooks.shutdown = (*hooks.shutdown, failing)
    async with _serving(app):
        pass
    assert [e.type for e in events.reporter.events] == ["RuntimeError"]


async def test_an_app_served_twice_reports_both_times(events: Events) -> None:
    import logging

    app = reporting_app()
    for _ in range(2):
        async with _serving(app):
            logging.getLogger("shop").error("x")
    assert len(events.reporter.events) == 2


async def test_a_command_hears_a_logger_set_up_after_the_app_and_sends_before_it_ends(events: Events) -> None:
    import logging

    from bast.cli import _closing  # pyright: ignore[reportPrivateUsage]

    app = reporting_app()
    logger = logging.getLogger("late")
    logger.propagate = False

    async def work() -> None:
        logger.error("x")

    try:
        await _closing(app, work())
    finally:
        logger.propagate = True
        logger.handlers.clear()
    assert [e.logger for e in events.reporter.events] == ["late"]


def test_an_empty_list_turns_reporting_off_and_a_blank_value_does_not(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SENTRY_DSN", "https://key@errors.example/7")
    monkeypatch.setenv("ERROR_REPORTERS", "[]")
    assert build_error_reports(Settings(), None) is None
    monkeypatch.setenv("ERROR_REPORTERS", "")
    assert Settings().error_reporters == ["sentry"]
