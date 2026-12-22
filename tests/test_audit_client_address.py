"""The audit entry records the client address resolved through `TRUSTED_PROXIES` (`bast_audit_entries.client_address`)."""

import os
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest

from bast import Action, Bast, Context, Job, RateLimit, Settings
from bast._context import context, system
from bast.auth import User, issue_access_token
from bast.audit import CLIENT_ADDRESS_LENGTH, AuditEntry, DatabaseAuditSink, record
from bast.database import engine as bast_db
from bast.errors import PolicyDenied, Unauthenticated
from bast._redaction import AuditPrivacy
from bast.hooks import AuditRecord, get_hooks
from bast.jobs import run_pending
from bast.models import registry
from bast.testing.lifespan import running
from bast.testing.websocket import connect_realtime
from tests.support.mcp import body, mcp_client
from tests.support.rate_limits import PROXY, SECRET

ADDRESS = "198.51.100.7"
FEATURES = ("database", "auth", "audit", "jobs", "rate_limits", "mcp", "realtime")
PEER = (PROXY, 50000)
SYSTEM = system("test")
HEADERS = {"X-Forwarded-For": ADDRESS}

type Build = Callable[..., Any]


def define() -> None:
    class AuOk(Action):
        """Succeed."""

        policy = "public"
        path = "/au/ok"
        tool = True

        async def handle(self, ctx: Context) -> dict[str, Any]:
            return {}

    class AuDenied(Action):
        """Refused by the policy."""

        policy = "public"
        path = "/au/denied"

        async def handle(self, ctx: Context) -> dict[str, Any]:
            raise PolicyDenied("no")

    class AuFails(Action):
        """Raise."""

        policy = "public"
        path = "/au/fails"

        async def handle(self, ctx: Context) -> dict[str, Any]:
            raise RuntimeError("boom")

    class AuAuthed(Action):
        """Needs a signed-in caller."""

        policy = "authenticated"
        path = "/au/authed"
        tool = True

        async def handle(self, ctx: Context) -> dict[str, Any]:
            return {}

    class AuJob(Job):
        """A job."""

        policy = "public"

        async def handle(self, ctx: Context) -> None:
            return None

    class AuQueue(Action):
        """Queue the job."""

        policy = "public"
        path = "/au/queue"

        async def handle(self, ctx: Context) -> dict[str, Any]:
            await AuJob.dispatch()
            return {}

    class AuRefuse(Action):
        """Refuse, with a follow-up that writes."""

        policy = "public"
        path = "/au/refuse"

        async def handle(self, ctx: Context) -> None:
            async def follow_up(own: Context) -> None:
                from bast.auth import User

                await User(email="f@example.com", password_hash="x", name="f").save()

            raise Unauthenticated("refused").after_rollback(follow_up, actor=system("t"), label="au.follow_up")

    class AuLimited(Action):
        """Once a minute per address."""

        policy = "public"
        path = "/au/limited"
        rate_limits = (RateLimit("1/minute", by="ip"),)

        async def handle(self, ctx: Context) -> dict[str, Any]:
            return {}

    del AuOk, AuDenied, AuFails, AuAuthed, AuQueue, AuRefuse, AuLimited


@pytest.fixture
async def build(tmp_path: Path, fresh_process: None) -> AsyncIterator[Build]:
    define()

    @asynccontextmanager
    async def make(**settings: Any) -> AsyncIterator[tuple[Bast, httpx.AsyncClient]]:
        url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/audit_client.db"
        options: dict[str, Any] = {
            "database_url": url, "app_key": SECRET, "queue_driver": "memory", "rate_limit_store": "memory",
            "realtime_broker": "memory", "audit_client_address": "keep", **settings,
        }
        app = Bast(features=FEATURES, settings=Settings(**options))
        async with app.database.engine.begin() as conn:
            await conn.run_sync(registry.metadata.create_all)
        transport = httpx.ASGITransport(app=app, client=PEER)
        try:
            async with running(app), httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                yield app, client
        finally:
            async with app.database.engine.begin() as conn:
                await conn.run_sync(registry.metadata.drop_all)
            await app.database.engine.dispose()
            bast_db.reset()

    yield make


async def entries(action: str) -> list[AuditEntry]:
    async with context(actor=SYSTEM, org=None):
        return await AuditEntry.where(action=action).get()


