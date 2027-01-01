"""Finding a reporter by its name (`ERROR_REPORTERS`)."""

from collections.abc import Iterator
from importlib.metadata import EntryPoint
from typing import Any

import pytest

from bast.error_reports import ErrorEvent, register_error_reporter
from bast.error_reports import reporter as reporter_module
from bast.error_reports.reporter import reporter_factory
from bast.error_reports.reporters.memory import MemoryReporter
from bast.errors import ConfigurationError
from bast.settings import Settings


class Own:
    def send(self, event: ErrorEvent) -> None: ...

    def close(self, timeout: float) -> None: ...


def own(settings: Settings) -> Own:
    return Own()


@pytest.fixture(autouse=True)
def registered(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(reporter_module, "_registered", {})
    yield


def _entry_points(monkeypatch: pytest.MonkeyPatch, *names: str) -> None:
    points = [EntryPoint(name, f"{__name__}:own", "bast.error_reporters") for name in names]

    def entry_points(*, group: str) -> list[Any]:
        return points if group == "bast.error_reporters" else []

    monkeypatch.setattr("importlib.metadata.entry_points", entry_points)


def test_memory_is_built_in() -> None:
    assert isinstance(reporter_factory("memory")(Settings()), MemoryReporter)


def test_sentry_without_a_dsn_is_off() -> None:
    assert reporter_factory("sentry")(Settings()) is None


def test_an_unknown_reporter_is_refused_by_name() -> None:
    with pytest.raises(ConfigurationError) as caught:
        reporter_factory("sentri")
    assert str(caught.value) == "Unknown error reporter 'sentri' in ERROR_REPORTERS (available: memory, otel, sentry)"


def test_a_registered_name_wins_over_a_built_in() -> None:
    register_error_reporter("memory", own)
    assert isinstance(reporter_factory("memory")(Settings()), Own)


def test_an_installed_package_adds_a_reporter(monkeypatch: pytest.MonkeyPatch) -> None:
    _entry_points(monkeypatch, "tracker")
    assert isinstance(reporter_factory("tracker")(Settings()), Own)


def test_an_installed_package_never_takes_a_built_in_name(monkeypatch: pytest.MonkeyPatch) -> None:
    _entry_points(monkeypatch, "memory")
    assert isinstance(reporter_factory("memory")(Settings()), MemoryReporter)
