"""A new password holding a control character is refused the same on every door (17tnw2bv697): a
`validation_error` with the one entry `password_invalid_character` under the password's field, and nothing written.
A lone surrogate never reaches the check from a network door, and each keeps its answer from before: REST, MCP and the
realtime door refuse the body as not valid JSON; GraphQL refuses an escape in the query as a syntax error, and a
variable holding one as input Pydantic cannot read as text (`string_unicode`). Nothing is written. The app is tests/apps/password_doors.py."""

import json
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from bast import Bast
from bast._context import context, system
from bast.auth import User
from bast.database import engine as bast_db
from bast.mcp import PATH as MCP_PATH
from bast.settings import Settings
from bast.testing import TestClient
from bast.testing.database import create_tables, drop_tables, test_database_url
from bast.testing.doors import MCP_HEADERS
from bast.testing.result import Via
from tests.auth.test_auth_actions import outbox, token_in

APP = "tests.apps.password_doors"
FEATURES = ("database", "auth", "organizations", "mail", "mcp", "realtime")
DOORS: tuple[Via, ...] = ("rest", "graphql", "tool", "websocket", "internal")
REGISTER_DOORS: tuple[Via, ...] = ("rest", "graphql", "websocket", "internal")
INVALID_CHARACTER = {"code": "password_invalid_character", "message": "Must not contain control characters"}
NUL = "correct horse\x00battery staple"
SURROGATE_JSON = '"correct horse\\ud800battery staple"'  # a JSON escape: the text itself is plain ASCII
SEED = system("seed")


async def _running(tmp_path: Path, settings: Settings, features: tuple[str, ...]) -> AsyncIterator[TestClient]:
    sys.modules.pop(APP, None)
    configured = settings.model_copy(
        update={"database_url": test_database_url(tmp_path), "realtime_broker": "memory", "queue_driver": "memory"}
    )
    app = Bast(modules=[APP], features=features, settings=configured)
    engine = app.database.engine
    try:
        await create_tables(engine)
        async with TestClient(app) as running:
            yield running
    finally:
        try:
            await drop_tables(engine)
        finally:
            await engine.dispose()
            bast_db.reset()


