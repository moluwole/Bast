"""A standard dataclass that is a child of a Pydantic dataclass hides the field it marks `exclude=True` on every door
(17tnw2bwgqy). The app is tests/apps/hidden_dataclasses.py: every value there that must not be sent is `LEAK`."""

import re
from collections.abc import AsyncIterator, Iterable
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Annotated, Any

import pytest
from pydantic import Field

from bast import Settings
from bast.output_types import object_fields
from bast.testing import TestClient, Via
from tests.support.mcp import mcp_client
from tests.testing.conftest import built_app

EVERY_DOOR = pytest.mark.parametrize("via", ["rest", "graphql", "tool", "websocket"])
CHILDREN = (
    "marked", "marked_by_field", "marked_default", "marked_field_default", "marked_standard_field", "marked_over_field",
    "marked_slots", "marked_frozen", "marked_keyword", "marked_box", "marked_by_mixin", "marked_grandchild", "grandchild",
    "undecorated", "inherited", "still_marked", "hidden_behind_mixin", "hidden_in_undecorated", "hidden_diamond",
    "hidden_pydantic_diamond", "standard_behind_mixin", "standard_undecorated", "standard_diamond", "own_name_child",
    "own_name_undecorated", "own_name_marked", "own_class_var", "hidden_by_factory", "hidden_none",
)  # fmt: skip
OTHERS: dict[str, Any] = {
    "sometimes": {"value": 1},
    "sometimes_shown": {"value": 1, "token": "shown"},
    "sometimes_behind_mixin": {"value": 1},
    "only_hidden": {},
    "held": {"row": {"value": 1}},
    "listed": [{"value": 1}],
    "optional": {"value": 1},
    "paged": {"items": [{"value": 1}], "next_cursor": None},
}
SHOWN = (
    "shown", "shown_default", "shown_by_field", "shown_sometimes", "shown_behind_mixin", "shown_in_undecorated",
    "shown_diamond", "shown_in_standard", "shown_over_default",
)  # fmt: skip
SAFE: dict[str, Any] = {
    "pydantic_child": {"value": 1},
    "whole_type": {"value": 1},
    "standard_whole_type": {"value": 1},
    "generic": {"value": 1},
    "pydantic_generic": {"value": 1},
    "shelf": {"item": {"value": 1}},
    "shelf_child": {"item": {"value": 1}},
    "standard_shelf_child": {"item": {"value": 1}},
    "shelf_of_models": {"item": {"value": 1}},
    "with_property": {"value": 1},
    "with_computed": {"value": 1, "first": {"value": 1}},  # GraphQL leaves a dataclass's computed field out
    "row": {"value": 1},
    "row_list": [{"value": 1}],
    "row_alias": [{"value": 1}],
    "row_page": {"items": [{"value": 1}], "next_cursor": None},
    "row_pair": [{"value": 1}, 2],
    "model": {"value": 1},
    "model_of_any": {"value": 1},
    "model_or_record": {"value": 1},
    "model_or_bigint": {"value": 1},
}


