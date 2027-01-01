"""Organizations with public ids: the organization header and an action's organization argument name the
organization by its public id, an integer is refused, and the action still gets the primary key."""

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, Final

import pytest

from bast import Action, Context
from bast.auth import access_subject, issue_access_token
from bast.testing import TestClient
from bast.testing.result import Result, Via
from tests.support.public_ids import public_shop

APP: Final = "tests.apps.org_argument_app"
FEATURES: Final = ("database", "auth", "organizations", "audit", "mcp", "realtime")
DOORS: Final[tuple[Via, ...]] = ("rest", "graphql", "tool", "websocket", "internal")
UNKNOWN: Final = "00000000-0000-4000-8000-000000000000"


def _define_probe() -> None:
    """An action registered inside the test's snapshot, served by the app built after it."""

    class ProbeArgument(Action):
        """Whether `handle` got the organization's primary key."""

        organization_argument = "organization_id"
        policy = "authenticated"
        mutates = False
        tool = True

        async def handle(self, ctx: Context, organization_id: int) -> dict[str, bool]:
            return {"primary_key": type(organization_id) is int and organization_id == ctx.organization_id}

    del ProbeArgument


@pytest.fixture
async def client(tmp_path: Path, fresh_process: None) -> AsyncIterator[TestClient]:
    _define_probe()
    async with (
        public_shop(tmp_path, FEATURES, module=APP, realtime_broker="memory", rate_limit_store="memory") as app,
        TestClient(app) as running,
    ):
        yield running


def bearer(client: TestClient, user: Any) -> TestClient:
    """A view sending only `user`'s access token: no organization header."""
    return client.with_headers({"Authorization": f"Bearer {issue_access_token(access_subject(user))}"})


def refusal(result: Result) -> tuple[str | None, str | None, Any]:
    assert result.error is not None, result
    return result.error, result.message, result.details


async def _world(client: TestClient) -> tuple[Any, Any, Any]:
    mine = await client.orgs.create("Mine")
    theirs = await client.orgs.create("Theirs")
    ada = await client.users.create(email="ada@example.test", org=mine, role="owner")
    return mine, theirs, ada


@pytest.mark.parametrize("via", DOORS)
async def test_the_argument_takes_the_public_id_and_the_action_gets_the_key(client: TestClient, via: Via) -> None:
    mine, _, ada = await _world(client)
    ada_view = bearer(client, ada)
    added = await ada_view.call("add_note", {"organization_id": str(mine.uid), "text": "hi"}, via=via)
    assert added.ok()["text"] == "hi"
    probed = await ada_view.call("probe_argument", {"organization_id": str(mine.uid)}, via=via)
    assert probed.ok() == {"primary_key": True}


@pytest.mark.parametrize("via", DOORS)
async def test_an_integer_argument_is_refused(client: TestClient, via: Via) -> None:
    mine, _, ada = await _world(client)
    result = await bearer(client, ada).call("list_notes", {"organization_id": mine.id}, via=via)
    assert result.error in ("invalid_input", "validation_error")


@pytest.mark.parametrize("via", DOORS)
async def test_another_and_an_unknown_organization_get_the_same_not_found(client: TestClient, via: Via) -> None:
    _, theirs, ada = await _world(client)
    ada_view = bearer(client, ada)
    foreign = await ada_view.call("list_notes", {"organization_id": str(theirs.uid)}, via=via)
    unknown = await ada_view.call("list_notes", {"organization_id": UNKNOWN}, via=via)
    assert refusal(foreign) == refusal(unknown)
    assert refusal(foreign)[0] == "organization_not_found"


async def test_the_header_takes_the_public_id_only(client: TestClient) -> None:
    mine, theirs, ada = await _world(client)
    token = {"Authorization": f"Bearer {issue_access_token(access_subject(ada))}"}
    by_public = await client.with_headers({**token, "X-Organization": str(mine.uid)}).call("header_notes", via="rest")
    assert by_public.ok()["notes"] == []
    by_integer = await client.with_headers({**token, "X-Organization": str(mine.id)}).rest.post("/api/header-notes", json={})
    assert by_integer.status_code == 422
    assert by_integer.json()["error"]["details"] == {"X-Organization": [{"code": "not_an_organization_id", "message": "Must be an organization id"}]}
    foreign = await client.with_headers({**token, "X-Organization": str(theirs.uid)}).rest.post("/api/header-notes", json={})
    unknown = await client.with_headers({**token, "X-Organization": UNKNOWN}).rest.post("/api/header-notes", json={})
    assert foreign.status_code == unknown.status_code == 403
    assert foreign.json() == unknown.json()


async def test_a_header_naming_another_organization_than_the_argument_is_refused(client: TestClient) -> None:
    mine, theirs, ada = await _world(client)
    view = client.with_headers({"Authorization": f"Bearer {issue_access_token(access_subject(ada))}", "X-Organization": str(theirs.uid)})
    result = await view.call("list_notes", {"organization_id": str(mine.uid)}, via="rest")
    assert result.error == "validation_error"
    same = client.with_headers({"Authorization": f"Bearer {issue_access_token(access_subject(ada))}", "X-Organization": str(mine.uid).upper()})
    assert (await same.call("list_notes", {"organization_id": str(mine.uid)}, via="rest")).ok()["notes"] == []
