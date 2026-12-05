"""The audit log names the personal MCP token a tool call came through (`AuditEntry.credential`).

Only the token's name is recorded, never the token. REST calls and calls with any other credential
leave it empty.
"""

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from bast import Action, Bast, Context, Settings
from bast._context import context
from bast.auth import issue_access_token
from bast.mcp.tokens import new_mcp_token
from bast.organizations import Membership
from tests.support.mcp_tokens import (
    SYSTEM,
    World,
    bearer,
    built,
    database_url,
    deactivate,
    entries,
    make_token,
    make_world,
    quick,
    token_shop,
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
    async for app in built(token_shop(settings, database_url(tmp_path, "token-audit"))):
        yield app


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


# --- refusals after the token's secret matched name the token (final review I1) ---------------------------


async def _refused_entry(shop: Bast, headers: dict[str, str], code: str) -> tuple[str, str, str | None, str | None]:
    result = await quick(shop, headers, "token_audit_write")
    assert result["code"] == code, result
    [entry] = await entries("token_audit_write")
    return entry.outcome, entry.via, entry.error, entry.credential


async def test_token_used_with_another_organizations_header_is_audited_with_its_name(shop: Bast, world: World) -> None:
    token = await make_token(world.ada, world.org_a, name=NAME)
    entry = await _refused_entry(shop, bearer(token, world.org_b), "forbidden")
    assert entry == ("denied", "tool", "PolicyDenied", NAME)


async def test_former_members_token_is_audited_with_its_name(shop: Bast, world: World) -> None:
    token = await make_token(world.ada, world.org_a, name=NAME)
    async with context(actor=SYSTEM, org=world.org_a):
        await (await Membership.where(user_id=world.ada).first_or_fail()).delete()
    entry = await _refused_entry(shop, bearer(token), "forbidden")
    assert entry == ("denied", "tool", "PolicyDenied", NAME)


async def test_expired_token_is_audited_with_its_name(shop: Bast, world: World) -> None:
    expired = datetime.now(UTC) - timedelta(microseconds=1)
    token = await make_token(world.ada, world.org_a, name=NAME, expires_at=expired)
    entry = await _refused_entry(shop, bearer(token), "unauthenticated")
    assert entry == ("denied", "tool", "Unauthenticated", NAME)


async def test_inactive_users_token_is_audited_with_its_name(shop: Bast, world: World) -> None:
    token = await make_token(world.ada, world.org_a, name=NAME)
    await deactivate(world.ada)
    entry = await _refused_entry(shop, bearer(token), "unauthenticated")
    assert entry == ("denied", "tool", "Unauthenticated", NAME)


async def test_token_whose_secret_does_not_match_is_audited_without_a_name(shop: Bast, world: World) -> None:
    good = await make_token(world.ada, world.org_a, name=NAME)
    wrong_secret = good[:-1] + ("A" if good[-1] != "A" else "B")
    for token in (wrong_secret, new_mcp_token()[0]):
        assert (await quick(shop, bearer(token), "token_audit_write"))["code"] == "unauthenticated"
    found = await entries("token_audit_write")
    assert [(entry.outcome, entry.credential) for entry in found] == [("denied", None), ("denied", None)]