@pytest.fixture
async def client(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[TestClient]:
    async with built_app("tests.apps.hidden_dataclasses", ("database", "mcp", "realtime"), tmp_path, settings) as built:
        async with TestClient(built) as c:
            yield c


async def _answers(client: TestClient, forms: Iterable[str], via: Via) -> dict[str, Any]:
    """What each action answers; its error in place of an answer it could not give."""
    answers: dict[str, Any] = {}
    for form in forms:
        result = await client.call(f"show_{form}", {}, via=via)
        answers[form] = result.data if result.error is None else result.error
    return answers


def _graphql_types(client: TestClient) -> dict[str, str]:
    """The body of each object type of the schema."""
    sdl = client.app.graphql_schema.as_str()
    return dict(re.findall(r"^type (\w+) \{\n(.*?)\n\}", sdl, re.DOTALL | re.MULTILINE))


def test_every_form_is_tested(fresh_process: None) -> None:
    from tests.apps import hidden_dataclasses as app

    declared = tuple(tuple(forms) for forms in (app.CHILDREN, app.OTHERS, app.SHOWN, app.SAFE))
    assert declared == (CHILDREN, tuple(OTHERS), SHOWN, tuple(SAFE))


@EVERY_DOOR
async def test_the_field_a_child_marks_reaches_no_door(client: TestClient, via: Via) -> None:
    assert await _answers(client, CHILDREN, via) == {child: {"value": 1} for child in CHILDREN}


async def test_nor_is_it_in_the_graphql_schema(client: TestClient) -> None:
    from tests.apps.hidden_dataclasses import CHILDREN as DECLARED

    types = _graphql_types(client)
    fields = {child: re.findall(r"^  (\w+):", types[declared.__name__], re.MULTILINE) for child, (declared, _) in DECLARED.items()}
    assert fields == {child: ["value"] for child in CHILDREN}


async def test_a_query_that_names_the_field_is_refused(client: TestClient) -> None:
    result = await client.call("show_marked", {}, via="graphql", select="value token")
    assert result.error == "bad_request" and "LEAK" not in repr(result)


async def test_nor_among_the_properties_of_an_mcp_output_schema(client: TestClient) -> None:
    async with mcp_client(client.app) as mcp:
        tools: dict[str, Any] = {tool.name: tool.output_schema for tool in (await mcp.list_tools()).tools}
    properties = {child: list(tools[f"show_{child}"]["properties"]) for child in CHILDREN}
    assert properties == {child: ["value"] for child in CHILDREN}


@EVERY_DOOR
async def test_nor_when_it_is_hidden_by_value_or_sits_in_another_type(client: TestClient, via: Via) -> None:
    assert await _answers(client, OTHERS, via) == OTHERS


async def test_a_class_that_hides_by_value_or_hides_all_is_json_on_graphql(client: TestClient) -> None:
    types = _graphql_types(client)
    assert not {"MarkedSometimes", "SometimesBehindMixin", "OnlyHidden"} & set(types)
    assert "showSometimes: JSON\n" in types["Query"] and "showOnlyHidden: JSON\n" in types["Query"]


@EVERY_DOOR
async def test_a_field_the_child_shows_again_is_sent(client: TestClient, via: Via) -> None:
    assert await _answers(client, SHOWN, via) == {form: {"value": 1, "token": "seen"} for form in SHOWN}


async def test_and_it_is_in_the_graphql_type(client: TestClient) -> None:
    from tests.apps.hidden_dataclasses import SHOWN as DECLARED

    types = _graphql_types(client)
    fields = {form: re.findall(r"^  (\w+: \S+)", types[declared.__name__], re.MULTILINE) for form, (declared, _) in DECLARED.items()}
    assert fields == {form: ["value: Int!", "token: String!"] for form in SHOWN}


@EVERY_DOOR
async def test_and_a_value_its_type_does_not_allow_is_refused(client: TestClient, via: Via) -> None:
    wrong = [f"wrong_{form}" for form in SHOWN]
    assert await _answers(client, wrong, via) == dict.fromkeys(wrong, "internal_error")


@EVERY_DOOR
async def test_every_form_the_docs_call_safe_is_safe(client: TestClient, via: Via) -> None:
    expected = SAFE if via != "graphql" else {**SAFE, "with_computed": {"value": 1}}
    assert await _answers(client, SAFE, via) == expected


Token = str  # the classes below have a `Token` of their own, which is hidden


@dataclass
class _TypeInAField:
    Token: Any = Annotated[str, Field(exclude=True)]
    token: "Token" = ""


@dataclass
class _Numbered:
    Token: int = 0


@dataclass
class _TypeOverAField(_Numbered):
    Token = Annotated[str, Field(exclude=True)]
    token: "Token" = ""


@pytest.mark.parametrize("cls", [_TypeInAField, _TypeOverAField])
def test_a_type_in_the_class_body_wins_even_under_the_name_of_a_field(cls: type) -> None:
    assert [(item.name, item.excluded) for item in object_fields(cls) or []] == [("Token", False), ("token", True)]


@dataclass
class _Dated:
    date: "date | None" = None


def test_a_field_named_as_its_type_is_read_by_the_type() -> None:
    assert [item.annotation for item in object_fields(_Dated) or []] == [date | None]
