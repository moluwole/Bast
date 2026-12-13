"""Schedule entries (`config/schedule.py`): checked when the app is built, never at the first tick."""

import re
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest

from bast import Action, Context, Job
from bast.config import load_schedule
from bast.errors import ConfigurationError
from bast.jobs import daily, every_minutes
from bast.jobs.runtime import runtime
from bast.jobs.schedule import Schedule, check_schedule
from tests.jobs.conftest import APP_MODULE, Build, shop

JOBS_ON = frozenset({"jobs"})
ORGS_ON = frozenset({"jobs", "organizations"})


@pytest.fixture
def declared(fresh_process: None) -> SimpleNamespace:
    """Two jobs and a plain action, registered for this test only."""

    class SendReport(Job):
        """Send a report."""

        policy = "authenticated"

        async def handle(self, ctx: Context, region: str) -> None:
            return None

    class Sweep(Job):
        """Sweep up."""

        policy = "authenticated"

        async def handle(self, ctx: Context) -> None:
            return None

    class Greet(Action):
        """Not a job."""

        policy = "authenticated"

        async def handle(self, ctx: Context) -> str:
            return "hi"

    return SimpleNamespace(SendReport=SendReport, Sweep=Sweep, Greet=Greet)


def check(entries: list[Schedule], features: frozenset[str] = JOBS_ON) -> tuple[Schedule, ...]:
    return check_schedule(entries, features)


def test_valid_entries_pass(declared: SimpleNamespace) -> None:
    entries = [
        Schedule(
            "weekly-sales", declared.SendReport, daily("06:00"), inputs={"region": "eu"}, timezone="Europe/London"
        ),
        Schedule("sweep", declared.Sweep, "*/10 * * * *"),
    ]
    assert check(entries) == tuple(entries)


def test_entry_properties(declared: SimpleNamespace) -> None:
    entry = Schedule("sweep", declared.Sweep, every_minutes(5))
    assert entry.inputs == {} and entry.timezone == "UTC" and entry.organization is None
    assert entry.parsed.expression == "*/5 * * * *"
    assert str(entry.zone) == "UTC"
    assert entry.actor_name == "schedule:sweep"
    assert Schedule("other", declared.Sweep, "* * * * *").inputs is not entry.inputs


def test_duplicate_names_rejected(declared: SimpleNamespace) -> None:
    entries = [Schedule("sweep", declared.Sweep, "0 * * * *"), Schedule("sweep", declared.Sweep, "30 * * * *")]
    with pytest.raises(ConfigurationError, match=r"config/schedule\.py.*'sweep'.*more than once"):
        check(entries)


@pytest.mark.parametrize(
    ("name", "cron", "zone", "needle"),
    [
        ("Weekly Sales", "0 6 * * 1", "UTC", "name"),
        ("", "0 6 * * 1", "UTC", "name"),
        ("x" * 65, "0 6 * * 1", "UTC", "name"),
        ("sales", "61 * * * *", "UTC", "minute"),
        ("sales", "0 6 * *", "UTC", "cron"),
        ("sales", "0 6 * * 1", "Mars/Olympus", "time zone"),
    ],
)
def test_bad_name_cron_or_timezone_rejected(
    declared: SimpleNamespace, name: str, cron: str, zone: str, needle: str
) -> None:
    with pytest.raises(ConfigurationError, match=rf"config/schedule\.py.*{re.escape(repr(name))}.*{needle}"):
        check([Schedule(name, declared.Sweep, cron, timezone=zone)])


def test_a_cron_that_can_never_fire_rejected(declared: SimpleNamespace) -> None:
    """Accepted, it would never queue anything, and nothing would say so."""
    with pytest.raises(ConfigurationError, match=r"config/schedule\.py.*'sweep'.*'0 0 30 2 \*' can never fire"):
        check([Schedule("sweep", declared.Sweep, "0 0 30 2 *")])


def test_a_leap_day_cron_accepted(declared: SimpleNamespace) -> None:
    entry = Schedule("sweep", declared.Sweep, "0 0 29 2 *")
    assert check([entry]) == (entry,)


