"""Looking an invitation up through the doors (17tnw2bwpbn): REST, GraphQL and the WebSocket serve it to a caller with
no account, MCP does not, and the token is in no URL, log line, audit entry or error event."""

import logging
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

from bast import Bast, Context
from bast._context import context, system
from bast.actions import ExtraInput, _registry_snapshot  # pyright: ignore[reportPrivateUsage]
from bast.audit import AuditEntry
from bast.auth import new_opaque_token
from bast.auth.actions import utcnow
from bast.database import engine as bast_db
from bast.organizations import Invitation, LookupInvitation, Organization
from bast.testing import TestClient, Via
from bast.testing.database import create_tables, drop_tables, test_database_url
from tests.support.error_reports import Events, reported, reporting_settings
from tests.support.log_output import log_output

SYSTEM = system("test")
FEATURES = ("database", "auth", "audit", "organizations", "mail", "mcp", "realtime")
PATH = "/api/auth/invitations/lookup"
EMAIL = "clara@example.com"
QUERY = "query ($token: String!) { lookupInvitation(token: $token) { email } }"
DOORS: tuple[Via, ...] = ("rest", "graphql", "websocket")

pytestmark = pytest.mark.usefixtures("fresh_process")


@pytest.fixture(autouse=True)
def _own_registry() -> Iterator[None]:
    with _registry_snapshot():
        yield


@asynccontextmanager
async def _serving(tmp_path: Path) -> AsyncIterator[tuple[TestClient, Events]]:
    with reported() as events:
        settings = reporting_settings(
            database_url=test_database_url(tmp_path),
            app_key=SecretStr("lookup-doors-secret-key-at-least-32-bytes"),
            realtime_broker="memory",
            rate_limit_store="memory",
            mail_mailer="memory",
        )
        app = Bast(modules=[], features=FEATURES, settings=settings)
        try:
            await create_tables(app.database.engine)
            async with TestClient(app) as client:
                yield client.anonymous(), events
        finally:
            try:
                await drop_tables(app.database.engine)
            finally:
                await app.database.engine.dispose()
                bast_db.reset()


async def _token(**values: Any) -> str:
    from datetime import timedelta

    plaintext, token_hash = new_opaque_token()
    async with context(actor=SYSTEM, org=None):
        org = Organization(name="Acme", slug="acme")
        await org.save()
        given: dict[str, Any] = {"expires_at": utcnow() + timedelta(days=1), **values}
        await Invitation(organization_id=org.id, email=EMAIL, role="clerk", token_hash=token_hash, **given).save()
    return plaintext


@pytest.mark.parametrize("via", DOORS)
async def test_each_door_answers_a_caller_with_no_account(tmp_path: Path, via: Via) -> None:
    async with _serving(tmp_path) as (client, _):
        token = await _token()
        found = (await client.call("lookup_invitation", {"token": token}, via=via)).ok()
        assert set(found) == {"organization", "email", "role", "expires_at", "has_account", "details"}
        assert (found["organization"], found["email"], found["role"]) == ("Acme", EMAIL, "clerk")
        assert (found["has_account"], found["details"]) == (False, {})
        assert isinstance(found["expires_at"], str)

        refused = await client.call("lookup_invitation", {"token": "nothing"}, via=via)
        refused.assert_error("validation_error")
        assert refused.details == {"token": [{"code": "invalid_or_expired", "message": "Invalid or expired"}]}


async def test_it_is_not_an_mcp_tool(tmp_path: Path) -> None:
    async with _serving(tmp_path) as (client, _):
        with pytest.raises(LookupError):
            await client.call("lookup_invitation", {"token": "x"}, via="tool")


async def test_the_token_is_never_taken_from_a_url(tmp_path: Path) -> None:
    async with _serving(tmp_path) as (client, _):
        token = await _token()
        assert (await client.rest.get(PATH, params={"token": token})).status_code == 405
        in_query = await client.rest.post(PATH, params={"token": token}, json={})
        assert in_query.status_code == 422 and EMAIL not in in_query.text
        over_get = await client.rest.get(
            "/graphql", params={"query": QUERY, "variables": f'{{"token": "{token}"}}'}
        )
        assert over_get.status_code >= 400 and EMAIL not in over_get.text


@pytest.mark.parametrize("via", DOORS)
@pytest.mark.parametrize("outcome", ["found", "refused", "crashed"])
async def test_the_token_is_recorded_nowhere(tmp_path: Path, via: Via, outcome: str, caplog: pytest.LogCaptureFixture) -> None:
    if outcome == "crashed":

        class CrashingLookup(LookupInvitation, override=True):  # pyright: ignore[reportUnusedClass]
            """Fails with an error no client may see."""

            async def details(
                self, ctx: Context, invitation: Invitation, organization: Organization, extra: ExtraInput
            ) -> dict[str, Any]:
                raise RuntimeError("the app's own failure")

    async with _serving(tmp_path) as (client, events):
        token = await _token(**({"accepted_at": utcnow()} if outcome == "refused" else {}))
        with caplog.at_level(logging.DEBUG), log_output() as output:
            answer = await client.call("lookup_invitation", {"token": token}, via=via)
        sent = events.sent()
        async with context(actor=SYSTEM, org=None):
            audited = [entry for entry in await AuditEntry.where().get() if entry.action == "lookup_invitation"]

    assert answer.error == {"found": None, "refused": "validation_error", "crashed": "internal_error"}[outcome]
    assert token not in str(answer)
    assert len(sent) == (1 if outcome == "crashed" else 0)
    everything = output.json.getvalue() + output.text.getvalue() + caplog.text + repr(sent)
    if outcome == "crashed":
        assert "RuntimeError" in everything  # the failure was logged and reported at all
    assert token not in everything
    assert audited == []  # a public read, as the others: reloading a page must not fill the audit log
