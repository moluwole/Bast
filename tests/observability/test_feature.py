"""The `observability` feature: a known feature that names its extra, imports nothing when off, and no-ops
without an SDK."""

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
from pydantic import ValidationError

from bast import Bast
from bast.errors import ConfigurationError
from bast.modules import FEATURES
from bast.settings import Settings
from tests.observability.conftest import Telemetry

REPO = Path(__file__).resolve().parent.parent.parent


def _run(code: str) -> subprocess.CompletedProcess[str]:
    env = {key: value for key, value in os.environ.items() if not key.startswith("PYTEST_")}
    return subprocess.run(
        [sys.executable, "-c", textwrap.dedent(code)],
        check=False,  # the assertions show the output
        capture_output=True,
        text=True,
        cwd=REPO,
        env=env,
    )


def test_feature_is_known() -> None:
    assert FEATURES[0] == "observability"


def test_missing_otel_names_the_extra(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    monkeypatch.setitem(sys.modules, "opentelemetry", None)
    with pytest.raises(ConfigurationError, match=r"Bast\[otel\]"):
        Bast(features=["observability"], settings=settings)


def test_feature_off_imports_no_opentelemetry() -> None:
    result = _run(
        """
        import sys
        from bast import Bast
        from bast.settings import Settings

        Bast(features=[], settings=Settings())
        loaded = [m for m in sys.modules if m == "opentelemetry" or m.startswith(("opentelemetry.", "bast.observability"))]
        assert not loaded, loaded
        """
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_feature_off_imports_no_opentelemetry_with_other_features_on() -> None:
    """The anti-goal for a real app: `database`, `auth` and `jobs` on (and the logging classes used) pull in
    neither OpenTelemetry nor anything of `bast.observability`."""
    result = _run(
        """
        import logging, sys
        from bast import Bast
        from bast.logging import ContextFilter, JsonFormatter
        from bast.settings import Settings

        settings = Settings(
            database_url="sqlite+aiosqlite:///:memory:", app_key="k" * 48, queue_driver="memory"
        )
        Bast(features=["database", "auth", "jobs"], settings=settings)
        record = logging.LogRecord("x", logging.INFO, "x.py", 1, "m", None, None)
        assert ContextFilter().filter(record) is True
        assert JsonFormatter().format(record)
        loaded = [m for m in sys.modules if m == "opentelemetry" or m.startswith(("opentelemetry.", "bast.observability"))]
        assert not loaded, loaded
        """
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_ready_timeout_setting() -> None:
    assert Settings().ready_timeout == 2
    assert Settings(ready_timeout=0.5).ready_timeout == 0.5
    for bad in (0, -1, float("inf"), float("nan")):
        with pytest.raises(ValidationError):
            Settings(ready_timeout=bad)


def test_no_sdk_is_a_noop() -> None:
    result = _run(
        """
        from bast.observability.telemetry import meter, tracer

        with tracer().start_as_current_span("x"):
            pass
        meter().create_counter("c").add(1)
        """
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_tracer_and_meter_come_from_the_current_global_providers(otel: Telemetry) -> None:
    from bast import __version__
    from bast.observability.telemetry import meter, tracer

    with tracer().start_as_current_span("x"):
        pass
    meter().create_counter("bast.test.c").add(1)
    spans = otel.spans()
    assert [s.name for s in spans] == ["x"]
    assert spans[0].instrumentation_scope is not None
    assert spans[0].instrumentation_scope.name == "bast"
    assert spans[0].instrumentation_scope.version == __version__
    assert "bast.test.c" in otel.metrics()
