"""`panther worker`, `jobs:failed` and `jobs:retry`. The worker and the commands that need Redis run as
subprocesses (`python -m bast.cli`) against a real Redis (`TEST_REDIS_URL`, skipped without it), the
way an operator runs them; the job shop (tests/apps/jobshop.py) is the app, and the test process
queues and inspects the jobs through the same Redis keys."""

import asyncio
import os
import re
import signal
import sys
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path

import click
import pytest
from click.testing import CliRunner
from pydantic import SecretStr

from bast import cli
from bast._context import context
from bast.jobs import run_pending
from bast.jobs.envelope import signed_with_current, verify
from bast.jobs.runtime import runtime
from bast.jobs.schedule import Schedule
from bast.settings import configure_settings, get_settings
from tests.conftest import REDIS_PREFIX
from tests.jobs.conftest import (  # noqa: F401  (fixtures)
    SECRET, SYSTEM, Build, Clock, build, clock, queued, queue_driver, shop, tamper,
)  # fmt: skip

REPO = Path(__file__).resolve().parents[1]
PASSWORD = "hunter2-redis-password"

APP_SOURCE = """
import os

from bast import Bast, Settings

app = Bast(
    modules=["tests.apps.jobshop"],
    features=("database", "auth", "audit", "jobs"),
    settings=Settings(),
    config_package="config",  # the schedule, when a test writes one
)
if os.environ.get("QUEUE_DRIVER") == "redis" and os.environ.get("TEST_QUEUE_PREFIX"):
    from bast.jobs.drivers.redis import RedisDriver
    from bast.jobs.runtime import runtime

    jobs = runtime()
    jobs.driver = RedisDriver(
        os.environ["REDIS_URL"],
        prefix=os.environ["TEST_QUEUE_PREFIX"],
        status_retention=app.settings.job_status_retention,
        visibility_margin=app.settings.job_visibility_margin,
    )
"""

redis_only = pytest.mark.parametrize("queue_driver", ["redis"], indirect=True)


def env_for(tmp_path: Path, database_url: str, *, redis_url: str | None, driver: str = "redis") -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key not in ("APP_MODULE", "REDIS_URL")}
    env.update(
        PYTHONPATH=str(REPO),
        DATABASE_URL=database_url,
        APP_KEY=SECRET.get_secret_value(),
        QUEUE_DRIVER=driver,
        TEST_QUEUE_PREFIX=REDIS_PREFIX,
    )
    if redis_url is not None:
        env["REDIS_URL"] = redis_url
    return env


@pytest.fixture
def project(tmp_path: Path) -> Path:
    (tmp_path / "jobapp.py").write_text(APP_SOURCE)
    return tmp_path


async def spawn(project: Path, env: dict[str, str], *args: str) -> asyncio.subprocess.Process:
    return await asyncio.create_subprocess_exec(
        sys.executable, "-m", "bast.cli", "--app", "jobapp:app", *args,
        cwd=project, env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    )  # fmt: skip


async def cli_run(project: Path, env: dict[str, str], *args: str) -> tuple[int, str]:
    process = await spawn(project, env, *args)
    out, _ = await asyncio.wait_for(process.communicate(), timeout=60)
    return process.returncode or 0, out.decode()


class Worker:
    """A running `panther worker` and what it has printed so far."""

    def __init__(self, process: asyncio.subprocess.Process) -> None:
        self.process = process
        self.lines: list[str] = []

    async def wait_for(self, pattern: str, timeout: float = 30) -> str:
        """The first output line (from now on or already read) matching `pattern`."""
        found = re.compile(pattern)
        deadline = time.monotonic() + timeout
        seen = 0
        while True:
            for line in self.lines[seen:]:
                if found.search(line):
                    return line
            seen = len(self.lines)
            assert self.process.stdout is not None
            remaining = deadline - time.monotonic()
            assert remaining > 0, f"no line matching {pattern!r}; got {self.lines}"
            raw = await asyncio.wait_for(self.process.stdout.readline(), timeout=remaining)
            assert raw, f"the worker exited; got {self.lines}"
            self.lines.append(raw.decode().rstrip("\n"))

    async def stop(self, sig: int = signal.SIGTERM) -> int:
        self.process.send_signal(sig)
        out, _ = await asyncio.wait_for(self.process.communicate(), timeout=30)
        self.lines += out.decode().splitlines()
        assert self.process.returncode is not None
        return self.process.returncode