@pytest.mark.parametrize(
    ("field", "value", "needle"),
    [
        ("cron", daily, r"cron must be a string"),
        ("cron", None, r"cron must be a string"),
        ("timezone", None, r"timezone must be a string"),
        ("inputs", "x", r"inputs must be a mapping"),
        ("inputs", None, r"inputs must be a mapping"),
        ("organization", "acme", r"organization must be a positive organization id"),
        ("organization", True, r"organization must be a positive organization id"),
        ("organization", 0, r"organization must be a positive organization id"),
        ("organization", -5, r"organization must be a positive organization id"),
        ("per_organization", "no", r"per_organization must be True or False"),
    ],
)
def test_mistyped_fields_rejected_naming_the_entry(
    declared: SimpleNamespace, field: str, value: object, needle: str
) -> None:
    given: dict[str, object] = {"cron": "0 * * * *", field: value}
    entry = Schedule("sweep", declared.Sweep, **given)  # pyright: ignore[reportArgumentType]
    with pytest.raises(ConfigurationError, match=rf"config/schedule\.py: schedule entry 'sweep': {needle}"):
        check([entry], ORGS_ON)


def test_inputs_validated_against_job(declared: SimpleNamespace) -> None:
    with pytest.raises(ConfigurationError, match=r"'weekly-sales'.*region"):
        check([Schedule("weekly-sales", declared.SendReport, "0 6 * * 1")])
    with pytest.raises(ConfigurationError, match=r"'weekly-sales'.*region"):
        check([Schedule("weekly-sales", declared.SendReport, "0 6 * * 1", inputs={"region": 3, "extra": 1})])


def test_not_a_job_rejected(declared: SimpleNamespace) -> None:
    with pytest.raises(ConfigurationError, match=r"'greet'.*not a Job"):
        check([Schedule("greet", declared.Greet, "0 6 * * 1")])  # pyright: ignore[reportArgumentType]


def test_organization_needs_feature(declared: SimpleNamespace) -> None:
    with pytest.raises(ConfigurationError, match=r"'sweep'.*organization.*'organizations' feature"):
        check([Schedule("sweep", declared.Sweep, "0 * * * *", organization=1)])
    with pytest.raises(ConfigurationError, match=r"'sweep'.*per_organization.*'organizations' feature"):
        check([Schedule("sweep", declared.Sweep, "0 * * * *", per_organization=True)])
    entries = [
        Schedule("one", declared.Sweep, "0 * * * *", organization=1),
        Schedule("each", declared.Sweep, "5 * * * *", per_organization=True),
    ]
    assert check(entries, ORGS_ON) == tuple(entries)


def test_organization_and_per_organization_exclusive(declared: SimpleNamespace) -> None:
    with pytest.raises(ConfigurationError, match=r"'sweep'.*organization.*per_organization.*not both"):
        check([Schedule("sweep", declared.Sweep, "0 * * * *", organization=1, per_organization=True)], ORGS_ON)


def test_job_not_available_with_these_features(declared: SimpleNamespace) -> None:
    class Gated(Job):
        """Needs mail."""

        policy = "authenticated"
        requires = ("mail",)

        async def handle(self, ctx: Context) -> None:
            return None

    with pytest.raises(ConfigurationError, match=r"'gated'.*not available"):
        check([Schedule("gated", Gated, "0 * * * *")])


# --- config/schedule.py -----------------------------------------------------------------------------


@pytest.fixture
def schedule_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[str], None]]:
    """Write `config/schedule.py` in a temporary working directory; `config` modules imported from
    it never outlive the test."""
    saved = {name: m for name, m in sys.modules.items() if name == "config" or name.startswith("config.")}
    for name in saved:
        del sys.modules[name]

    def write(source: str) -> None:
        (tmp_path / "config").mkdir(exist_ok=True)
        (tmp_path / "config" / "__init__.py").write_text("")
        (tmp_path / "config" / "schedule.py").write_text(source)

    monkeypatch.chdir(tmp_path)
    try:
        yield write
    finally:
        for name in [n for n in sys.modules if n == "config" or n.startswith("config.")]:
            del sys.modules[name]
        sys.modules.update(saved)


def test_load_schedule_absent_is_empty(schedule_config: Callable[[str], None]) -> None:
    assert load_schedule() == ()  # no config package at all
    schedule_config("")  # a config package without schedule.py content
    (Path.cwd() / "config" / "schedule.py").unlink()
    assert load_schedule() == ()


def test_load_schedule_reads_the_list(schedule_config: Callable[[str], None], declared: SimpleNamespace) -> None:
    sys.modules["declared_jobs"] = SimpleNamespace(Sweep=declared.Sweep)  # pyright: ignore[reportArgumentType]
    try:
        schedule_config(
            "from bast.jobs import Schedule\nfrom declared_jobs import Sweep\n"
            "schedule = [Schedule('sweep', Sweep, '0 * * * *')]\n"
        )
        (entry,) = load_schedule()
    finally:
        del sys.modules["declared_jobs"]
    assert entry.name == "sweep" and entry.job is declared.Sweep


