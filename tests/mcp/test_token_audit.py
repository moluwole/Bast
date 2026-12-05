"""The audit log names the personal MCP token a tool call came through (`AuditEntry.credential`).

Only the token's name is recorded, never the token. REST calls and calls with any other credential
leave it empty.
"""

from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from bast import Action, Bast, Context, Settings
from bast.auth import issue_access_token
from tests.mcp.test_token_step import (  # noqa: F401  # pyright: ignore[reportUnusedImport]
    World,
    _built,  # pyright: ignore[reportPrivateUsage]
    _shop,  # pyright: ignore[reportPrivateUsage]
    _url,  # pyright: ignore[reportPrivateUsage]
    bearer,
    entries,
    make_token,
    make_world,
    quick,
)

NAME = "Ada's Claude"


def _define() -> None:
    class TokenAuditWrite(Action):
        """Change something, as the signed-in caller."""

        policy = "token_tests.user"
        tool = True
        path = "/token-audit/write"

        async def handle(self, ctx: Context) -> dict[str, bool]:
            return {"ok": True}

    class TokenAuditPublicWrite(Action):
        """Change something, open to anyone."""

        policy = "public"
        tool = True
        path = "/token-audit/public-write"

        async def handle(self, ctx: Context) -> dict[str, bool]:
            return {"ok": True}

    class TokenAuditPublicRead(Action):
        """Read something, open to anyone, audited."""

        policy = "public"
        mutates = False
        audit_reads = True
        tool = True
        path = "/token-audit/public-read"

        async def handle(self, ctx: Context) -> dict[str, bool]:
            return {"ok": True}

    del TokenAuditWrite, TokenAuditPublicWrite, TokenAuditPublicRead


@pytest.fixture
async def shop(tmp_path: Path, settings: Settings) -> AsyncIterator[Bast]:
    _define()
    async for built in _built(_shop(settings, _url(tmp_path, "token-audit"))):
        yield built


@pytest.fixture
async def world(shop: Bast) -> World:
    return await make_world()


async def test_tool_call_with_a_token_is_audited_with_its_name(shop: Bast, world: World) -> None:
    token = await make_token(world.ada, world.org_a, name=NAME)
    assert await quick(shop, bearer(token), "token_audit_write") == {"ok": True}
    [entry] = await entries("token_audit_write")
    assert entry.actor_type == "user"
    assert entry.actor_id == str(world.ada)
    assert entry.via == "tool"
    assert entry.credential == NAME
    assert entry.outcome == "succeeded"


async def test_the_token_itself_is_never_stored(shop: Bast, world: World) -> None:
    """`credential` is a column, not an input key, so redaction does not touch it; and it holds the name."""
    token = await make_token(world.ada, world.org_a, name="token")
    await quick(shop, bearer(token), "token_audit_write")
    [entry] = await entries("token_audit_write")
    assert entry.credential == "token"  # not "[redacted]"
    assert token not in repr(entry.inputs) + str(entry.credential)


@pytest.mark.parametrize("tool", ["token_audit_public_write", "token_audit_public_read"])
async def test_public_tool_with_a_token_records_the_name(shop: Bast, world: World, tool: str) -> None:
    token = await make_token(world.ada, world.org_a, name=NAME)
    assert await quick(shop, bearer(token), tool) == {"ok": True}
    [entry] = await entries(tool)
    assert entry.actor_id == str(world.ada)
    assert entry.organization_id is None  # a public action runs in no organization
    assert entry.credential == NAME


async def test_rest_and_access_token_calls_have_no_credential(shop: Bast, world: World) -> None:
    access = issue_access_token(world.ada)
    headers = bearer(access, world.org_a)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=shop), base_url="http://test") as client:
        rest = await client.post("/api/token-audit/write", json={}, headers=headers)
    assert rest.status_code == 200, rest.text
    assert await quick(shop, headers, "token_audit_write") == {"ok": True}
    found = await entries("token_audit_write")
    assert [(entry.via, entry.credential) for entry in found] == [("rest", None), ("tool", None)]


async def test_a_refused_token_is_audited_without_a_credential(shop: Bast, world: World) -> None:
    result = await quick(shop, bearer("bast_mcp_nope_nope"), "token_audit_write")
    assert result["code"] == "unauthenticated"
    [entry] = await entries("token_audit_write")
    assert entry.outcome == "denied"
    assert entry.credential is None
