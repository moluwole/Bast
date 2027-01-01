"""End to end: the MCP SDK's own OAuth client signs in to the app's MCP door and calls a tool.

Everything runs in process over `httpx2.ASGITransport`. The client's metadata document fetch is stubbed
(`set_fetch`); the "browser" is a second HTTP client that follows the authorization request to the consent
page, signs Ada in and approves, then hands the code back to the SDK. Nothing here is specific to the SDK
on the app's side: it sees discovery, `/oauth/authorize`, the consent actions, `/oauth/token` and the door.
"""

import json
import time
from collections.abc import AsyncIterator, Iterator, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest
from mcp import Client
from mcp.client.auth import OAuthClientProvider
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.auth import AuthorizationCodeResult, OAuthClientInformationFull, OAuthClientMetadata, OAuthToken
from pydantic import AnyUrl

from bast import Bast, Settings
from bast._context import context, system
from bast.mcp import PATH
from bast.oauth import clients
from bast.oauth.clients import set_fetch
from bast.oauth.models import OAuthToken as StoredToken
from tests.support.mcp import body, running
from tests.support.mcp_tokens import World, built, database_url, make_world
from tests.support.oauth import APP_URL, CONSENT_URL, PASSWORD, oauth_shop

CLIENT_ID = "https://client.example/oauth/client.json"
REDIRECT = "https://client.example/callback"
SERVER_URL = APP_URL + PATH


async def _document(url: str) -> tuple[int, Mapping[str, str], bytes]:
    assert url == CLIENT_ID
    document = {"client_id": url, "client_name": "SDK client", "redirect_uris": [REDIRECT]}
    return 200, {"cache-control": "no-store"}, json.dumps(document).encode()


@pytest.fixture(autouse=True)
def documents() -> Iterator[None]:
    clients.clear_cache()
    set_fetch(_document)
    yield
    set_fetch(None)
    clients.clear_cache()


@pytest.fixture
async def shop(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[Bast]:
    async for app in built(oauth_shop(settings, database_url(tmp_path, "oauth-end-to-end"))):
        yield app


@pytest.fixture
async def world(shop: Bast) -> World:
    return await make_world()


class MemoryStorage:
    """The SDK's `TokenStorage`, in memory."""

    def __init__(self) -> None:
        self.tokens: OAuthToken | None = None
        self.client_info: OAuthClientInformationFull | None = None

    async def get_tokens(self) -> OAuthToken | None:
        return self.tokens

    async def set_tokens(self, tokens: OAuthToken) -> None:
        self.tokens = tokens

    async def get_client_info(self) -> OAuthClientInformationFull | None:
        return self.client_info

    async def set_client_info(self, client_info: OAuthClientInformationFull) -> None:
        self.client_info = client_info


class Browser:
    """The person's browser: follows the authorization URL to the consent page, signs Ada in, approves for
    her organization, and keeps the client's redirect (code, state, iss) for the SDK's callback."""

    def __init__(self, app: Bast, organization_id: int) -> None:
        self.app = app
        self.organization_id = organization_id
        self.visits: list[str] = []
        self.landed: dict[str, list[str]] | None = None

    async def redirect(self, authorization_url: str) -> None:
        self.visits.append(authorization_url)
        transport = httpx2.ASGITransport(app=self.app)
        async with httpx2.AsyncClient(transport=transport, base_url=APP_URL) as browser:
            r = await browser.get(authorization_url, follow_redirects=False)
            assert r.status_code == 302, r.text
            consent = r.headers["location"]
            assert consent.startswith(CONSENT_URL + "?"), consent
            key = parse_qs(urlsplit(consent).query)["request"][0]

            signed_in = await browser.post("/api/auth/login", json={"email": "ada@x.io", "password": PASSWORD})
            assert signed_in.status_code == 200, signed_in.text
            headers = {"Authorization": f"Bearer {signed_in.json()['access_token']}"}

            read = await browser.post("/api/oauth/requests/read", json={"request": key}, headers=headers)
            assert read.status_code == 200, read.text
            assert read.json()["client_id"] == CLIENT_ID

            approved = await browser.post(
                "/api/oauth/requests/approve",
                json={"request": key, "organization_id": self.organization_id},
                headers=headers,
            )
            assert approved.status_code == 200, approved.text
            back: str = approved.json()["redirect_to"]
            assert back.startswith(REDIRECT + "?"), back
            self.landed = parse_qs(urlsplit(back).query)

    async def callback(self) -> AuthorizationCodeResult:
        assert self.landed is not None
        landed, self.landed = self.landed, None
        return AuthorizationCodeResult(code=landed["code"][0], state=landed["state"][0], iss=landed["iss"][0])


async def _expire_access_tokens() -> None:
    async with context(actor=system("test"), org=None):
        for row in await StoredToken.where(kind="access").get():
            row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
            await row.save()


async def test_sdk_client_signs_in_and_calls_a_tool(shop: Bast, world: World) -> None:
    browser = Browser(shop, world.org_a)
    storage = MemoryStorage()
    provider = OAuthClientProvider(
        server_url=SERVER_URL,
        client_metadata=OAuthClientMetadata(
            client_name="SDK client",
            redirect_uris=[AnyUrl(REDIRECT)],
            token_endpoint_auth_method="none",
            grant_types=["authorization_code", "refresh_token"],
        ),
        storage=storage,
        redirect_handler=browser.redirect,
        callback_handler=browser.callback,
        client_metadata_url=CLIENT_ID,
    )

    async with running(shop):
        transport = httpx2.ASGITransport(app=shop)
        async with httpx2.AsyncClient(transport=transport, base_url=APP_URL, auth=provider) as http:
            async with Client(streamable_http_client(SERVER_URL, http_client=http)) as client:
                who = body(await client.call_tool("token_who", {}))
                assert who["type"] == "user"
                assert who["id"] == str(world.ada)
                assert who["organization_id"] == world.org_a

                # Signed in once, as the CIMD client (no registration), with the S256 challenge.
                [visit] = browser.visits
                query = parse_qs(urlsplit(visit).query)
                assert query["client_id"] == [CLIENT_ID]
                assert query["code_challenge_method"] == ["S256"]
                assert query["resource"] == [SERVER_URL]
                assert storage.client_info is not None and storage.client_info.client_id == CLIENT_ID
                assert storage.tokens is not None
                first = storage.tokens
                assert first.refresh_token is not None

                # The access token runs out, on the server and (as time passes) for the client too.
                await _expire_access_tokens()
                # The SDK refreshes only before a request, when it believes its token has expired; it never
                # refreshes after a 401. So the token is expired on both sides: the client's clock makes the
                # SDK refresh, and the server-side expiry (the access token no longer accepted) is what is
                # under test.
                provider.context.token_expiry_time = time.time() - 1

                again = body(await client.call_tool("token_who", {}))
                assert again["id"] == str(world.ada)
                assert again["organization_id"] == world.org_a

                # The provider refreshed (a rotated pair), and nobody was sent to the browser again.
                assert len(browser.visits) == 1
                assert storage.tokens is not None
                assert storage.tokens.access_token != first.access_token
                assert storage.tokens.refresh_token not in (None, first.refresh_token)
