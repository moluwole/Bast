"""`InvalidInput.details` has one shape (17tnw2bv6up): an object from field path to a list of messages, or None."""

import sys
from collections.abc import AsyncIterator
from typing import Annotated, Any

import pytest
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from bast import Bast
from bast.errors import ROOT_FIELD, InvalidInput, validation_details
from bast.settings import Settings
from bast.testing import TestClient
from bast.testing.result import Via


def test_a_single_message_becomes_a_list_of_one() -> None:
    assert InvalidInput("Taken", details={"email": "Already registered"}).details == {"email": ["Already registered"]}


def test_a_list_of_messages_is_kept_in_order() -> None:
    assert InvalidInput(details={"password": ["Too short", "Too common"]}).details == {
        "password": ["Too short", "Too common"]
    }


def test_no_details_stay_none() -> None:
    assert InvalidInput("The request body is not valid JSON").details is None


def test_the_details_are_a_copy_of_what_was_given() -> None:
    given = {"password": ["Too short"]}
    refused = InvalidInput(details=given)
    given["password"].append("changed")
    assert refused.details == {"password": ["Too short"]}


@pytest.mark.parametrize(
    "details",
    [
        [{"type": "missing", "loc": ["name"], "msg": "Field required"}],  # a list, not an object
        "Already registered",
        {"limit": -1},  # a value that is not a message
        {"name": {"first": "Required"}},  # nested
        {"name": ["Required", 3]},
        {"name": []},  # a field with no message
        {1: "Required"},  # a key that is not a path
        {"name": b"Required"},
    ],
)
def test_any_other_shape_is_refused_when_the_error_is_built(details: Any) -> None:
    with pytest.raises(TypeError, match="details"):
        InvalidInput("Refused", details=details)


# --- every door answers the same `details` --------------------------------------------------------------------

APP = "tests.apps.validation_details"
DOORS: tuple[Via, ...] = ("rest", "graphql", "tool", "websocket", "internal")


@pytest.fixture
async def client(settings: Settings, fresh_process: None) -> AsyncIterator[TestClient]:
    sys.modules.pop(APP, None)
    app = Bast(modules=[APP], features=("mcp", "realtime"), settings=settings)
    async with TestClient(app) as running:
        yield running


@pytest.mark.parametrize("via", DOORS)
async def test_input_validation_is_field_to_messages_on_every_door(client: TestClient, via: Via) -> None:
    result = await client.call("name_tags", {"name": "", "tags": [{"label": "ok"}, {"label": ""}]}, via=via)
    result.assert_error("validation_error")
    assert result.message == "Invalid input"
    assert result.details == {
        "name": ["String should have at least 1 character"],
        "tags.1.label": ["String should have at least 1 character"],
    }


@pytest.mark.parametrize("via", DOORS)
async def test_a_too_long_value_is_field_to_messages_on_every_door(client: TestClient, via: Via) -> None:
    result = await client.call("name_tags", {"name": "abcdef", "tags": []}, via=via)
    result.assert_error("validation_error")
    assert result.details == {"name": ["String should have at most 5 characters"]}


@pytest.mark.parametrize("via", DOORS)
async def test_a_hand_written_refusal_is_field_to_messages_on_every_door(client: TestClient, via: Via) -> None:
    result = await client.call("taken", {"name": "ada"}, via=via)
    result.assert_error("validation_error")
    assert result.message == "That name is taken"
    assert result.details == {"name": ["Already taken"]}


@pytest.mark.parametrize("via", ["rest", "tool", "websocket", "internal"])  # GraphQL refuses both as `bad_request`
async def test_a_missing_and_an_unknown_field_are_field_to_messages(client: TestClient, via: Via) -> None:
    result = await client.call("name_tags", {"tags": [], "colour": "red"}, via=via)
    result.assert_error("validation_error")
    assert result.details == {"name": ["Field required"], "colour": ["Extra inputs are not permitted"]}


# --- how pydantic's errors become paths and messages -------------------------------------------------------------


class _Item(BaseModel):
    name: Annotated[str, Field(min_length=1)]


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid")
    either: int | str = 0
    items: list[_Item] = []
    counts: dict[str, int] = {}
    pinned: bool = False

    @model_validator(mode="after")
    def _whole(self) -> "_Input":
        if self.pinned:
            raise ValueError("Pinned notes cannot be created")
        return self


def _details(submitted: dict[str, Any]) -> dict[str, list[str]]:
    try:
        _Input.model_validate(submitted)
    except ValidationError as exc:
        return validation_details(exc, submitted)
    raise AssertionError("expected a validation error")


def test_list_indexes_and_dict_keys_join_the_path_with_dots() -> None:
    assert _details({"items": [{"name": "a"}, {"name": ""}], "counts": {"x": "y"}}) == {
        "items.1.name": ["String should have at least 1 character"],
        "counts.x": ["Input should be a valid integer, unable to parse string as an integer"],
    }


def test_a_union_s_branches_are_not_part_of_the_path() -> None:
    assert _details({"either": []}) == {
        "either": ["Input should be a valid integer", "Input should be a valid string"]
    }


def test_a_problem_with_the_whole_input_is_under_root_without_the_value_error_prefix() -> None:
    assert _details({"pinned": True}) == {ROOT_FIELD: ["Pinned notes cannot be created"]}
    assert ROOT_FIELD == "__root__"


def test_a_missing_nested_field_keeps_its_name() -> None:
    assert _details({"items": [{}]}) == {"items.0.name": ["Field required"]}
