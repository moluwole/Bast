"""The `oauth` feature's discovery documents: protected-resource (RFC 9728) and authorization-server (RFC 8414)."""

from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from bast import Bast
from bast.oauth import RESOURCE_METADATA_PATH, SERVER_METADATA_PATH
from bast.oauth.metadata import challenge, resource_metadata, server_metadata
from tests.support.oauth import APP_URL, built, oauth_app

RESOURCE_DOCUMENT = {
    "resource": f"{APP_URL}/mcp",
    "authorization_servers": [APP_URL],
    "bearer_methods_supported": ["header"],
}
SERVER_DOCUMENT = {
    "issuer": APP_URL,
    "authorization_endpoint": f"{APP_URL}/oauth/authorize",
    "token_endpoint": f"{APP_URL}/oauth/token",
    "response_types_supported": ["code"],
    "grant_types_supported": ["authorization_code", "refresh_token"],
    "code_challenge_methods_supported": ["S256"],
    "token_endpoint_auth_methods_supported": ["none"],
    "client_id_metadata_document_supported": True,
    "authorization_response_iss_parameter_supported": True,
}


@pytest.fixture
async def app(tmp_path: Path, fresh_process: None) -> AsyncIterator[Bast]:
    async for ready in built(oauth_app(tmp_path)):
        yield ready


def _client(app: Bast) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=APP_URL, follow_redirects=False)


@pytest.mark.parametrize("path", [RESOURCE_METADATA_PATH, "/.well-known/oauth-protected-resource"])
async def test_resource_metadata(app: Bast, path: str) -> None:
    assert RESOURCE_METADATA_PATH == "/.well-known/oauth-protected-resource/mcp"
    async with _client(app) as client:
        response = await client.get(path)
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/json"
    assert response.json() == RESOURCE_DOCUMENT
    assert resource_metadata(app.settings) == RESOURCE_DOCUMENT


async def test_server_metadata(app: Bast) -> None:
    async with _client(app) as client:
        response = await client.get(SERVER_METADATA_PATH)
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/json"
    assert response.json() == SERVER_DOCUMENT
    assert server_metadata(app.settings) == SERVER_DOCUMENT


async def test_metadata_is_cacheable_for_an_hour_without_cookies(app: Bast) -> None:
    async with _client(app) as client:
        for path in (RESOURCE_METADATA_PATH, "/.well-known/oauth-protected-resource", SERVER_METADATA_PATH):
            response = await client.get(path)
            assert response.headers["cache-control"] == "public, max-age=3600"
            assert "set-cookie" not in response.headers


async def test_metadata_refuses_post(app: Bast) -> None:
    async with _client(app) as client:
        response = await client.post(SERVER_METADATA_PATH)
    assert response.status_code == 405


async def test_challenge(app: Bast) -> None:
    assert challenge(app.settings) == f'Bearer resource_metadata="{APP_URL}/.well-known/oauth-protected-resource/mcp"'
