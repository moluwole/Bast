"""Every audit entry Bast builds follows the app's personal-data policy (17tnw2bvnj4): one builder,
`bast.hooks.audit_record`, applies secrets, then the app's keys, then the address policy, before any sink."""

import os
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest

from bast import Action, Bast, Context, RateLimit, Settings
from bast._context import ANONYMOUS, context, system
from bast._redaction import REDACTED, AuditPrivacy
from bast.audit import AuditEntry, record
from bast.database import engine as bast_db
from bast.hooks import AuditRecord, audit_record, get_hooks
from bast.models import registry
from bast.testing.lifespan import running
from tests.support.rate_limits import PROXY, SECRET

ADDRESS = "198.51.100.7"
NETWORK = "198.51.100.0"
FEATURES = ("database", "auth", "audit", "rate_limits")
PASSWORD = "correct horse battery staple"
SYSTEM = system("test")
HEADERS = {"X-Forwarded-For": ADDRESS}

type Build = Callable[..., Any]


class ListSink:
    def __init__(self) -> None:
        self.entries: list[AuditRecord] = []

    async def record(self, entry: AuditRecord) -> None:
        self.entries.append(entry)


def define() -> None:
    class ApContact(Action):
        """Take personal data."""

        policy = "public"
        path = "/ap/contact"

        async def handle(self, ctx: Context, email: str, phone: str, note: str) -> dict[str, Any]:
            return {}

    class ApLimited(Action):
        """Once a minute per address."""

        policy = "public"
        path = "/ap/limited"
        rate_limits = (RateLimit("1/minute", by="ip"),)

        async def handle(self, ctx: Context) -> dict[str, Any]:
            return {}

    class ApAuthed(Action):
        """Needs a signed-in caller."""

        policy = "authenticated"
        path = "/ap/authed"

        async def handle(self, ctx: Context) -> dict[str, Any]:
            return {}

    del ApContact, ApLimited, ApAuthed


@pytest.fixture
async def build(tmp_path: Path, fresh_process: None) -> AsyncIterator[Build]:
    define()

    @asynccontextmanager
    async def make(audit_redaction: Any = None, **settings: Any) -> AsyncGenerator[tuple[Bast, httpx.AsyncClient]]:
        url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/audit_privacy.db"
        options: dict[str, Any] = {
            "database_url": url, "app_key": SECRET, "rate_limit_store": "memory", "register_organization": "off",
            "trusted_proxies": PROXY, **settings,
        }
        app = Bast(features=FEATURES, settings=Settings(**options), audit_redaction=audit_redaction)
        async with app.database.engine.begin() as conn:
            await conn.run_sync(registry.metadata.create_all)
        transport = httpx.ASGITransport(app=app, client=(PROXY, 50000))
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
        return await AuditEntry.where(action=action).order_by("id").get()


async def test_a_register_entry_masks_the_email(build: Build) -> None:
    async with build() as (_, client):
        body = {"email": "ada@example.com", "password": PASSWORD, "name": "Ada"}
        assert (await client.post("/api/auth/register", json=body, headers=HEADERS)).status_code in (200, 201)
        async with context(actor=SYSTEM, org=None):
            [entry] = [e for e in await AuditEntry.query().get() if e.action.startswith("register")]
    assert entry.inputs["email"] == "a***@example.com"
    assert entry.inputs["password"] == REDACTED
    assert entry.inputs["name"] == "Ada"  # not a default key


async def test_a_failed_login_entry_masks_the_email(build: Build) -> None:
    async with build() as (_, client):
        response = await client.post("/api/auth/login", json={"email": "bo@example.com", "password": "wrong-password"}, headers=HEADERS)
        assert response.status_code == 401
        [entry] = await entries("login")
    assert (entry.outcome, entry.inputs["email"]) == ("failed", "b***@example.com")


async def test_the_app_keys_and_modes_apply(build: Build) -> None:
    async with build(audit_redaction={"email": "remove", "phone": "hash"}) as (_, client):
        body = {"email": "ada@example.com", "phone": "5551234567", "note": "hi"}
        assert (await client.post("/api/ap/contact", json=body, headers=HEADERS)).status_code == 200
        [entry] = await entries("ap_contact")
    assert entry.inputs["email"] == REDACTED
    assert entry.inputs["phone"].startswith("hmac:") and "5551234567" not in entry.inputs["phone"]
    assert entry.inputs["note"] == "hi"