async def test_a_succeeded_entry_has_the_address(build: Build) -> None:
    async with build(trusted_proxies=PROXY) as (_, client):
        assert (await client.post("/api/au/ok", headers=HEADERS)).status_code == 200
        [entry] = await entries("au_ok")
    assert (entry.outcome, entry.client_address) == ("succeeded", ADDRESS)


async def test_a_denied_entry_has_the_address(build: Build) -> None:
    async with build(trusted_proxies=PROXY) as (_, client):
        await client.post("/api/au/denied", headers=HEADERS)
        [entry] = await entries("au_denied")
    assert (entry.outcome, entry.client_address) == ("denied", ADDRESS)


async def test_a_failed_entry_has_the_address(build: Build) -> None:
    async with build(trusted_proxies=PROXY) as (_, client):
        await client.post("/api/au/fails", headers=HEADERS)
        [entry] = await entries("au_fails")
    assert (entry.outcome, entry.client_address) == ("failed", ADDRESS)


async def test_an_untrusted_peer_records_the_peer_not_the_header(build: Build) -> None:
    async with build() as (_, client):
        await client.post("/api/au/ok", headers=HEADERS)
        [entry] = await entries("au_ok")
    assert entry.client_address == PROXY


async def test_a_refused_caller_entry_has_the_address(build: Build) -> None:
    async with build(trusted_proxies=PROXY) as (_, client):
        response = await client.post("/api/au/authed", headers={**HEADERS, "Authorization": "Bearer nonsense"})
        assert response.status_code == 401
        [entry] = await entries("au_authed")
    assert (entry.outcome, entry.client_address) == ("denied", ADDRESS)


async def test_a_rate_limited_entry_has_the_address(build: Build) -> None:
    async with build(trusted_proxies=PROXY) as (_, client):
        assert (await client.post("/api/au/limited", headers=HEADERS)).status_code == 200
        assert (await client.post("/api/au/limited", headers=HEADERS)).status_code == 429
        [entry] = [e for e in await entries("au_limited") if e.error == "RateLimited"]
    assert (entry.outcome, entry.client_address) == ("denied", ADDRESS)


async def test_a_refused_caller_entry_has_the_address_in_forwarded_mode(build: Build) -> None:
    headers = {"Forwarded": f"for={ADDRESS}", "Authorization": "Bearer nonsense"}
    async with build(trusted_proxies=PROXY, trusted_proxy_header="forwarded") as (_, client):
        assert (await client.post("/api/au/authed", headers=headers)).status_code == 401
        [entry] = await entries("au_authed")
    assert (entry.outcome, entry.client_address) == ("denied", ADDRESS)


async def test_a_refused_graphql_caller_entry_has_the_address(build: Build) -> None:
    async with build(trusted_proxies=PROXY) as (_, client):
        response = await client.post(
            "/graphql", json={"query": "mutation { auAuthed }"}, headers={**HEADERS, "Authorization": "Bearer nonsense"}
        )
        assert response.status_code in (200, 401), response.text
        [entry] = await entries("au_authed")
    assert (entry.outcome, entry.via, entry.client_address) == ("denied", "graphql", ADDRESS)


async def test_a_refused_mcp_caller_entry_has_the_address(build: Build) -> None:
    async with build(trusted_proxies=PROXY) as (app, _):
        async with mcp_client(app, {**HEADERS, "Authorization": "Bearer nonsense"}) as tools:
            result = await tools.call_tool("au_authed", {})
        assert result.is_error is True
        [entry] = await entries("au_authed")
    assert (entry.outcome, entry.via, entry.client_address) == ("denied", "tool", ADDRESS)


async def test_a_refused_realtime_connect_entry_has_the_address(build: Build) -> None:
    async with build(trusted_proxies=PROXY) as (app, _):
        async with connect_realtime(app, "/realtime", headers=HEADERS, client=PEER) as socket:
            assert (await socket.auth(token="nonsense"))["type"] == "error"
        [entry] = await entries("realtime.connect")
    assert (entry.outcome, entry.via, entry.client_address) == ("denied", "websocket", ADDRESS)