@pytest.fixture
async def client(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[TestClient]:
    async for running in _running(tmp_path, settings, FEATURES):
        yield running


@pytest.fixture
async def solo(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[TestClient]:
    """The app without `organizations`: `register` is `RegisterWithoutOrganizations`."""
    async for running in _running(tmp_path, settings, tuple(f for f in FEATURES if f != "organizations")):
        yield running


async def users() -> list[str]:
    async with context(actor=SEED, org=None):
        return [user.email for user in await User.with_deleted().get()]


def _register(password: str) -> dict[str, Any]:
    return {"email": "ada@example.com", "password": password, "name": "Ada", "organization_name": "Acme"}


@pytest.mark.parametrize("via", REGISTER_DOORS)
async def test_register_refuses_a_control_character_on_every_door(client: TestClient, via: Via) -> None:
    result = await client.anonymous().call("register", _register(NUL), via=via)
    assert result.error == "validation_error", (via, result.error, result.message)
    assert result.details == {"password": [INVALID_CHARACTER]}
    assert await users() == []


@pytest.mark.parametrize("via", REGISTER_DOORS)
async def test_register_without_organizations_refuses_a_control_character_on_every_door(solo: TestClient, via: Via) -> None:
    result = await solo.anonymous().call("register_without_organizations", {"email": "ada@example.com", "password": NUL, "name": "Ada"}, via=via)
    assert result.error == "validation_error", (via, result.error, result.message)
    assert result.details == {"password": [INVALID_CHARACTER]}
    assert await users() == []


@pytest.mark.parametrize("via", REGISTER_DOORS)
async def test_reset_refuses_a_control_character_on_every_door_and_leaves_the_token_usable(client: TestClient, via: Via) -> None:
    (await client.anonymous().call("register", _register("correct horse battery staple"), via="internal")).ok()
    (await client.anonymous().call("request_password_reset", {"email": "ada@example.com"}, via="internal")).ok()
    token = token_in(outbox()[-1].text or "")
    result = await client.anonymous().call("reset_password", {"token": token, "password": NUL}, via=via)
    assert result.error == "validation_error", (via, result.error, result.message)
    assert result.details == {"password": [INVALID_CHARACTER]}
    assert (await client.anonymous().call("reset_password", {"token": token, "password": "an entirely new passphrase"}, via=via)).ok() == {"ok": True}


@pytest.mark.parametrize("via", DOORS)
async def test_an_apps_own_check_refuses_a_control_character_on_every_door(client: TestClient, via: Via) -> None:
    result = await client.anonymous().call("set_passphrase", {"passphrase": NUL}, via=via)
    assert result.error == "validation_error", (via, result.error, result.message)
    assert result.details == {"passphrase": [INVALID_CHARACTER]}
    assert NUL not in json.dumps([result.message, result.details])


@pytest.mark.parametrize("via", DOORS)
async def test_a_clean_passphrase_passes_on_every_door(client: TestClient, via: Via) -> None:
    assert (await client.anonymous().call("set_passphrase", {"passphrase": "correct horse battery staple"}, via=via)).ok() == {"ok": True}


# --- a lone surrogate, sent as raw bytes: refused by each door's parser, as before ------------------------------


def _register_body(password_json: str) -> bytes:
    return (
        '{"email": "ada@example.com", "password": ' + password_json + ', "name": "Ada", "organization_name": "Acme"}'
    ).encode()


async def test_rest_refuses_a_lone_surrogate_as_not_json(client: TestClient) -> None:
    response = await client.rest.post("/api/auth/register", content=_register_body(SURROGATE_JSON), headers={"Content-Type": "application/json"})
    assert response.status_code == 422, response.text
    assert response.json()["error"] == {"code": "validation_error", "message": "The request body is not valid JSON", "details": None}
    assert await users() == []


async def test_graphql_refuses_a_lone_surrogate_in_its_variables_as_unreadable_text(client: TestClient) -> None:
    query = "mutation ($p: String!) { register(email: \\\"ada@example.com\\\", password: $p, name: \\\"Ada\\\", organizationName: \\\"Acme\\\") { accessToken } }"
    body = ('{"query": "' + query + '", "variables": {"p": ' + SURROGATE_JSON + "}}").encode()
    response = await client.rest.post("/graphql", content=body, headers={"Content-Type": "application/json"})
    extensions = response.json()["errors"][0]["extensions"]
    assert extensions["code"] == "validation_error", response.text
    assert [entry["code"] for entry in extensions["details"]["password"]] == ["string_unicode"]
    assert await users() == []


async def test_graphql_refuses_a_lone_surrogate_escape_in_the_query(client: TestClient) -> None:
    document = (
        'mutation { register(email: "ada@example.com", password: "correct horse\\ud800battery staple", name: "Ada",'
        ' organizationName: "Acme") { accessToken } }'
    )
    response = await client.rest.post("/graphql", content=json.dumps({"query": document}).encode(), headers={"Content-Type": "application/json"})
    errors = response.json()["errors"]
    assert response.status_code == 200 and errors[0]["extensions"]["code"] == "bad_request", response.text
    assert errors[0]["message"].startswith("Syntax Error: Invalid Unicode escape sequence")
    assert await users() == []


async def test_the_mcp_door_refuses_a_lone_surrogate_as_not_json(client: TestClient) -> None:
    body = (
        '{"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "set_passphrase", "arguments":'
        ' {"passphrase": ' + SURROGATE_JSON + "}}}"
    ).encode()
    response = await client.rest.post(MCP_PATH, content=body, headers=MCP_HEADERS)
    answer = response.json()
    assert answer["error"]["code"] == -32700, answer  # JSON-RPC's parse error
    assert "result" not in answer


async def test_the_realtime_door_refuses_a_lone_surrogate_as_not_json(client: TestClient) -> None:
    async with client.anonymous().websocket(authenticate=False) as socket:
        await socket.send_json({"type": "auth"})
        assert (await socket.receive_json())["type"] == "ready"
        await socket.send_text('{"type": "call", "id": "1", "action": "register", "input": ' + _register_body(SURROGATE_JSON).decode() + "}")
        answer = await socket.receive_json()
    assert answer["type"] == "error", answer
    assert (answer["error"]["code"], answer["error"]["message"]) == ("bad_request", "The message is not valid JSON")
    assert await users() == []
