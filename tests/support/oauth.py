"""Helpers for the `oauth` feature's tests: an app with every feature and a small world of users and organizations."""

import os
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

from bast import Bast, Settings
from bast._context import context, system
from bast.auth import User, hash_password
from bast.database import engine as bast_db
from bast.models import registry
from bast.organizations import Membership, Organization

FEATURES = ("database", "auth", "organizations", "audit", "mail", "mcp", "oauth")
CONSENT_URL = "https://app.example.com/connect"
APP_URL = "https://api.example.com"
PASSWORD = "correct horse battery"


def oauth_app(tmp_path: Path, features: tuple[str, ...] = FEATURES, consent_url: str = CONSENT_URL) -> Bast:
    """An app with `features` on a test database (`TEST_DATABASE_URL`, else SQLite in `tmp_path`)."""
    url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/oauth.db"
    settings = Settings(
        database_url=url,
        app_key="oauth-tests-secret-key-at-least-32-bytes",  # pyright: ignore[reportArgumentType]
        mail_mailer="memory",
        oauth_consent_url=consent_url,
        app_url=APP_URL,
    )
    return Bast(features=features, settings=settings)


async def built(app: Bast) -> AsyncIterator[Bast]:
    """`app` with its tables created; they are dropped afterwards."""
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


@dataclass
class World:
    org_a: int
    org_b: int
    ada: int  # owns A, member of B
    bo: int  # member of A


async def make_world() -> World:
    async with context(actor=system("test"), org=None):
        a = Organization(name="A", slug="a")
        b = Organization(name="B", slug="b")
        await a.save()
        await b.save()
        ada = User(email="ada@x.io", password_hash=hash_password(PASSWORD), name="Ada")
        bo = User(email="bo@x.io", password_hash=hash_password(PASSWORD), name="Bo")
        await ada.save()
        await bo.save()
        await Membership(user_id=ada.id, organization_id=a.id, role="owner").save()
        await Membership(user_id=ada.id, organization_id=b.id, role="member").save()
        await Membership(user_id=bo.id, organization_id=a.id, role="member").save()
        return World(a.id, b.id, ada.id, bo.id)
