"""Model fields typed `bast.Id` (tests/apps/id_strings.py): a string column like any other, whose field, create and update
arguments and list filter are `ID` on GraphQL and a string on every other door."""

import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Annotated, Any

import graphql
import pytest
from pydantic import Field

from bast import Bast, Id, Model
from bast.database import engine as bast_db
from bast.errors import ConfigurationError
from bast.models import registry
from bast.settings import Settings
from bast.testing import TestClient
from bast.testing.database import create_tables, drop_tables, test_database_url
from bast.testing.result import ALL_DOORS, Via
from bast.types import ApiMarker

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


def test_the_column_is_that_of_a_str(fresh_process: None) -> None:
    from bast import field

    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class Tagged(Model):
            tag: Id = field(max_length=64, unique=True)
            text: str = field(max_length=64, unique=True)
            long_tag: Id | None = None
            long_text: str | None = None

            class Meta:
                global_model = True

        registry.configure(features=frozenset({"database"}))
        columns = Tagged.__table__.c
        for tag, text in (("tag", "text"), ("long_tag", "long_text")):
            assert repr(columns[tag].type) == repr(columns[text].type)
            assert columns[tag].nullable == columns[text].nullable
        fields = Tagged.__bast__.fields
        assert (fields["tag"].python_type, fields["tag"].api_type, fields["tag"].max_length) == (str, "id", 64)
        assert (fields["text"].api_type, fields["long_tag"].nullable) == (None, True)


@pytest.mark.parametrize("annotation", [Annotated[Id, Field(max_length=4)], Annotated[int, ApiMarker("id")]])
def test_a_field_that_would_lose_something_is_refused(annotation: Any) -> None:
    """Beside its marker, as for `BigInt`, or on another type."""
    with registry._registry_snapshot(), pytest.raises(ConfigurationError, match="unsupported field type"):  # pyright: ignore[reportPrivateUsage]
        type("Bad", (Model,), {"__annotations__": {"tag": annotation}, "__module__": __name__})


async def test_the_field_its_inputs_and_its_filter_are_ids(client: TestClient) -> None:
    schema = graphql.build_schema(client.app.graphql_schema.as_str())
    member = schema.type_map["Member"]
    assert isinstance(member, graphql.GraphQLObjectType)
    shown = {name: str(field.type) for name, field in member.fields.items()}
    assert (shown["externalRef"], shown["badge"], shown["region"], shown["plain"]) == ("ID!", "ID", "ID!", "String!")
    assert schema.query_type is not None
    assert schema.mutation_type is not None
    fields = {**schema.query_type.fields, **schema.mutation_type.fields}

    def args(name: str) -> dict[str, str]:
        return {arg: str(a.type) for arg, a in fields[name].args.items()}

    create, update, listed = args("createMember"), args("updateMember"), args("members")
    assert (create["externalRef"], create["badge"], create["region"], create["plain"]) == ("ID!", "ID", "ID", "String")
    assert (update["externalRef"], update["badge"], update["region"], update["plain"]) == ("ID", "ID", "ID", "String")
    assert (listed["externalRef"], listed["badge"], listed["region"], listed["plain"]) == ("ID", "ID", "ID", "String")


@pytest.mark.parametrize("via", ALL_DOORS)
async def test_create_read_update_and_filter(client: TestClient, via: Via) -> None:
    made = (await client.call("create_member", {"external_ref": "007", "badge": "12"}, via=via)).ok()
    assert (made["external_ref"], made["badge"], made["region"]) == ("007", "12", "eu")
    await client.call("create_member", {"external_ref": "8", "region": "us"}, via=via)

    async def found(**filters: Any) -> list[str]:
        page = (await client.call("list_members", filters, via=via)).ok()
        return sorted(item["external_ref"] for item in page["items"])

    assert await found() == ["007", "8"]
    assert await found(external_ref="007") == ["007"]
    assert await found(external_ref="7") == []
    assert await found(region="us") == ["8"]
    changed = await client.call("update_member", {"member_id": made["id"], "badge": None}, via=via)
    changed.ok()
    again = (await client.call("get_member", {"member_id": made["id"]}, via=via)).ok()
    assert (again["external_ref"], again["badge"]) == ("007", None)


@pytest.mark.parametrize("via", ALL_DOORS)
async def test_the_column_length_holds(client: TestClient, via: Via) -> None:
    refused = await client.call("create_member", {"external_ref": "9" * 65}, via=via)
    assert refused.error == "validation_error"
    assert "9" * 65 not in f"{refused.message}{refused.details}"


async def test_the_tool_schema_of_an_id_field_is_that_of_a_str(client: TestClient) -> None:
    tools = {tool["name"]: tool for tool in await client.tools()}
    properties = tools["create_member"]["inputSchema"]["properties"]
    assert {**properties["region"], "title": None} == {**properties["plain"], "title": None, "default": "eu"}