@pytest.mark.parametrize("source", ["schedule = 'daily'\n", "schedule = [1, 2]\n", "schedule = None\n", "x = 1\n"])
def test_load_schedule_must_be_a_list_of_entries(schedule_config: Callable[[str], None], source: str) -> None:
    schedule_config(source)
    with pytest.raises(ConfigurationError, match=r"config/schedule\.py: schedule must be a list of Schedule entries"):
        load_schedule()


# --- the app ------------------------------------------------------------------------------------------


def _app_schedule(source: str) -> str:
    return f"from bast.jobs import Schedule, daily\nfrom {APP_MODULE} import RecordRun, SlowOk\n{source}"


async def test_app_refuses_to_start_on_bad_schedule(
    schedule_config: Callable[[str], None], build: Build
) -> None:
    schedule_config(
        _app_schedule("schedule = [Schedule('weekly-sales', RecordRun, '61 * * * *', inputs={'label': 'x'})]\n")
    )
    with pytest.raises(ConfigurationError, match=r"'weekly-sales'.*minute"):
        await build(config_package="config")


async def test_app_exposes_checked_schedule(schedule_config: Callable[[str], None], build: Build) -> None:
    schedule_config(
        _app_schedule(
            "schedule = [Schedule('weekly-sales', RecordRun, daily('06:00'), inputs={'label': 'x'}),"
            " Schedule('slow', SlowOk, '*/5 * * * *')]\n"
        )
    )
    await build(config_package="config")
    module = shop()
    assert runtime().schedule == (
        Schedule("weekly-sales", module.RecordRun, daily("06:00"), inputs={"label": "x"}),
        Schedule("slow", module.SlowOk, "*/5 * * * *"),
    )


async def test_app_without_schedule_file_has_none(
    schedule_config: Callable[[str], None], build: Build
) -> None:
    await build(config_package="config")
    assert runtime().schedule == ()


async def test_features_given_in_code_never_import_a_working_directory_schedule(
    schedule_config: Callable[[str], None], build: Build
) -> None:
    schedule_config("raise RuntimeError('config/schedule.py was imported')\n")
    await build()  # features in code, no config_package
    assert runtime().schedule == ()
    assert "config.schedule" not in sys.modules


async def test_features_and_schedule_come_from_the_config_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, build: Build
) -> None:
    package = tmp_path / "acme_project" / "config"
    package.mkdir(parents=True)
    (tmp_path / "acme_project" / "__init__.py").write_text("")
    (package / "__init__.py").write_text("")
    (package / "app.py").write_text('features = ["database", "auth", "audit", "jobs"]\n')
    (package / "schedule.py").write_text(
        _app_schedule("schedule = [Schedule('sweep', SlowOk, '*/5 * * * *')]\n")
    )
    (tmp_path / "elsewhere").mkdir()
    monkeypatch.chdir(tmp_path / "elsewhere")  # the working directory has no config package
    monkeypatch.syspath_prepend(str(tmp_path))
    try:
        app = await build(None, config_package="acme_project.config")
        assert app.features == frozenset({"database", "auth", "audit", "jobs"})
        assert runtime().schedule == (Schedule("sweep", shop().SlowOk, "*/5 * * * *"),)
    finally:
        for name in [n for n in sys.modules if n == "acme_project" or n.startswith("acme_project.")]:
            del sys.modules[name]


ONE_ENTRY = "schedule = [Schedule('weekly-sales', RecordRun, daily('06:00'), inputs={'label': 'x'})]\n"


async def test_a_status_retention_shorter_than_the_catch_up_hour_is_refused_with_a_schedule(
    schedule_config: Callable[[str], None], build: Build, monkeypatch: pytest.MonkeyPatch
) -> None:
    schedule_config(_app_schedule(ONE_ENTRY))
    monkeypatch.setenv("JOB_STATUS_RETENTION", "300")
    with pytest.raises(ConfigurationError) as raised:
        await build(config_package="config")
    message = str(raised.value)
    assert "JOB_STATUS_RETENTION" in message and "3600" in message


async def test_a_status_retention_of_an_hour_is_accepted_with_a_schedule(
    schedule_config: Callable[[str], None], build: Build, monkeypatch: pytest.MonkeyPatch
) -> None:
    schedule_config(_app_schedule(ONE_ENTRY))
    monkeypatch.setenv("JOB_STATUS_RETENTION", "3600")
    await build(config_package="config")
    assert len(runtime().schedule) == 1


async def test_a_short_status_retention_is_fine_without_a_schedule(
    schedule_config: Callable[[str], None], build: Build, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JOB_STATUS_RETENTION", "300")
    await build(config_package="config")
    assert runtime().schedule == ()
