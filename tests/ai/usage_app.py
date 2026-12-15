"""An app with `ai` and `database` on, its tables created, for the usage and limit tests.

The database is `bast.testing.database.test_database_url`'s (`BAST_TEST_DATABASE_URL`, then `TEST_DATABASE_URL`,
else a SQLite file in the test's directory), and its tables are dropped through `drop_tables`, behind the
safe-to-empty guard.
"""

import asyncio
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

import bast
from bast import Bast, Settings
import bast.ai.actions
import bast.ai.models
from bast.ai.driver import ModelReply, Usage
from bast.database import engine as bast_db
from bast.models import registry
from bast.testing.database import drop_tables, test_database_url

CONFIG = """
from pydantic import SecretStr

providers = {{"main": {{"driver": "fake", "api_key": SecretStr("sk-test-123")}}}}
models = {{
    "default": {{
        "provider": "main", "model": "m-1", "timeout": 5, "deadline": 10, "retries": 2,
        "price": {{"input": 4, "output": 20}},
    }},{free}
}}
"""
FREE = """
    "free": {{"provider": "main", "model": "m-free", "retries": 0}},"""

REGISTERED = (bast.ai.actions.SetAiLimit, bast.ai.models.AiUsage, bast.ai.models.AiLimit, bast.ai.models.AiTotal)
"""Imported at collection, before any registry snapshot: a framework model or action first imported inside one is
forgotten on exit, and the next app would find its module imported and nothing registered."""

WITH_DATABASE = ("database", "auth", "organizations", "audit", "ai")
SECRET = SecretStr("usage-tests-secret-key-at-least-32-bytes")

_packages = iter(range(1_000_000))


def database_url(tmp_path: Path) -> str:
    return test_database_url(tmp_path)


def config_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, features: tuple[str, ...], *, free: bool
) -> str:
    """A config package; with `free`, a model `free` with no price too (refused while a limit is set)."""
    name = f"usage_ai_config_{next(_packages)}"
    package = tmp_path / name
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "app.py").write_text(f"features = {list(features)!r}\n")
    (package / "ai.py").write_text(CONFIG.format(free=FREE.format() if free else ""))
    monkeypatch.syspath_prepend(str(tmp_path))  # pyright: ignore[reportUnknownMemberType]
    return name


def build(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    features: tuple[str, ...] = WITH_DATABASE,
    url: str | None = None,
    **settings: Any,
) -> Bast:
    if "database" in features:
        settings.setdefault("database_url", url or database_url(tmp_path))
    settings.setdefault("app_key", SECRET)
    settings.setdefault("ai_model", "default")
    return Bast(features=list(features), settings=Settings(**settings), config_package=config_package(
        tmp_path, monkeypatch, features, free=not settings.get("ai_usage_limit")
    ))


@asynccontextmanager
async def tables(app: Bast) -> AsyncGenerator[Bast]:
    """`app`'s tables, created now and dropped afterwards."""
    engine = app.database.engine
    try:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.create_all)
        yield app
    finally:
        try:
            await drop_tables(engine)
        finally:
            await engine.dispose()
        bast_db.reset()


def reply(text: str = "ok", *, input: int = 1, output: int = 1) -> ModelReply:
    return ModelReply(text=text, tool_calls=[], stop="end", usage=Usage(input=input, output=output))


SYSTEM = bast.system("tester")


def in_org(org: int | None, label: str = "test.call") -> Any:
    return bast.context(actor=SYSTEM, org=org, label=label)


async def settled() -> None:
    """Return once every record has been written or has failed at least once: no first write still running
    past its caller's wait (`RECORD_TIMEOUT`), and no record queued untried behind slow writes
    (`WRITES_MAX`). Under load either can be left (CI runs 49459926138 and 49461863599), and a test that
    reads right after recording must not read before they land. A record whose write failed is not waited for
    (`DatabaseUsage.drained` is that). Waits on the store's own events (`DatabaseUsage.changed`), never a clock."""
    from bast.ai.usage_store import DatabaseUsage
    from bast.hooks import get_hooks

    ai = get_hooks().ai
    if ai is None or not isinstance(ai.usage, DatabaseUsage):
        return
    store = ai.usage

    async def settle() -> None:
        while True:
            if writes := set(store._first_writes):  # pyright: ignore[reportPrivateUsage]
                await asyncio.wait(writes)
            elif any(not q.failures for q in store._pending):  # pyright: ignore[reportPrivateUsage]
                await store.changed()  # the retry writes them, or fails them once
            else:
                return

    await asyncio.wait_for(settle(), timeout=10)


def waiting_for_every_write(monkeypatch: pytest.MonkeyPatch) -> None:
    """The caller waits for its record's write however long it takes (no `RECORD_TIMEOUT`), so a test of what
    that write does (its conflicts, its errors, its log) sees its outcome on any machine, however loaded: a write
    that outlasts the caller's wait is a separate path, logged as a timeout (17tnw2btr75)."""
    monkeypatch.setattr("bast.ai.usage_store.RECORD_TIMEOUT", None)


async def usage_rows(*, settle: bool = True) -> list[Any]:
    """Every `AiUsage` row, once the records' first writes have finished (`settled`, unless `settle` is False:
    a test that holds one hanging)."""
    from bast.ai.models import AiUsage

    if settle:
        await settled()
    async with bast.context(actor=bast.system("reader"), org=None, label="test.read"):
        return await AiUsage.query().order_by("id").get()


async def new_organization(name: str) -> int:
    from bast.organizations import Organization

    async with bast.context(actor=bast.system("seed"), org=None, label="test.seed"):
        org = Organization(name=name, slug=name.lower())
        await org.save()
        return org.id


STARVED_POOL: dict[str, Any] = {"database_pool_size": 1, "database_max_overflow": 0, "database_pool_timeout": 0.3}
"""A pool of one that gives up after 0.3 s: held by `holding_the_only_connection`, it is starved."""


@asynccontextmanager
async def holding_the_only_connection() -> AsyncGenerator[None]:
    """Another context queries and keeps its connection until the block ends: with `STARVED_POOL`, anything else
    that needs a connection waits on the pool, which gives up with SQLAlchemy's pool `TimeoutError`."""
    from bast.ai.models import AiUsage

    held, release = asyncio.Event(), asyncio.Event()

    async def hold() -> None:
        async with bast.context(actor=bast.system("holder"), org=None, label="test.hold"):
            await AiUsage.query().count()
            held.set()
            await release.wait()

    holder = asyncio.create_task(hold())
    await asyncio.wait_for(held.wait(), timeout=5)
    try:
        yield
    finally:
        release.set()
        await holder


def frozen(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], None]:
    """`freeze("2027-01-31T23:59:59")` makes the usage clock read that UTC time."""
    from datetime import UTC, datetime

    def freeze(when: str) -> None:
        moment = datetime.fromisoformat(when).replace(tzinfo=UTC)
        monkeypatch.setattr("bast.ai.usage_store._now", lambda: moment)

    return freeze


MICRO = Decimal("0.000001")