async def test_an_empty_mapping_keeps_todays_inputs(build: Build) -> None:
    async with build(audit_redaction={}) as (_, client):
        body = {"email": "ada@example.com", "phone": "5551234567", "note": "hi"}
        assert (await client.post("/api/ap/contact", json=body, headers=HEADERS)).status_code == 200
        [entry] = await entries("ap_contact")
    assert entry.inputs == body


async def test_the_client_address_is_truncated_by_default(build: Build) -> None:
    async with build() as (_, client):
        assert (await client.post("/api/ap/contact", json={"email": "a@b.co", "phone": "1", "note": ""}, headers=HEADERS)).status_code == 200
        [entry] = await entries("ap_contact")
    assert entry.client_address == NETWORK


async def test_keep_stores_the_whole_address(build: Build) -> None:
    async with build(audit_client_address="keep") as (_, client):
        await client.post("/api/ap/contact", json={"email": "a@b.co", "phone": "1", "note": ""}, headers=HEADERS)
        [entry] = await entries("ap_contact")
    assert entry.client_address == ADDRESS


async def test_drop_stores_no_address(build: Build) -> None:
    async with build(audit_client_address="drop") as (_, client):
        await client.post("/api/ap/contact", json={"email": "a@b.co", "phone": "1", "note": ""}, headers=HEADERS)
        [entry] = await entries("ap_contact")
    assert entry.client_address is None


async def test_rate_limit_and_caller_refusal_entries_follow_the_policy(build: Build) -> None:
    async with build() as (_, client):
        assert (await client.post("/api/ap/limited", headers=HEADERS)).status_code == 200
        assert (await client.post("/api/ap/limited", headers=HEADERS)).status_code == 429
        refused = await client.post("/api/ap/authed", headers={**HEADERS, "Authorization": "Bearer nonsense"})
        assert refused.status_code == 401
        [limited] = [e for e in await entries("ap_limited") if e.error == "RateLimited"]
        [caller] = await entries("ap_authed")
    assert (limited.client_address, caller.client_address) == (NETWORK, NETWORK)


async def test_the_rate_limit_counts_the_whole_address_while_entries_keep_the_network(build: Build) -> None:
    # Truncation is for what the log stores: two clients in one /24 still count apart.
    async with build() as (_, client):
        for address in ("198.51.100.7", "198.51.100.8"):
            assert (await client.post("/api/ap/limited", headers={"X-Forwarded-For": address})).status_code == 200
        stored = {e.client_address for e in await entries("ap_limited")}
    assert stored == {NETWORK}


async def test_a_sink_set_after_the_app_is_built_gets_the_applied_entry(build: Build) -> None:
    async with build() as (_, client):
        sink = ListSink()
        get_hooks().audit = sink
        body = {"email": "ada@example.com", "phone": "5551234567", "note": "hi"}
        assert (await client.post("/api/ap/contact", json=body, headers=HEADERS)).status_code == 200
    [entry] = sink.entries
    assert (entry.inputs["email"], entry.client_address) == ("a***@example.com", NETWORK)


def test_the_public_builder_applies_the_installed_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_hooks(), "audit_privacy", AuditPrivacy(keys={"phone": "mask"}))
    entry = audit_record(
        actor=ANONYMOUS, organization_id=None, action="mine", via="internal", outcome="succeeded",
        inputs={"phone": "5551234567", "password": "x", "email": "ada@example.com"}, client_address="203.0.113.9",
    )
    assert entry.inputs == {"phone": "***67", "password": REDACTED, "email": "ada@example.com"}
    assert entry.client_address == "203.0.113.0"
    assert (entry.action, entry.via, entry.outcome, entry.record_id, entry.error) == ("mine", "internal", "succeeded", None, None)


def test_the_builder_defaults_to_no_inputs() -> None:
    entry = audit_record(actor=ANONYMOUS, organization_id=None, action="mine", via="internal", outcome="failed", error="Boom")
    assert (dict(entry.inputs), entry.client_address, entry.error) == ({}, None, "Boom")


async def test_internal_record_applies_the_policy(database: Any) -> None:
    await record(
        ctx_actor=SYSTEM, organization_id=None, action="x.record", via="internal", record_id=None,
        inputs={"email": "ada@example.com"}, outcome="succeeded", client_address="203.0.113.9",
    )
    [entry] = await entries("x.record")
    assert (entry.inputs, entry.client_address) == ({"email": "a***@example.com"}, "203.0.113.0")
