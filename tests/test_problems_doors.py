"""A `list[UserError]` in an action's typed result is the same on every door (tests/apps/problem_doors.py).

GraphQL selects the `UserError` type (`retryAfterSeconds`, camelCase, as every GraphQL field); REST, the MCP tool
door (its structured content and its text item) and the realtime WebSocket send the same four fields with the same
values, snake_case. A user error's UPPER_CASE code is never renamed by `ERROR_CODES`, and one built by hand with an
undeclared code is an internal error, never sent.
"""

import json
import sys
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from pathlib import Path
from typing import Any

import graphql
import pytest

from bast import Bast
from bast.database import engine as bast_db
from bast.settings import Settings
from bast.testing import Result, TestClient
from bast.testing.database import create_tables, drop_tables, test_database_url
from bast.testing.result import Via

APP = "tests.apps.problem_doors"
FEATURES = ("database", "mcp", "realtime")
SNAKE_DOORS: tuple[Via, ...] = ("rest", "tool", "websocket")
"""The doors that send a typed result's fields snake_case."""
ALL_DOORS: tuple[Via, ...] = ("graphql", *SNAKE_DOORS)

SELECTION = "name errors { code field message retryAfterSeconds }"

TAKEN = {"code": "NAME_TAKEN", "field": "name", "message": "Taken.", "retry_after_seconds": 30}
BARE = {"code": "NAME_TAKEN", "field": None, "message": "Taken.", "retry_after_seconds": None}
SLOW = {"code": "RATE_LIMITED", "field": None, "message": "Slow down.", "retry_after_seconds": 5}

type AppFactory = Callable[..., AbstractAsyncContextManager[TestClient]]


@pytest.fixture
def problem_doors(tmp_path: Path, settings: Settings, fresh_process: None) -> AppFactory:
    """Build and run the app: `async with problem_doors(error_codes={...}) as client`."""

    @asynccontextmanager
    async def build(*, error_codes: dict[str, str] | None = None) -> AsyncIterator[TestClient]:
        sys.modules.pop(APP, None)
        configured = settings.model_copy(
            update={"database_url": test_database_url(tmp_path), "error_codes": error_codes or {}}
        )
        app = Bast(modules=[APP], features=FEATURES, settings=configured)
        engine = app.database.engine
        try:
            await create_tables(engine)
            async with TestClient(app) as client:
                yield client
        finally:
            try:
                await drop_tables(engine)
            finally:
                await engine.dispose()
                bast_db.reset()

    return build


@pytest.fixture
async def client(problem_doors: AppFactory) -> AsyncIterator[TestClient]:
    async with problem_doors() as running:
        yield running


def camel(error: dict[str, Any]) -> dict[str, Any]:
    """A snake_case user error as GraphQL selects it."""
    return {"code": error["code"], "field": error["field"], "message": error["message"], "retryAfterSeconds": error["retry_after_seconds"]}


async def graphql_create(client: TestClient, name: str) -> dict[str, Any]:
    """`createThing(name:)` over GraphQL, selecting every field of its errors; the field's value."""
    body = await client.graphql(f"mutation($name: String!) {{ createThing(name: $name) {{ {SELECTION} }} }}", {"name": name})
    assert "errors" not in body, body
    return body["data"]["createThing"]


def structured(result: Result) -> Any:
    """The MCP tool door's structured content for `result` (beside its text item, which `result.data` is)."""
    assert result.raw is not None
    return result.raw.json()["result"]["structuredContent"]


# --- the schema ---------------------------------------------------------------------------------------------


def _shown(field_type: Any) -> str:
    return str(field_type)


async def test_the_user_error_type_has_exactly_the_django_fields(client: TestClient) -> None:
    schema = graphql.build_schema(client.app.graphql_schema.as_str())
    user_error = schema.get_type("UserError")
    assert isinstance(user_error, graphql.GraphQLObjectType)
    assert {name: _shown(field.type) for name, field in user_error.fields.items()} == {
        "code": "String!",
        "field": "String",
        "message": "String!",
        "retryAfterSeconds": "Int",
    }
    payload = schema.get_type("CreateThingPayload")
    assert isinstance(payload, graphql.GraphQLObjectType)
    assert _shown(payload.fields["errors"].type) == "[UserError!]!"


