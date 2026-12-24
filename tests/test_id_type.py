"""`bast.Id` (tests/apps/id_strings.py): a string that is an identifier. GraphQL shows it as `ID`; REST, the MCP tool door,
the WebSocket and calls from code treat it as the `str` it is, in what they take, refuse and send, and in their schemas.
The one difference is GraphQL's own: its `ID` takes an integer and passes it on as text."""

import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Annotated, Any

import graphql
import httpx
import pytest
from pydantic import TypeAdapter

import bast
from bast import Bast, BigInt, Id
from bast.database import engine as bast_db
from bast.errors import ConfigurationError
from bast.settings import Settings
from bast.testing import TestClient
from bast.testing.database import create_tables, drop_tables, test_database_url
from bast.testing.result import ALL_DOORS, Via
from bast.types import AsString, Int32, api_marker

APP = "tests.apps.id_strings"
FEATURES = ("database", "mcp", "realtime", "storage")


@pytest.fixture
async def client(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[TestClient]:
    sys.modules.pop(APP, None)
    app = Bast(
        modules=[APP],
        features=FEATURES,
        settings=settings.model_copy(
            update={"database_url": test_database_url(tmp_path), "storage_root": str(tmp_path / "store")}
        ),
    )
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


def schema_of(client: TestClient) -> graphql.GraphQLSchema:
    return graphql.build_schema(client.app.graphql_schema.as_str())


def fields_of(schema: graphql.GraphQLSchema, name: str) -> dict[str, str]:
    """Each field of an object or input type, with its type as the schema writes it."""
    shown = schema.type_map[name]
    assert isinstance(shown, graphql.GraphQLObjectType | graphql.GraphQLInputObjectType)
    return {field: str(definition.type) for field, definition in shown.fields.items()}


# --- the type itself -----------------------------------------------------------------------------------------------


def test_id_is_exported_and_is_a_string() -> None:
    from bast import types

    assert bast.Id is types.Id
    assert "Id" in bast.__all__
    adapter: TypeAdapter[str] = TypeAdapter(Id)
    assert adapter.validate_python("a-1") == "a-1"
    assert adapter.json_schema() == TypeAdapter(str).json_schema()
    assert adapter.json_schema(mode="serialization") == TypeAdapter(str).json_schema(mode="serialization")


def test_id_takes_no_second_marker() -> None:
    with pytest.raises(ConfigurationError, match="one of BigInt, Int32, AsString and Id"):
        api_marker(Annotated[Id, AsString])


# --- the GraphQL schema --------------------------------------------------------------------------------------------


async def test_arguments_and_results_are_ids(client: TestClient) -> None:
    schema = schema_of(client)
    assert schema.mutation_type is not None
    shown = {
        name: ({arg: str(a.type) for arg, a in field.args.items()}, str(field.type))
        for name, field in schema.mutation_type.fields.items()
    }
    assert shown["echoId"] == ({"memberId": "ID!"}, "ID")  # a root field is nullable
    assert shown["echoIds"] == ({"ids": "[ID!]!", "maybe": "[ID]"}, "[ID!]")
    assert shown["echoMaybeId"] == ({"memberId": "ID"}, "ID")
    assert shown["echoLimited"] == ({"memberId": "ID!"}, "String")  # `Field(max_length=4)` beside it
    assert shown["echoText"] == ({"memberId": "String!"}, "String")
    assert shown["labelFile"][0] == {"file": "Upload!", "memberId": "ID!", "grantedBy": "ID", "shortId": "ID"}


async def test_input_and_output_fields_are_ids(client: TestClient) -> None:
    schema = schema_of(client)
    assert fields_of(schema, "GrantInput") == {
        "memberId": "ID!", "teamIds": "[ID!]", "grantedBy": "ID", "shortId": "ID", "note": "String",
    }
    assert fields_of(schema, "Grant") == {
        "memberId": "ID!", "teamIds": "[ID!]!", "grantedBy": "ID", "shortId": "ID!", "note": "String!",
    }
    assert fields_of(schema, "GrantDictInput") == {
        "memberId": "ID!", "teamIds": "[ID!]!", "grantedBy": "ID", "note": "String!",
    }
    assert fields_of(schema, "GrantDict") == fields_of(schema, "GrantDictInput")
    assert fields_of(schema, "GrantData") == {"memberId": "ID!", "teamIds": "[ID!]!"}


# --- the same values on every door ---------------------------------------------------------------------------------


@pytest.mark.parametrize("via", ALL_DOORS)
@pytest.mark.parametrize("sent", ["m_1", "007", "", "a b", "é", "9223372036854775808"])
async def test_text_arrives_as_it_was_sent(client: TestClient, via: Via, sent: str) -> None:
    assert (await client.call("echo_id", {"member_id": sent}, via=via)).ok() == sent
    assert (await client.call("echo_ids", {"ids": [sent, "b"]}, via=via)).ok() == [sent, "b"]
    assert (await client.call("echo_maybe_id", {"member_id": sent}, via=via)).ok() == sent


@pytest.mark.parametrize("via", ALL_DOORS)
async def test_an_optional_id_may_be_null_or_left_out(client: TestClient, via: Via) -> None:
    assert (await client.call("echo_maybe_id", {"member_id": None}, via=via)).ok() is None
    assert (await client.call("echo_maybe_id", {}, via=via)).ok() is None


@pytest.mark.parametrize("via", ALL_DOORS)
async def test_ids_inside_objects(client: TestClient, via: Via) -> None:
    grant = {"member_id": "1", "team_ids": ["2", "t"], "granted_by": None, "short_id": "9", "note": "n"}
    assert (await client.call("grant", {"grant": grant}, via=via)).ok() == grant
    as_dict = {"member_id": "1", "team_ids": ["2"], "granted_by": "3", "note": "n"}
    assert (await client.call("grant_dict", {"grant": as_dict}, via=via)).ok() == as_dict
    assert (await client.call("grant_data", {"member_id": "1"}, via=via)).ok() == {"member_id": "1", "team_ids": ["1"]}


# --- the same refusals ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize("via", ALL_DOORS)
@pytest.mark.parametrize("sent", [918273.5, True, ["918273"], {"id": "918273"}, None])
async def test_what_is_no_string_is_refused_as_for_a_str(client: TestClient, via: Via, sent: Any) -> None:
    refused = await client.call("echo_id", {"member_id": sent}, via=via)
    text = await client.call("echo_text", {"member_id": sent}, via=via)
    assert refused.error is not None
    assert refused.error == text.error
    assert refused.details == text.details
    assert "918273" not in f"{refused.message}{refused.details}"
    if via != "graphql":  # GraphQL's message names its own type: "an ID is ...", "a String is ..."
        assert refused.message == text.message


@pytest.mark.parametrize("via", ALL_DOORS)
@pytest.mark.parametrize("sent", [918273, 918273.0])
async def test_an_integer_is_text_on_graphql_only(client: TestClient, via: Via, sent: float) -> None:
    """GraphQL's `ID` takes an integer by its specification; no other door turns a number into a string."""
    result = await client.call("echo_id", {"member_id": sent}, via=via)
    if via == "graphql":
        assert result.ok() == "918273"
        assert (await client.graphql("mutation { echoId(memberId: 5) }"))["data"] == {"echoId": "5"}
        written = await client.graphql("mutation { echoId(memberId: 5.0) }")  # in the document itself: no integer
        assert [error["extensions"]["code"] for error in written["errors"]] == ["bad_request"]
    else:
        assert result.error == "validation_error"
        assert "918273" not in f"{result.message}{result.details}"


@pytest.mark.parametrize("via", ALL_DOORS)
async def test_a_limit_beside_it_holds(client: TestClient, via: Via) -> None:
    assert (await client.call("echo_limited", {"member_id": "1234"}, via=via)).ok() == "1234"
    refused = await client.call("echo_limited", {"member_id": "91827"}, via=via)
    assert refused.error == "validation_error"
    assert "91827" not in f"{refused.message}{refused.details}"
    nested = await client.call("grant", {"grant": {"member_id": "1", "short_id": "91827"}}, via=via)
    assert nested.error == "validation_error"


@pytest.mark.parametrize("via", [via for via in ALL_DOORS if via != "internal"])  # a call from code raises it
async def test_a_result_field_that_is_no_string_is_refused(client: TestClient, via: Via) -> None:
    """GraphQL's `ID` would turn the number into text; the result is refused before it can, as on every door."""
    assert (await client.call("wrong_grant", {}, via=via)).error == "internal_error"


# --- schemas and forms ---------------------------------------------------------------------------------------------


async def test_the_tool_schema_is_that_of_a_str(client: TestClient) -> None:
    tools = {tool["name"]: tool for tool in await client.tools()}
    assert tools["echo_id"]["inputSchema"]["properties"] == tools["echo_text"]["inputSchema"]["properties"]
    assert tools["echo_id"].get("outputSchema") == tools["echo_text"].get("outputSchema")


async def test_a_form_value_stays_text(client: TestClient) -> None:
    """A multipart form value for an `Id` is the text sent, never read as JSON: `"123"` is no number, `"null"` no null."""
    http: httpx.AsyncClient = client.rest
    for sent in ("123", "null", "true"):
        response = await http.post(
            "/api/label-file",
            files={"file": ("a.txt", b"hi", "text/plain")},
            data={"member_id": sent, "granted_by": sent, "short_id": sent},
        )
        assert response.status_code == 200, response.text
        assert response.json() == {"member_id": sent, "granted_by": sent, "short_id": sent}


def test_a_typeddict_key_without_an_id_is_typed_as_before() -> None:
    """Keeping the marker is for a key that holds an `Id` only. Any other key's markers are not read (a `BigInt` key is
    typed `Int`, a known gap of its own), so two of them on one key do not stop the app."""
    from typing import TypedDict

    from bast.graphql import _input_fields  # pyright: ignore[reportPrivateUsage]

    class Sums(TypedDict):
        total: BigInt
        both: Annotated[BigInt, Int32]
        name: str

    fields = _input_fields(Sums)
    assert fields is not None
    assert [field.annotation for field in fields] == [int, int, str]