type StartWorker = Callable[..., Awaitable[Worker]]


@pytest.fixture
async def start_worker(project: Path) -> AsyncIterator[StartWorker]:
    started: list[Worker] = []

    async def start(env: dict[str, str], *args: str) -> Worker:
        worker = Worker(await spawn(project, env, "worker", *args))
        started.append(worker)
        return worker

    try:
        yield start
    finally:
        for worker in started:
            if worker.process.returncode is None:
                worker.process.kill()
                await worker.process.wait()


async def dispatch(job: str, **inputs: str) -> str:
    async with context(actor=SYSTEM, org=None):
        return await getattr(shop(), job).dispatch(**inputs)


@redis_only
@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
async def test_a_worker_runs_a_queued_job_then_exits_cleanly_on_a_signal(
    build: Build, clock: Clock, redis_url: str, project: Path, start_worker: StartWorker, sig: int
) -> None:
    app = await build()
    clock.now = time.time()
    job_id = await dispatch("RecordRun", label="needle-in-the-inputs")
    env = env_for(project, app.settings.database_url or "", redis_url=redis_url)
    worker = await start_worker(env)
    line = await worker.wait_for(r"^record_run \S+ ")
    assert line == f"record_run {job_id} succeeded attempts=1"
    assert await worker.stop(sig) == 0
    assert "needle-in-the-inputs" not in "\n".join(worker.lines)  # never its inputs
    assert "Traceback" not in "\n".join(worker.lines)
    assert await queued() == []


@redis_only
async def test_a_worker_serves_only_the_queues_it_is_given(
    build: Build, clock: Clock, redis_url: str, project: Path, start_worker: StartWorker
) -> None:
    app = await build()
    clock.now = time.time()
    await dispatch("RecordRun", label="default-queue")
    other_id = await dispatch("RecordElsewhere", label="other-queue")
    env = env_for(project, app.settings.database_url or "", redis_url=redis_url)
    worker = await start_worker(env, "--queue", "other", "--concurrency", "2")
    assert await worker.wait_for(r"^record_elsewhere ") == f"record_elsewhere {other_id} succeeded attempts=1"
    assert await worker.stop() == 0
    assert not any(line.startswith("record_run ") for line in worker.lines)
    assert [e.name for e in await queued()] == ["record_run"]  # the default queue was left alone


