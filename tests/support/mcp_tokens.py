"""Helpers for the personal MCP token tests (`tests/mcp/test_token_step.py`, `tests/mcp/test_token_audit.py`):
the minishop app with `mcp`, a world of two organizations and their people, tokens, and calls to the door."""

import os
import sys
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from starlette.datastructures import Headers

from bast import Action, Actor, Bast, Context, Settings, policy
from bast._context import context, system
from bast.audit import AuditEntry
from bast.auth import User, hash_password
from bast.database import engine as bast_db
from bast.mcp.door import call_tool
from bast.mcp.tokens import McpToken, new_mcp_token
from bast.models import registry
from bast.organizations import Membership, Organization
from tests.conftest import ALL_FEATURES
from tests.support.mcp import body, error

SYSTEM = system("test")
MINISHOP = "tests.apps.minishop"
WHO = "/token-tests/who"


# --- the tools: who is calling, and a mutating one ------------------------------------------------------


def _signed_in(actor: Actor, record: Any | None) -> bool:
    return actor.type != "anonymous"


def define_tools() -> None:
    """Tools for the test apps (`token_who`, `token_write`, policy `token_tests.user`), registered inside the
    test's registry snapshots."""
    policy("token_tests.user")(_signed_in)

    class TokenWho(Action):
        """Who is calling, with which roles, in which organization."""

        policy = "token_tests.user"
        mutates = False
        tool = True
        path = WHO

        async def handle(self, ctx: Context) -> dict[str, Any]:
            actor = ctx.actor
            return {"type": actor.type, "id": actor.id, "roles": sorted(actor.roles), "organization_id": ctx.organization_id}

    class TokenWrite(Action):
        """Change something, as the caller."""

        policy = "token_tests.user"
        tool = True

        async def handle(self, ctx: Context) -> dict[str, bool]:
            return {"ok": True}

    del TokenWho, TokenWrite


# --- the app ---------------------------------------------------------------------------------------------


def database_url(tmp_path: Path, name: str) -> str:
    """`TEST_DATABASE_URL` when set (each xdist worker has its own), else a SQLite file in `tmp_path`."""
    return os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/{name}.db"


async def built(app: Bast) -> AsyncIterator[Bast]:
    """`app` with its tables created; dropped and the engine disposed afterwards."""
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


def token_shop(settings: Settings, url: str, **options: Any) -> Bast:
    """tests/apps/minishop.py with every feature and `mcp`, and the tools of `define_tools`."""
    sys.modules.pop(MINISHOP, None)
    define_tools()
    return Bast(
        modules=[MINISHOP],
        features=(*ALL_FEATURES, "mcp"),
        settings=settings.model_copy(update={"database_url": url}),
        **options,
    )


# --- the world ----------------------------------------------------------------------------------------


@dataclass
class World:
    """Two organizations and their people."""

    org_a: int
    org_b: int
    ada: int  # owner of A, member of B
    bo: int  # member of A
    key: str  # an API key of A


async def make_world() -> World:
    """Organizations A and B; Ada owns A and is a member of B; Bo is a member of A; an API key of A."""
    from bast.auth import ApiKey, new_api_key

    async with context(actor=SYSTEM, org=None):
        a = Organization(name="A", slug="a")
        b = Organization(name="B", slug="b")
        await a.save()
        await b.save()
        ada = User(email="ada@x.io", password_hash=hash_password("correct horse battery"), name="Ada")
        bo = User(email="bo@x.io", password_hash=hash_password("correct horse battery"), name="Bo")
        await ada.save()
        await bo.save()
        await Membership(user_id=ada.id, organization_id=a.id, role="owner").save()
        await Membership(user_id=ada.id, organization_id=b.id, role="member").save()
        await Membership(user_id=bo.id, organization_id=a.id, role="member").save()
        plain, prefix, secret_hash = new_api_key()
        await ApiKey(name="ci", prefix=prefix, secret_hash=secret_hash, role="agent", organization_id=a.id).save()
        return World(a.id, b.id, ada.id, bo.id, plain)


async def make_token(
    user_id: int, organization_id: int | None, *, name: str = "laptop", expires_at: datetime | None = None
) -> str:
    """A personal token stored as `CreateMcpToken` stores one; its plaintext."""
    plaintext, prefix, secret_hash = new_mcp_token()
    async with context(actor=SYSTEM, org=None):
        token = McpToken(user_id=user_id, name=name, prefix=prefix, secret_hash=secret_hash, expires_at=expires_at)
        if organization_id is not None:
            token.organization_id = organization_id  # pyright: ignore[reportAttributeAccessIssue]
        await token.save()
    return plaintext


# --- calling the door ------------------------------------------------------------------------------------


def bearer(token: str, org: int | None = None) -> dict[str, str]:
    """The headers presenting `token`, and naming organization `org` when given."""
    headers = {"Authorization": f"Bearer {token}"}
    if org is not None:
        headers["X-Organization"] = str(org)
    return headers


async def quick(app: Bast, headers: dict[str, str], tool: str = "token_who") -> Any:
    """`tool` through the door's call handler, no transport: the result, or the error body."""
    result = await call_tool(tool, {}, Headers(headers), app.settings)
    return error(result) if result.is_error else body(result)


async def deactivate(user_id: int) -> None:
    """Deactivate the user `user_id`."""
    async with context(actor=SYSTEM, org=None):
        user = await User.find_or_fail(user_id)
        user.is_active = False
        await user.save()


async def entries(action: str) -> list[AuditEntry]:
    """The audit entries of `action`, oldest first."""
    async with context(actor=SYSTEM, org=None):
        return await AuditEntry.where(action=action).order_by("id").get()
