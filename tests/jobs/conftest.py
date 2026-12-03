"""Apps with the `jobs` feature on the in-process queue (tests/apps/jobshop.py), a clock the
tests move by hand, and helpers to read what the jobs did."""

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
from bast.jobs.drivers.memory import MemoryDriver
from bast.jobs.runtime import JobsRuntime, runtime
from bast.models import registry

APP_MODULE = "tests.apps.jobshop"
SECRET = SecretStr("jobs-tests-secret-key-at-least-32-bytes-long")
JOBS = ("database", "auth", "audit", "jobs")
SYSTEM = system("test")

type Build = Callable[..., Awaitable[Bast]]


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
async def build(tmp_path: Path, fresh_process: None, clock: Clock) -> AsyncIterator[Build]:
    """Build the job shop with `features` (database, auth, audit and jobs by default) and its
    tables; the jobs runtime and its queue run on `clock`."""
    apps: list[Bast] = []

    async def _build(features: Iterable[str] = JOBS, *, app_key: SecretStr | None = SECRET) -> Bast:
        sys.modules.pop(APP_MODULE, None)
        url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/jobs.db"
        app = Bast(
            modules=[APP_MODULE],
            features=features,
            settings=Settings(database_url=url, app_key=app_key, queue_driver="memory"),
        )
        apps.append(app)
        if "jobs" in app.features:
            jobs = runtime()
            jobs.clock = clock
            driver(jobs).clock = clock
        async with app.database.engine.begin() as conn:
            await conn.run_sync(registry.metadata.create_all)
        return app

    try:
        yield _build
    finally:
        for app in apps:
            async with app.database.engine.begin() as conn:
                await conn.run_sync(registry.metadata.drop_all)
            await app.database.engine.dispose()
        bast_db.reset()


def driver(jobs: JobsRuntime | None = None) -> MemoryDriver:
    queue = (jobs or runtime()).driver
    assert isinstance(queue, MemoryDriver)
    return queue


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