def test_the_memory_driver_is_refused_with_exit_2(
    fresh_process: None, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = env_for(project, f"sqlite+aiosqlite:///{project}/w.db", redis_url=None, driver="memory")
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.chdir(project)
    monkeypatch.syspath_prepend(str(REPO))
    for command, message in (
        (
            ["worker"],
            "the memory driver keeps jobs in one process and runs nothing by itself; use QUEUE_DRIVER=redis for a worker",
        ),
        (["scheduler"], "the memory driver keeps jobs in one process; use QUEUE_DRIVER=redis for the scheduler"),
        (["jobs:failed"], "use QUEUE_DRIVER=redis"),
        (["jobs:retry", "abc"], "use QUEUE_DRIVER=redis"),
    ):
        sys.modules.pop("jobapp", None)
        result = CliRunner().invoke(cli.main, ["--app", "jobapp:app", *command])
        assert result.exit_code == 2, result.output
        assert message in result.output
    sys.modules.pop("jobapp", None)


@redis_only
async def test_jobs_failed_lists_a_parked_job_and_jobs_retry_queues_it_again(
    build: Build, clock: Clock, redis_url: str, project: Path
) -> None:
    app = await build()
    clock.now = time.time()
    job_id = await dispatch("AlwaysFails")
    await run_pending()  # three runs, then parked
    assert [s.state for s in await runtime().driver.parked()] == ["failed"]
    env = env_for(project, app.settings.database_url or "", redis_url=redis_url)

    code, out = await cli_run(project, env, "jobs:failed")
    assert code == 0, out
    row = next(line for line in out.splitlines() if job_id in line)
    assert row.split()[:5] == [job_id, "always_fails", "failed", "RuntimeError", "3"]
    assert re.search(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d", row)  # when it finished
    assert "the secret detail" not in out

    code, out = await cli_run(project, env, "jobs:retry", job_id)
    assert code == 0, out
    assert [(e.job_id, e.attempt) for e in await queued()] == [(job_id, 0)]
    assert await runtime().driver.parked() == []
    code, out = await cli_run(project, env, "jobs:failed")
    assert code == 0 and job_id not in out


DASH_ID = "-MjXtloV-ALUWPOZxhOA1Q"  # an id token_urlsafe drew in CI: about 1 in 64 start with "-"


@redis_only
async def test_jobs_retry_takes_an_id_that_starts_with_a_dash(
    build: Build, clock: Clock, redis_url: str, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = await build()
    clock.now = time.time()
    monkeypatch.setattr("bast.jobs.job.new_job_id", lambda: DASH_ID)
    assert await dispatch("AlwaysFails") == DASH_ID
    await run_pending()
    env = env_for(project, app.settings.database_url or "", redis_url=redis_url)

    code, out = await cli_run(project, env, "jobs:retry", DASH_ID)
    assert code == 0, out
    assert f"Queued {DASH_ID} again" in out
    assert [(e.job_id, e.attempt) for e in await queued()] == [(DASH_ID, 0)]


@pytest.fixture
def requeued(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The ids `jobs:retry` asks to requeue, with no app or queue behind it (every one is found)."""
    ids: list[str] = []

    async def requeue(job_id: str) -> None:
        ids.append(job_id)

    monkeypatch.setattr(cli, "_queue_app", lambda ctx, what: (None, None))
    monkeypatch.setattr(cli, "_requeue", requeue)
    monkeypatch.setattr(cli, "_run_queue_command", lambda app, spec, coro, message: asyncio.run(coro))
    return ids


@pytest.mark.parametrize(
    ("args", "job_id"),
    [([DASH_ID], DASH_ID), (["-h"], "-h"), (["--help-me"], "--help-me"), (["--", DASH_ID], DASH_ID)],
)
def test_jobs_retry_reads_a_leading_dash_as_the_id_not_an_option(
    requeued: list[str], args: list[str], job_id: str
) -> None:
    result = CliRunner().invoke(cli.main, ["jobs:retry", *args])
    assert result.exit_code == 0, result.output
    assert requeued == [job_id]
    assert f"Queued {job_id} again" in result.output


@pytest.mark.parametrize("args", [["--help"], ["abc", "--help"], ["--help", "abc"]])
def test_jobs_retry_still_shows_its_help(requeued: list[str], args: list[str]) -> None:
    result = CliRunner().invoke(cli.main, ["jobs:retry", *args])
    assert result.exit_code == 0, result.output
    assert "Queue the parked job JOB_ID again" in result.output
    assert requeued == []


@pytest.mark.parametrize("args", [[], ["--"]])
def test_jobs_retry_without_an_id_is_a_usage_error(requeued: list[str], args: list[str]) -> None:
    result = CliRunner().invoke(cli.main, ["jobs:retry", *args])
    assert result.exit_code == 2, result.output
    assert "Missing argument 'JOB_ID'" in result.output
    assert requeued == []


@redis_only
async def test_jobs_failed_honours_its_limit(build: Build, clock: Clock, redis_url: str, project: Path) -> None:
    app = await build()
    clock.now = time.time()
    first = await dispatch("AlwaysFails")
    await run_pending()
    clock.advance(10)
    second = await dispatch("AlwaysFails")
    await run_pending()
    env = env_for(project, app.settings.database_url or "", redis_url=redis_url)
    code, out = await cli_run(project, env, "jobs:failed", "--limit", "1")
    assert code == 0, out
    assert second in out and first not in out  # the most recently parked first


@redis_only
async def test_jobs_retry_of_an_unknown_id_exits_1(build: Build, redis_url: str, project: Path) -> None:
    app = await build()
    env = env_for(project, app.settings.database_url or "", redis_url=redis_url)
    code, out = await cli_run(project, env, "jobs:retry", "no-such-job")
    assert code == 1
    assert "No parked job with that id" in out


ROTATED_KEY = "the-new-cli-jobs-key-at-least-32-bytes-long"


@redis_only
async def test_jobs_retry_resigns_a_parked_job_signed_with_a_previous_key(
    build: Build, clock: Clock, redis_url: str, project: Path
) -> None:
    app = await build()  # the jobs are signed with SECRET
    clock.now = time.time()
    job_id = await dispatch("AlwaysFails")
    await run_pending()
    env = env_for(project, app.settings.database_url or "", redis_url=redis_url)
    env.update(APP_KEY=ROTATED_KEY, APP_KEY_PREVIOUS=SECRET.get_secret_value())

    code, out = await cli_run(project, env, "jobs:retry", job_id)
    assert code == 0, out
    [held] = await queued()
    assert (held.job_id, held.attempt) == (job_id, 0)
    assert not verify(held)  # this process holds only SECRET: re-signed with the rotated key
    configure_settings(get_settings().model_copy(update={"app_key": SecretStr(ROTATED_KEY)}))
    assert signed_with_current(held)


@redis_only
async def test_jobs_retry_refuses_a_rejected_job_and_points_to_jobs_reseal(
    build: Build, clock: Clock, redis_url: str, project: Path
) -> None:
    app = await build()
    clock.now = time.time()
    job_id = await dispatch("RecordRun", label="x")
    await tamper(job_id, {"inputs": {"label": "changed"}})
    await run_pending()  # parked: EnvelopeRejected
    env = env_for(project, app.settings.database_url or "", redis_url=redis_url)

    code, out = await cli_run(project, env, "jobs:retry", job_id)
    assert code != 0
    assert "jobs:reseal" in out
    assert "changed" not in out and SECRET.get_secret_value() not in out
    assert [s.id for s in await runtime().driver.parked()] == [job_id]
    assert await queued() == []


@pytest.mark.parametrize("command", [["worker"], ["scheduler"], ["jobs:failed"], ["jobs:retry", "some-id"]])
async def test_the_redis_url_never_appears_in_output(project: Path, command: list[str]) -> None:
    url = f"redis://:{PASSWORD}@127.0.0.1:1/0"  # nothing listens on port 1
    write_schedule(project)  # the scheduler checks its entries before it connects
    env = env_for(project, f"sqlite+aiosqlite:///{project}/w.db", redis_url=url)
    code, out = await cli_run(project, env, *command)
    assert code == 1, out
    assert PASSWORD not in out and url not in out and "127.0.0.1:1" not in out
    assert "Traceback" not in out
    assert "Could not" in out and "ConnectionError" in out


async def test_a_bad_redis_url_never_appears_in_output(project: Path) -> None:
    url = f"redis+nonsense://:{PASSWORD}@host/0"
    env = env_for(project, f"sqlite+aiosqlite:///{project}/w.db", redis_url=url)
    code, out = await cli_run(project, env, "jobs:failed")
    assert code != 0
    assert PASSWORD not in out and url not in out


def test_mask_and_describe_hide_the_redis_url_and_its_password(
    fresh_process: None, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = f"redis://:{PASSWORD}@cache.internal:6379/0"
    for name, value in env_for(project, f"sqlite+aiosqlite:///{project}/w.db", redis_url=url).items():
        monkeypatch.setenv(name, value)
    monkeypatch.chdir(project)
    monkeypatch.syspath_prepend(str(REPO))
    sys.modules.pop("jobapp", None)
    cli._apps.clear()  # pyright: ignore[reportPrivateUsage]
    try:
        masked = cli._mask(f"cannot connect to {url} (password {PASSWORD})", "jobapp:app")  # pyright: ignore[reportPrivateUsage]
        assert PASSWORD not in masked and "cache.internal" not in masked and "***" in masked
        import redis.exceptions

        described = cli._describe(redis.exceptions.ConnectionError(f"Error connecting to {url}"))  # pyright: ignore[reportPrivateUsage]
        assert PASSWORD not in described and "cache.internal" not in described
        assert "ConnectionError" in described
        # a failure that is not a Redis error, but whose text holds the URL (the environment's)
        leaked = cli._describe(RuntimeError(f"bad thing at {url}"))  # pyright: ignore[reportPrivateUsage]
        assert PASSWORD not in leaked and "cache.internal" not in leaked
    finally:
        cli._apps.clear()  # pyright: ignore[reportPrivateUsage]
        sys.modules.pop("jobapp", None)


def test_the_jobs_commands_need_the_jobs_feature(
    fresh_process: None, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (project / "plainapp.py").write_text("from bast import Bast\napp = Bast(features=('database',))\n")
    monkeypatch.chdir(project)
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{project}/p.db")
    monkeypatch.syspath_prepend(str(REPO))
    for command in (["worker"], ["scheduler"], ["jobs:failed"], ["jobs:retry", "x"]):
        sys.modules.pop("plainapp", None)
        result = CliRunner().invoke(cli.main, ["--app", "plainapp:app", *command])
        assert result.exit_code == 2 and "'jobs' feature" in result.output, result.output
    sys.modules.pop("plainapp", None)


async def in_flight_count() -> int:
    client = runtime().driver.redis  # type: ignore[attr-defined]
    return int(await client.zcard(f"{REDIS_PREFIX}inflight"))


async def wait_in_flight(timeout: float = 30) -> None:
    deadline = time.monotonic() + timeout
    while await in_flight_count() == 0:
        assert time.monotonic() < deadline, "the job never started"
        await asyncio.sleep(0.05)


@redis_only
async def test_a_signal_while_a_job_runs_lets_it_finish_first(
    build: Build, clock: Clock, redis_url: str, project: Path, start_worker: StartWorker
) -> None:
    app = await build()
    clock.now = time.time()
    job_id = await dispatch("SlowOk")
    env = env_for(project, app.settings.database_url or "", redis_url=redis_url)
    worker = await start_worker(env)
    await worker.wait_for(r"^Worker serving")
    await wait_in_flight()
    code = await worker.stop(signal.SIGTERM)  # the job still has most of its second to run
    assert code == 0, worker.lines
    assert f"slow_ok {job_id} succeeded attempts=1" in worker.lines
    assert await in_flight_count() == 0
    assert await queued() == []


@redis_only
async def test_a_second_signal_exits_at_once_with_130(
    build: Build, clock: Clock, redis_url: str, project: Path, start_worker: StartWorker
) -> None:
    app = await build()
    clock.now = time.time()
    await dispatch("Hang")
    env = env_for(project, app.settings.database_url or "", redis_url=redis_url)
    worker = await start_worker(env)
    await worker.wait_for(r"^Worker serving")
    await wait_in_flight()
    worker.process.send_signal(signal.SIGTERM)
    await worker.wait_for(r"^Stopping")  # the first signal is handled: it waits for the job
    assert await worker.stop(signal.SIGTERM) == 130


@redis_only
async def test_jobs_failed_survives_a_finish_time_it_cannot_read(
    build: Build, clock: Clock, redis_url: str, project: Path
) -> None:
    import json

    app = await build()
    clock.now = time.time()
    broken = await dispatch("AlwaysFails")
    await run_pending()
    clock.advance(10)
    fine = await dispatch("AlwaysFails")
    await run_pending()
    client = runtime().driver.redis  # type: ignore[attr-defined]
    key = f"{REDIS_PREFIX}job:{broken}"
    for bad in ("x", 1e20, True):
        status = json.loads(await client.hget(key, "parked"))
        status["finished_at"] = bad
        await client.hset(key, "parked", json.dumps(status))
        env = env_for(project, app.settings.database_url or "", redis_url=redis_url)
        code, out = await cli_run(project, env, "jobs:failed")
        assert code == 0, out
        assert "Traceback" not in out
        row = next(line for line in out.splitlines() if broken in line)
        assert row.split()[-1] == "-"
        assert fine in out


def test_describe_also_hides_a_url_that_only_the_dotenv_file_gives(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = f"redis://:{PASSWORD}@cache.internal:6379/0"
    (project / ".env").write_text(f"REDIS_URL={url}\n")
    monkeypatch.chdir(project)
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    leaked = cli._describe(RuntimeError(f"bad thing at {url}"))  # pyright: ignore[reportPrivateUsage]
    assert PASSWORD not in leaked and "cache.internal" not in leaked


SCHEDULE_SOURCE = """
from bast import Schedule, daily
from tests.apps.jobshop import ScheduledTick

schedule = [Schedule("nightly", ScheduledTick, daily("03:00"), timezone="Europe/London")]
"""


def write_schedule(project: Path, source: str = SCHEDULE_SOURCE) -> None:
    (project / "config").mkdir(exist_ok=True)
    (project / "config" / "__init__.py").write_text("")
    (project / "config" / "schedule.py").write_text(source)


async def test_the_scheduler_without_entries_exits_1(project: Path) -> None:
    env = env_for(project, f"sqlite+aiosqlite:///{project}/w.db", redis_url="redis://127.0.0.1:1/0")
    code, out = await cli_run(project, env, "scheduler")
    assert code == 1, out
    assert "config/schedule.py has no entries: nothing to schedule" in out
    assert "Traceback" not in out


async def test_the_scheduler_says_why_it_read_no_schedule_without_a_config_package(project: Path) -> None:
    source = APP_SOURCE.replace('    config_package="config",  # the schedule, when a test writes one\n', "")
    assert "config_package" not in source.split("if os.environ")[0]
    (project / "jobapp.py").write_text(source)
    write_schedule(project)  # there, but not read: the features are given in code
    env = env_for(project, f"sqlite+aiosqlite:///{project}/w.db", redis_url="redis://127.0.0.1:1/0")
    code, out = await cli_run(project, env, "scheduler")
    assert code == 1, out
    assert "has no entries" not in out
    assert (
        "config/schedule.py was not read: the app gives its features in code without a config_package "
        "(pass config_package to Bast to read a schedule)"
    ) in out
    assert "Traceback" not in out


@redis_only
async def test_the_scheduler_lists_its_entries_and_stops_on_a_signal(
    build: Build, redis_url: str, project: Path
) -> None:
    app = await build()
    write_schedule(project)
    env = env_for(project, app.settings.database_url or "", redis_url=redis_url)
    process = Worker(await spawn(project, env, "scheduler"))
    try:
        line = await process.wait_for(r"^nightly ")
        assert re.fullmatch(r"nightly 0 3 \* \* \* Europe/London \d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", line), line
        await process.wait_for(r"^Scheduler serving")
        assert await process.stop() == 0
        assert "Traceback" not in "\n".join(process.lines)
    finally:
        if process.process.returncode is None:
            process.process.kill()
            await process.process.wait()


@redis_only
async def test_the_scheduler_stops_when_its_stop_is_set(
    build: Build, redis_url: str, project: Path, capsys: pytest.CaptureFixture[str]
) -> None:  # the command's loop, driven without signals
    await build()
    runtime().schedule = (Schedule("nightly", shop().ScheduledTick, "0 3 * * *"),)
    stop = asyncio.Event()
    asyncio.get_running_loop().call_later(0.2, stop.set)
    await asyncio.wait_for(cli._schedule(stop), timeout=10)  # pyright: ignore[reportPrivateUsage]
    assert "Scheduler serving" in capsys.readouterr().err


NO_SQLALCHEMY_SOURCE = '''
import asyncio
import importlib.abc
import sys


class _Blocked(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        if name == "sqlalchemy" or name.startswith("sqlalchemy."):
            raise ImportError(f"No module named {name!r}")
        return None


sys.meta_path.insert(0, _Blocked())

from bast import Bast, Context, Job, Schedule, Settings, policy
from bast import cli
from bast.jobs.runtime import runtime


@policy("tick.anyone")
def _anyone(actor, record):
    return True


class Tick(Job):
    """Do nothing."""

    policy = "tick.anyone"

    async def handle(self, ctx: Context) -> None:
        return None


async def main() -> None:
    import time

    Bast(features=["jobs"], settings=Settings(queue_driver="memory"))
    # Ten seconds into the current minute, and held there: the run never crosses a minute boundary, so
    # the every-minute entry fires exactly once however the wall clock falls.
    pinned = (int(time.time()) // 60) * 60 + 10.0
    runtime().clock = lambda: pinned
    runtime().schedule = (Schedule("tick", Tick, "* * * * *"),)
    stop = asyncio.Event()
    asyncio.get_running_loop().call_later(0.5, stop.set)
    await cli._schedule(stop)
    assert "sqlalchemy" not in sys.modules, "sqlalchemy was imported"
    print("QUEUED", len(runtime().driver.queued()))


asyncio.run(main())
'''


def test_the_scheduler_runs_without_sqlalchemy(tmp_path: Path) -> None:
    import subprocess

    (tmp_path / "nosa.py").write_text(NO_SQLALCHEMY_SOURCE)
    env = {key: value for key, value in os.environ.items() if key not in ("APP_MODULE", "REDIS_URL", "DATABASE_URL")}
    env.update(PYTHONPATH=str(REPO), APP_KEY=SECRET.get_secret_value(), QUEUE_DRIVER="memory")
    done = subprocess.run(
        [sys.executable, "nosa.py"], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert "QUEUED 1\n" in done.stdout, done.stdout  # the pinned clock's minute, once
    assert "Scheduler serving 1 entry\n" in done.stderr


async def test_the_scheduler_refuses_an_organization_that_does_not_exist(build: Build) -> None:
    await build(("database", "auth", "organizations", "audit", "jobs"))
    from bast.organizations import Organization

    async with context(actor=SYSTEM, org=None):
        acme = Organization(name="Acme", slug="acme")
        await acme.save()
    tick = shop().ScheduledTick
    runtime().schedule = (
        Schedule("fine", tick, "0 3 * * *", organization=acme.id),
        Schedule("typo", tick, "0 3 * * *", organization=acme.id + 998),
    )
    with pytest.raises(click.ClickException) as raised:
        await asyncio.wait_for(cli._schedule(asyncio.Event()), timeout=10)  # pyright: ignore[reportPrivateUsage]
    assert raised.value.message == (
        f"config/schedule.py: schedule entry 'typo': organization {acme.id + 998} does not exist"
    )


class HungRedis:
    """A server that accepts connections and never answers: a Redis connect that hangs."""

    def __init__(self) -> None:
        self.connected = asyncio.Event()
        self.server: asyncio.Server | None = None

    async def __aenter__(self) -> str:
        async def hang(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            self.connected.set()
            while await reader.read(1024):
                pass
            writer.close()

        self.server = await asyncio.start_server(hang, "127.0.0.1", 0)
        port = self.server.sockets[0].getsockname()[1]
        return f"redis://127.0.0.1:{port}/0"

    async def __aexit__(self, *exc: object) -> None:
        assert self.server is not None
        self.server.close()


@pytest.mark.parametrize("command", ["scheduler", "worker"])
async def test_a_signal_during_a_hung_redis_connect_stops_cleanly(project: Path, command: str) -> None:
    write_schedule(project)
    hung = HungRedis()
    async with hung as url:
        env = env_for(project, f"sqlite+aiosqlite:///{project}/w.db", redis_url=url)
        process = await spawn(project, env, command)
        try:
            await asyncio.wait_for(hung.connected.wait(), timeout=30)
            started = time.monotonic()
            process.send_signal(signal.SIGTERM)
            out, _ = await asyncio.wait_for(process.communicate(), timeout=30)
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
    text = out.decode()
    assert process.returncode == 0, text
    assert time.monotonic() - started < 4, text  # not after the 5-second connect timeout
    assert "Stopping" in text and "Could not reach Redis" not in text and "Traceback" not in text


@pytest.mark.parametrize("command", ["scheduler", "worker"])
async def test_a_second_signal_during_a_hung_redis_connect_quits_at_once(project: Path, command: str) -> None:
    write_schedule(project)
    hung = HungRedis()
    async with hung as url:
        env = env_for(project, f"sqlite+aiosqlite:///{project}/w.db", redis_url=url)
        process = await spawn(project, env, command)
        try:
            await asyncio.wait_for(hung.connected.wait(), timeout=30)
            # Both signals arrive together: paused, they wait, and are handled one after the other.
            process.send_signal(signal.SIGSTOP)
            process.send_signal(signal.SIGTERM)
            process.send_signal(signal.SIGINT)
            process.send_signal(signal.SIGCONT)
            out, _ = await asyncio.wait_for(process.communicate(), timeout=30)
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
    assert process.returncode == 130, out.decode()


def _recorded_worker(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    """Stub the worker's app and loop so `worker` can be run without Redis; returns the queues served."""
    served: list[tuple[str, ...]] = []

    async def serve(queues: tuple[str, ...], concurrency: int, heartbeat: Path | None) -> None:
        served.append(queues)

    monkeypatch.setattr(cli, "_queue_app", lambda ctx, what: ("jobapp:app", object()))
    monkeypatch.setattr(cli, "_serve", serve)
    monkeypatch.setattr(cli, "_run_queue_command", lambda app, spec, work, what: asyncio.run(work))
    return served


def test_a_worker_with_no_queue_serves_default_and_mail(monkeypatch: pytest.MonkeyPatch) -> None:
    served = _recorded_worker(monkeypatch)
    result = CliRunner().invoke(cli.main, ["worker"])
    assert result.exit_code == 0, result.output
    assert served == [("default", "mail")]


def test_the_queue_option_replaces_the_default_queues(monkeypatch: pytest.MonkeyPatch) -> None:
    served = _recorded_worker(monkeypatch)
    assert CliRunner().invoke(cli.main, ["worker", "--queue", "default"]).exit_code == 0
    assert CliRunner().invoke(cli.main, ["worker", "--queue", "other", "--queue", "mail"]).exit_code == 0
    assert served == [("default",), ("other", "mail")]


def test_the_worker_help_names_the_default_queues() -> None:
    result = CliRunner().invoke(cli.main, ["worker", "--help"])
    assert "default: default and mail" in " ".join(result.output.split())