async def test_a_refused_realtime_call_entry_has_the_address(build: Build) -> None:
    async with build(trusted_proxies=PROXY, realtime_recheck_interval=3600) as (app, _):
        async with context(actor=SYSTEM, org=None):
            user = User(email="rt@example.com", password_hash="x", name="rt")
            await user.save()
        async with connect_realtime(app, "/realtime", headers=HEADERS, client=PEER) as socket:
            assert (await socket.auth(token=issue_access_token(user.id)))["type"] == "ready"
            async with context(actor=SYSTEM, org=None):
                user.is_active = False  # by hand: no event, the connection stays open
                await user.save()
            answer = await socket.call("au_authed")
        assert answer["type"] == "error", answer
        [entry] = await entries("au_authed")
    assert (entry.outcome, entry.via, entry.client_address) == ("denied", "websocket", ADDRESS)


async def test_a_succeeded_graphql_entry_has_the_address(build: Build) -> None:
    async with build(trusted_proxies=PROXY) as (_, client):
        response = await client.post("/graphql", json={"query": "mutation { auOk }"}, headers=HEADERS)
        assert "errors" not in response.json(), response.text
        [entry] = await entries("au_ok")
    assert (entry.outcome, entry.via, entry.client_address) == ("succeeded", "graphql", ADDRESS)


async def test_a_succeeded_mcp_entry_has_the_address(build: Build) -> None:
    async with build(trusted_proxies=PROXY) as (app, _):
        async with mcp_client(app, HEADERS) as tools:
            assert body(await tools.call_tool("au_ok", {})) == {}
        [entry] = await entries("au_ok")
    assert (entry.outcome, entry.via, entry.client_address) == ("succeeded", "tool", ADDRESS)


async def test_a_succeeded_realtime_entry_has_the_address(build: Build) -> None:
    async with build(trusted_proxies=PROXY) as (app, _):
        async with connect_realtime(app, "/realtime", headers=HEADERS, client=PEER) as socket:
            assert (await socket.auth())["type"] == "ready"
            assert (await socket.call("au_ok"))["type"] == "result"
        [entry] = await entries("au_ok")
    assert (entry.outcome, entry.via, entry.client_address) == ("succeeded", "websocket", ADDRESS)


async def test_a_follow_up_entry_has_the_address(build: Build) -> None:
    async with build(trusted_proxies=PROXY) as (_, client):
        await client.post("/api/au/refuse", headers=HEADERS)
        [entry] = await entries("au.follow_up")
    assert entry.client_address == ADDRESS


async def test_a_job_entry_has_no_address(build: Build) -> None:
    async with build(trusted_proxies=PROXY) as (_, client):
        await client.post("/api/au/queue", headers=HEADERS)
        await run_pending()
        [entry] = await entries("au_job")
    assert entry.client_address is None


@pytest.fixture
def keep_addresses(monkeypatch: pytest.MonkeyPatch) -> None:
    # This file tests how the address travels; tests/test_audit_privacy*.py test the policy.
    monkeypatch.setattr(get_hooks(), "audit_privacy", AuditPrivacy(client_address="keep"))


async def test_record_cuts_a_long_address(database: Any, keep_addresses: None) -> None:
    await record(
        ctx_actor=SYSTEM, organization_id=None, action="x.long", via="rest", record_id=None, inputs={},
        outcome="succeeded", client_address="x" * 500,
    )
    [entry] = await entries("x.long")
    assert entry.client_address == "x" * CLIENT_ADDRESS_LENGTH == "x" * 45


async def test_the_sink_cuts_a_long_address(database: Any) -> None:
    await DatabaseAuditSink().record(
        AuditRecord(
            actor=SYSTEM, organization_id=None, action="x.sink", via="rest", record_id=None, inputs={},
            outcome="succeeded", client_address="y" * 500,
        )
    )
    [entry] = await entries("x.sink")
    assert entry.client_address == "y" * 45


async def test_an_ipv6_address_round_trips(database: Any, keep_addresses: None) -> None:
    await record(
        ctx_actor=SYSTEM, organization_id=None, action="x.v6", via="rest", record_id=None, inputs={},
        outcome="succeeded", client_address="2001:db8::1",
    )
    [entry] = await entries("x.v6")
    assert entry.client_address == "2001:db8::1"


async def test_the_default_keeps_the_network_only(database: Any) -> None:
    await record(
        ctx_actor=SYSTEM, organization_id=None, action="x.net", via="rest", record_id=None, inputs={},
        outcome="succeeded", client_address=ADDRESS,
    )
    [entry] = await entries("x.net")
    assert entry.client_address == "198.51.100.0"
