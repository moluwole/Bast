"""Helpers for the `oauth` feature's tests: an app with every feature and a small world of users and organizations."""

import os
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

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


# --- OAuth tokens on the MCP door (tests/oauth/test_step.py, tests/oauth/test_challenge.py) ---------------

CHATGPT = "https://chatgpt.com/oauth/client.json"
PING = "oauth_ping"


@dataclass
class Connected:
    """A connection and its tokens, as `ExchangeCode` stores them."""

    connection_id: int
    access: str
    refresh: str


def define_ping() -> None:
    """A public tool (`oauth_ping`), registered inside the test's registry snapshots."""

    from bast import Action, Context

    class OauthPing(Action):
        """Answer pong, to anyone."""

        policy = "public"
        mutates = False
        tool = True
        path = "/oauth-tests/ping"

        async def handle(self, ctx: Context) -> dict[str, Any]:
            return {"pong": True, "actor": ctx.actor.type}

    del OauthPing


def oauth_shop(settings: Settings, url: str, *, oauth: bool = True, **options: Any) -> Bast:
    """tests/apps/minishop.py with every feature, `mcp` and (unless `oauth` is False) `oauth`, the tools of
    `tests.support.mcp_tokens.define_tools` and `define_ping`."""
    import sys

    from tests.conftest import ALL_FEATURES
    from tests.support.mcp_tokens import MINISHOP, define_tools

    sys.modules.pop(MINISHOP, None)
    define_tools()
    define_ping()
    features = (*ALL_FEATURES, "mcp", *(("oauth",) if oauth else ()))
    changed = settings.model_copy(update={"database_url": url, "oauth_consent_url": CONSENT_URL, "app_url": APP_URL})
    return Bast(modules=[MINISHOP], features=features, settings=changed, **options)


async def connect(
    user_id: int,
    organization_id: int | None,
    *,
    client_name: str = "ChatGPT",
    client_id: str = CHATGPT,
    expires_in: timedelta = timedelta(hours=1),
) -> Connected:
    """A connection of `user_id` (in `organization_id`, with `organizations`) and an access and refresh token
    for it, stored as `bast.oauth.token.issue_pair` stores them; the plaintexts."""
    from bast.oauth.material import new_access_token, new_refresh_token
    from bast.oauth.models import OAuthConnection, OAuthToken

    async with context(actor=system("test"), org=organization_id):
        connection = OAuthConnection(user_id=user_id, client_id=client_id, client_name=client_name)
        if organization_id is not None:
            connection.organization_id = organization_id  # pyright: ignore[reportAttributeAccessIssue]
        await connection.save()
        access, access_prefix, access_hash = new_access_token()
        refresh, refresh_prefix, refresh_hash = new_refresh_token()
        now = datetime.now(UTC)
        for kind, prefix, secret_hash in (("access", access_prefix, access_hash), ("refresh", refresh_prefix, refresh_hash)):
            await OAuthToken(
                connection_id=connection.id, kind=kind, prefix=prefix, secret_hash=secret_hash, expires_at=now + expires_in
            ).save()
        return Connected(connection.id, access, refresh)