# --- every field, on every door -----------------------------------------------------------------------------


async def test_graphql_selects_every_field_of_a_user_error(client: TestClient) -> None:
    assert await graphql_create(client, "taken") == {"name": None, "errors": [camel(TAKEN)]}


async def test_graphql_answers_no_errors_on_success(client: TestClient) -> None:
    assert await graphql_create(client, "fresh") == {"name": "fresh", "errors": []}


@pytest.mark.parametrize("via", SNAKE_DOORS)
async def test_every_other_door_sends_the_same_fields_snake_case(client: TestClient, via: Via) -> None:
    result = await client.call("create_thing", {"name": "taken"}, via=via)
    assert result.ok() == {"name": None, "errors": [TAKEN]}, via


@pytest.mark.parametrize("via", SNAKE_DOORS)
async def test_every_other_door_sends_no_errors_on_success(client: TestClient, via: Via) -> None:
    result = await client.call("create_thing", {"name": "fresh"}, via=via)
    assert result.ok() == {"name": "fresh", "errors": []}, via


async def test_the_tool_door_s_structured_content_is_its_text(client: TestClient) -> None:
    result = await client.call("create_thing", {"name": "taken"}, via="tool")
    assert structured(result) == {"name": None, "errors": [TAKEN]}
    assert structured(result) == result.data


async def test_every_door_answers_the_same_values_field_for_field(client: TestClient) -> None:
    answers = {via: (await client.call("create_thing", {"name": "taken"}, via=via)).ok() for via in ALL_DOORS}
    for via, answer in answers.items():
        assert answer == answers["rest"], via  # the GraphQL door's `data`, in REST's shape
    assert [camel(error) for error in answers["rest"]["errors"]] == (await graphql_create(client, "taken"))["errors"]


# --- optional fields are null -------------------------------------------------------------------------------


async def test_graphql_sends_null_for_a_problem_with_no_field_or_retry(client: TestClient) -> None:
    assert await graphql_create(client, "bare") == {"name": None, "errors": [camel(BARE)]}


@pytest.mark.parametrize("via", SNAKE_DOORS)
async def test_every_other_door_sends_null_for_a_problem_with_no_field_or_retry(client: TestClient, via: Via) -> None:
    result = await client.call("create_thing", {"name": "bare"}, via=via)
    assert result.ok() == {"name": None, "errors": [BARE]}, via
    if via == "tool":
        assert structured(result) == {"name": None, "errors": [BARE]}


# --- ERROR_CODES never renames a user error ----------------------------------------------------------------


@pytest.mark.parametrize("via", ALL_DOORS)
async def test_error_codes_renames_a_raised_code_but_never_a_user_error_s(problem_doors: AppFactory, via: Via) -> None:
    async with problem_doors(error_codes={"rate_limited": "RATE_LIMITED_X"}) as client:
        raised = await client.call("throttle", {}, via=via)
        raised.assert_error("RATE_LIMITED_X")  # the positive control: the setting is in force on this door
        returned = await client.call("create_thing", {"name": "slow"}, via=via)
        assert returned.ok() == {"name": None, "errors": [SLOW]}, via  # GraphQL's `data` in REST's shape
        if via == "graphql":
            assert (await graphql_create(client, "slow"))["errors"] == [camel(SLOW)]
        if via == "tool":
            assert structured(returned)["errors"] == [SLOW]
        if returned.raw is not None:
            assert "RATE_LIMITED_X" not in returned.raw.text, via


# --- a user error with an undeclared code is never sent -----------------------------------------------------


@pytest.mark.parametrize("via", ("graphql", "rest"))
async def test_a_user_error_built_with_an_undeclared_code_is_an_internal_error(client: TestClient, via: Via) -> None:
    result = await client.call("create_typo", {}, via=via)
    result.assert_error("internal_error")
    assert result.raw is not None
    assert "TYPO" not in result.raw.text, via


@pytest.mark.parametrize("via", ("tool", "websocket"))
async def test_a_user_error_with_an_undeclared_code_is_refused_on_the_other_doors(client: TestClient, via: Via) -> None:
    result = await client.call("create_typo", {}, via=via)
    result.assert_error("internal_error")
    shown = json.dumps([result.message, result.details, result.raw.text if result.raw is not None else None])
    assert "TYPO" not in shown, via
