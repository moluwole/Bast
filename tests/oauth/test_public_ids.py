"""The consent and connection actions with public ids on: no primary key goes out, and none is accepted."""

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from bast._context import context
from bast.oauth import OAuthConnection, OAuthRequest
from bast.oauth.material import new_request_key
from tests.conftest import ALL_FEATURES
from tests.support.oauth import APP_URL, CHATGPT, CONSENT_URL, connect
from tests.support.public_ids import SYSTEM, Member, make_member, public_shop, uid


@pytest.fixture
async def http(tmp_path: Path, fresh_process: None) -> AsyncIterator[httpx.AsyncClient]:
    features = (*ALL_FEATURES, "mcp", "oauth")
    async with public_shop(tmp_path, features, oauth_consent_url=CONSENT_URL, app_url=APP_URL) as app:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=APP_URL) as client:
            yield client


async def _pending() -> str:
    key = new_request_key()
    async with context(actor=SYSTEM, org=None):
        await OAuthRequest(
            key=key,
            client_id=CHATGPT,
            client_name="ChatGPT",
            redirect_uri="https://chatgpt.com/cb",
            state=None,
            code_challenge="E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
            expires_at=datetime.now(UTC) + timedelta(minutes=10),
        ).save()
    return key


def _signed_in(member: Member) -> dict[str, str]:
    return {"Authorization": member.headers["Authorization"]}


async def test_the_organization_is_chosen_by_its_public_id(http: httpx.AsyncClient) -> None:
    ada, bo = await make_member("ada@x.io"), await make_member("bo@x.io")
    key = await _pending()
    read = await http.post("/api/oauth/requests/read", json={"request": key}, headers=_signed_in(ada))
    assert read.status_code == 200, read.text
    assert read.json()["organizations"] == [{"id": ada.org_uid, "name": "ada@x.io"}]

    async def approve(organization: object) -> httpx.Response:
        body = {"request": key, "organization_id": organization}
        return await http.post("/api/oauth/requests/approve", json=body, headers=_signed_in(ada))

    assert (await approve(ada.org.id)).status_code == 422
    assert (await approve(bo.org_uid)).json()["error"]["code"] == "organization_not_found"
    assert (await approve(ada.org_uid)).status_code == 200
    async with context(actor=SYSTEM, org=None):
        row = await OAuthRequest.where(key=key).first()
    assert row is not None and getattr(row, "organization_id") == ada.org.id


async def test_connections_go_by_their_public_ids(http: httpx.AsyncClient) -> None:
    ada = await make_member("ada@x.io")
    connected = await connect(ada.user.id, ada.org.id)
    async with context(actor=SYSTEM, org=None):
        shown_as = uid(await OAuthConnection.find_or_fail(connected.connection_id))
    listed = await http.post("/api/oauth/connections/list", json={}, headers=ada.headers)
    assert listed.status_code == 200, listed.text
    assert [(c["id"], c["organization_id"]) for c in listed.json()] == [(shown_as, ada.org_uid)]

    async def disconnect(connection: object) -> httpx.Response:
        return await http.post("/api/oauth/connections/disconnect", json={"id": connection}, headers=ada.headers)

    assert (await disconnect(connected.connection_id)).status_code == 422
    unknown = await disconnect("0199f0a0-0000-7000-8000-000000000000")
    assert (unknown.status_code, unknown.json()["error"]["message"]) == (404, "Connection not found")
    assert (await disconnect(shown_as)).json() == {"ok": True}
