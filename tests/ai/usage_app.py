"""An app with `ai` and `database` on, its tables created, for the usage and limit tests.

The database is `TEST_DATABASE_URL` when set (every CI database), else a SQLite file in the test's directory.
"""

import os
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

REGISTERED = (bast.ai.actions.SetAiLimit, bast.ai.models.AiUsage, bast.ai.models.AiLimit)
"""Imported at collection, before any registry snapshot: a framework model or action first imported inside one is
forgotten on exit, and the next app would find its module imported and nothing registered."""

WITH_DATABASE = ("database", "auth", "organizations", "audit", "ai")
SECRET = SecretStr("usage-tests-secret-key-at-least-32-bytes")

_packages = iter(range(1_000_000))


def database_url(tmp_path: Path, name: str = "usage") -> str:
    return os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/{name}.db"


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
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.drop_all)
        await engine.dispose()
        bast_db.reset()


def reply(text: str = "ok", *, input: int = 1, output: int = 1) -> ModelReply:
    return ModelReply(text=text, tool_calls=[], stop="end", usage=Usage(input=input, output=output))


SYSTEM = bast.system("tester")


def in_org(org: int | None, label: str = "test.call") -> Any:
    return bast.context(actor=SYSTEM, org=org, label=label)


async def usage_rows() -> list[Any]:
    from bast.ai.models import AiUsage

    async with bast.context(actor=bast.system("reader"), org=None, label="test.read"):
        return await AiUsage.query().order_by("id").get()


async def new_organization(name: str) -> int:
    from bast.organizations import Organization

    async with bast.context(actor=bast.system("seed"), org=None, label="test.seed"):
        org = Organization(name=name, slug=name.lower())
        await org.save()
        return org.id


def frozen(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], None]:
    """`freeze("2027-01-31T23:59:59")` makes the usage clock read that UTC time."""
    import sys
    from datetime import UTC, datetime

    # By the module object: `bast.ai.usage` the attribute is the function `ai.usage()`, not this module.
    module = sys.modules["bast.ai.usage"]

    def freeze(when: str) -> None:
        moment = datetime.fromisoformat(when).replace(tzinfo=UTC)
        monkeypatch.setattr(module, "_now", lambda: moment)

    return freeze


MICRO = Decimal("0.000001")
