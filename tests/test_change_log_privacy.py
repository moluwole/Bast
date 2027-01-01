"""The change log follows the app's personal-data policy (17tnw2bvnj4): the listed keys in `changes` and in
`record_event`'s `metadata` are removed, masked or hashed after the diff, and the caller's address and User-Agent are
kept as `AUDIT_CLIENT_ADDRESS` and `AUDIT_USER_AGENT` say."""

import os
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

import bast
from bast import Bast, Settings
from bast._context import Actor, context, system
from bast._redaction import REDACTED
from bast.change_log import ChangeEntry, record_event
from bast.database import engine as bast_db
from bast.models import registry
from tests.support.rate_limits import SECRET

FEATURES = ("database", "audit")
SYSTEM = system("test")
USER = Actor(type="user", id="7")

type Build = Callable[..., Any]


class Models:
    contact: Any = None


def define() -> None:
    class Contact(bast.ChangeLogged):
        email: str
        phone: str = ""
        label: str = ""

        class Meta:
            global_model = True

    Models.contact = Contact


@pytest.fixture
async def build(tmp_path: Path, fresh_process: None) -> AsyncIterator[Build]:
    define()

    @asynccontextmanager
    async def make(audit_redaction: Any = None, **settings: Any) -> AsyncGenerator[Bast]:
        url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/privacy.db"
        app = Bast(features=FEATURES, settings=Settings(database_url=url, app_key=SECRET, **settings), audit_redaction=audit_redaction)
        async with app.database.engine.begin() as conn:
            await conn.run_sync(registry.metadata.create_all)
        try:
            yield app
        finally:
            async with app.database.engine.begin() as conn:
                await conn.run_sync(registry.metadata.drop_all)
            await app.database.engine.dispose()
            bast_db.reset()

    yield make


async def _entries() -> list[ChangeEntry]:
    async with context(actor=SYSTEM, org=None):
        return list(await ChangeEntry.query().order_by("id").get())


async def _contact(**values: Any) -> Any:
    async with context(actor=USER, org=None):
        contact = Models.contact(**{"email": "ada@example.com", "phone": "5551234567", **values})
        await contact.save()
        return contact


async def test_a_created_row_keeps_the_email_masked(build: Build) -> None:
    async with build():
        await _contact()
        [entry] = await _entries()
    assert entry.changes["after"]["email"] == "a***@example.com"
    assert entry.changes["after"]["phone"] == "5551234567"  # not a default key


async def test_an_email_change_is_still_recorded(build: Build) -> None:
    async with build():
        contact = await _contact()
        async with context(actor=USER, org=None):
            contact.email = "ada@example.org"
            await contact.save()
        _, updated = await _entries()
    assert updated.action == "updated"
    assert updated.changes == {"before": {"email": "a***@example.com"}, "after": {"email": "a***@example.org"}}


async def test_hash_shows_two_digests_for_a_change(build: Build) -> None:
    async with build(audit_redaction={"phone": "hash"}):
        contact = await _contact()
        async with context(actor=USER, org=None):
            contact.phone = "5559999999"
            await contact.save()
        created, updated = await _entries()
    assert created.changes["after"]["email"] == "ada@example.com"  # the app's mapping replaced the default
    before, after = updated.changes["before"]["phone"], updated.changes["after"]["phone"]
    assert before.startswith("hmac:") and after.startswith("hmac:") and before != after
    assert created.changes["after"]["phone"] == before


async def test_record_event_metadata_and_values_follow_the_policy(build: Build) -> None:
    async with build(audit_redaction={"email": "mask", "name": "remove"}):
        async with context(actor=USER, org=None):
            await record_event(
                "invite.sent",
                before={"name": "Ada"},
                after={"name": "Ada L"},
                metadata={"to": [{"email": "bo@example.com", "name": "Bo"}], "token": "t"},
            )
        [entry] = await _entries()
    assert entry.changes == {"before": {"name": REDACTED}, "after": {"name": REDACTED}}
    assert entry.metadata == {"to": [{"email": "b***@example.com", "name": REDACTED}], "token": REDACTED}


async def test_the_address_is_truncated_and_the_user_agent_kept_by_default(build: Build) -> None:
    async with build():
        async with context(actor=USER, org=None) as ctx:
            ctx.client_address, ctx.user_agent = "203.0.113.9", "curl/8"
            await record_event("x.done")
        [entry] = await _entries()
    assert (entry.client_address, entry.user_agent) == ("203.0.113.0", "curl/8")


async def test_keep_and_drop(build: Build) -> None:
    async with build(audit_client_address="keep", audit_user_agent="drop"):
        async with context(actor=USER, org=None) as ctx:
            ctx.client_address, ctx.user_agent = "203.0.113.9", "curl/8"
            await record_event("x.done")
        [entry] = await _entries()
    assert (entry.client_address, entry.user_agent) == ("203.0.113.9", None)


async def test_an_empty_mapping_keeps_values(build: Build) -> None:
    async with build(audit_redaction={}):
        await _contact()
        [entry] = await _entries()
    assert entry.changes["after"]["email"] == "ada@example.com"
