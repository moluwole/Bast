"""Apps with the `jobs` feature (tests/apps/jobshop.py) on the in-process queue, or on Redis for
tests marked `both_drivers`; a clock the tests move by hand; and helpers to read what the jobs did
and what the queue holds, whichever driver holds it."""

import asyncio
import json
import os
import sys
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from pydantic import SecretStr

from bast import Bast, Settings
from bast._context import Actor, context, system
from bast.audit import AuditEntry
from bast.auth import User, hash_password
from bast.auth.models import UserRole
from bast.database import engine as bast_db
from bast.jobs.drivers import QueueDriver
from bast.jobs.drivers.memory import MemoryDriver
from bast.jobs.envelope import Envelope
from bast.jobs.runtime import JobsRuntime, runtime
from bast.models import registry
from bast.settings import configure_settings, get_settings
from tests.conftest import REDIS_PREFIX

APP_MODULE = "tests.apps.jobshop"
SECRET = SecretStr("jobs-tests-secret-key-at-least-32-bytes-long")
JOBS = ("database", "auth", "audit", "jobs")
SYSTEM = system("test")

type Build = Callable[..., Awaitable[Bast]]

both_drivers = pytest.mark.parametrize("queue_driver", ["memory", "redis"], indirect=True)
"""Run the test on the in-process queue and on Redis (skipped without `TEST_REDIS_URL`)."""


class Clock:
    """A clock that moves only when told to."""

    def __init__(self, now: float = 1_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def queue_driver(request: pytest.FixtureRequest) -> str:
    """The queue the job shop runs on: "memory" unless the test is marked `both_drivers`."""
    name: str = getattr(request, "param", "memory")
    if name == "redis":
        request.getfixturevalue("redis_url")
    return name


@pytest.fixture
async def build(tmp_path: Path, fresh_process: None, clock: Clock, queue_driver: str) -> AsyncIterator[Build]:
    """Build the job shop (and any further app `modules`) with `features` (database, auth, audit and
    jobs by default; None: those of `config_package`), reading its schedule from `config_package`
    when one is given, and its tables, on `queue_driver`; the jobs runtime and its queue run on `clock`."""
    apps: list[Bast] = []
    redis_url = os.environ.get("TEST_REDIS_URL") if queue_driver == "redis" else None

    async def _build(
        features: Iterable[str] | None = JOBS,
        *,
        app_key: SecretStr | None = SECRET,
        config_package: str | None = None,
        modules: Iterable[str] = (),
        **settings: Any,
    ) -> Bast:
        extra = list(modules)
        for name in (APP_MODULE, *extra):
            sys.modules.pop(name, None)
        url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/jobs.db"
        app = Bast(
            modules=[APP_MODULE, *extra],
            features=features,
            config_package=config_package,
            settings=Settings(
                database_url=url,
                app_key=app_key,
                queue_driver="redis" if redis_url else "memory",
                redis_url=SecretStr(redis_url) if redis_url else None,
                **settings,
            ),
        )
        apps.append(app)
        if "jobs" in app.features:
            jobs = runtime()
            jobs.clock = clock
            if redis_url:
                from bast.jobs.drivers.redis import RedisDriver

                built = jobs.driver
                assert isinstance(built, RedisDriver)  # what QUEUE_DRIVER=redis builds
                jobs.driver = RedisDriver(
                    redis_url,
                    prefix=REDIS_PREFIX,
                    status_retention=app.settings.job_status_retention,
                    visibility_margin=app.settings.job_visibility_margin,
                    clock=clock,
                )
                await built.close()
            else:
                memory = jobs.driver
                assert isinstance(memory, MemoryDriver)
                memory.clock = clock
            runtimes.append(jobs)
        if "database" in app.features:
            async with app.database.engine.begin() as conn:
                await conn.run_sync(registry.metadata.create_all)
        return app

    runtimes: list[JobsRuntime] = []
    try:
        yield _build
    finally:
        for jobs in runtimes:
            await jobs.close()
        for app in apps:
            if "database" not in app.features:
                continue
            async with app.database.engine.begin() as conn:
                await conn.run_sync(registry.metadata.drop_all)
            await app.database.engine.dispose()
        bast_db.reset()


def use_keys(app_key: str, *, next_key: str | None = None, previous: str | None = None) -> None:
    configure_settings(
        get_settings().model_copy(
            update={
                "app_key": SecretStr(app_key),
                "app_key_next": None if next_key is None else SecretStr(next_key),
                "app_key_previous": None if previous is None else SecretStr(previous),
            }
        )
    )


def driver() -> QueueDriver:
    return runtime().driver


async def queued() -> list[Envelope]:
    """Every job waiting to run, due or not."""
    queue = driver()
    if isinstance(queue, MemoryDriver):
        return queue.queued()
    from bast.jobs.drivers.redis import RedisDriver

    assert isinstance(queue, RedisDriver)
    return await queue.queued()


async def nothing_stored() -> bool:
    """Whether the queue holds no job and no status at all."""
    queue = driver()
    if isinstance(queue, MemoryDriver):
        return queue.queued() == [] and queue._statuses == {}  # pyright: ignore[reportPrivateUsage]
    from bast.jobs.drivers.redis import RedisDriver

    assert isinstance(queue, RedisDriver)
    return [key async for key in queue.redis.scan_iter(match=f"{queue.prefix}*")] == []


async def tamper(job_id: str, change: dict[str, Any]) -> None:
    """Change the stored envelope of a waiting job, as someone who can write to the queue could."""
    queue = driver()
    if isinstance(queue, MemoryDriver):
        stored = queue._ready  # pyright: ignore[reportPrivateUsage]
        stored[job_id] = json.dumps({**json.loads(stored[job_id]), **change})
        return
    from bast.jobs.drivers.redis import RedisDriver

    assert isinstance(queue, RedisDriver)
    key = queue.job_key(job_id)
    text = await queue.redis.hget(key, "envelope")  # pyright: ignore[reportGeneralTypeIssues]
    await queue.redis.hset(key, "envelope", json.dumps({**json.loads(text), **change}))  # pyright: ignore[reportGeneralTypeIssues]
    delivery = {name: str(value) for name, value in change.items() if name in ("attempt", "not_before")}
    if delivery:  # the driver keeps a job's delivery state beside its envelope
        await queue.redis.hset(key, mapping=delivery)  # pyright: ignore[reportGeneralTypeIssues]


def shop() -> ModuleType:
    return sys.modules[APP_MODULE]


async def make_user(email: str, *, roles: tuple[str, ...] = ("editor",), active: bool = True) -> Actor:
    async with context(actor=SYSTEM, org=None):
        user = User(email=email, password_hash=hash_password("correct horse"), name="Someone", is_active=active)
        await user.save()
        for role in roles:
            await UserRole(user_id=user.id, role=role).save()
    return Actor(type="user", id=str(user.id), roles=frozenset(roles))


async def audit_entries(**where: Any) -> list[AuditEntry]:
    async with context(actor=SYSTEM, org=None):
        return list(await AuditEntry.where(**where).order_by("id").get())


# --- the job shop as a project the `panther` CLI runs (tests/test_cli_jobs.py, and jobs tests that
# check what a command prints) -----------------------------------------------------------------------

REPO = Path(__file__).resolve().parents[2]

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
