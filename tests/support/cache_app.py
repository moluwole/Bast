"""Fixtures for the cache tests that need a database: the `cacheshop` app (database, auth, organizations, audit,
mail and cache on the memory store), a client for it, and members of organizations to call it as."""

import os
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from bast import Bast, Settings
from bast._context import context, system
from bast.auth import User, hash_password, issue_access_token
from bast.database import engine as bast_db
from bast.models import registry
from bast.organizations import Membership, Organization

SYSTEM = system("test")
SECRET = SecretStr("cache-tests-secret-key-at-least-32-bytes")
APP_MODULE = "tests.apps.cacheshop"


def settings_for(tmp_path: Path, **overrides: Any) -> Settings:
    url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/cache.db"
    options: dict[str, Any] = {"database_url": url, "app_key": SECRET, "cache_store": "memory", **overrides}
    return Settings(_env_file=None, **options)  # pyright: ignore[reportCallIssue]


@pytest.fixture
async def app(tmp_path: Path) -> AsyncIterator[Bast]:
    sys.modules.pop(APP_MODULE, None)
    built = Bast(modules=[APP_MODULE], features=_features(), settings=settings_for(tmp_path))
    engine = built.database.engine
    try:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.create_all)
        yield built
    finally:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.drop_all)
        await engine.dispose()
        bast_db.reset()


def _features() -> tuple[str, ...]:
    from tests.apps.cacheshop import FEATURES

    return FEATURES


@pytest.fixture
async def client(app: Bast) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        yield c


async def make_org(name: str) -> int:
    async with context(actor=SYSTEM, org=None):
        org = Organization(name=name, slug=name)
        await org.save()
        return org.id


async def make_member(email: str, org: int | None = None, role: str = "owner") -> tuple[int, dict[str, str]]:
    """A user who is a member of `org` (a new organization when None); (organization id, auth headers)."""
    if org is None:
        org = await make_org(email.split("@")[0])
    async with context(actor=SYSTEM, org=None):
        user = User(email=email, password_hash=hash_password("correct horse battery"), name="Member")
        await user.save()
        await Membership(user_id=user.id, organization_id=org, role=role).save()
    token = issue_access_token(user.id)
    return org, {"Authorization": f"Bearer {token}", "X-Organization": str(org)}
