"""`InvalidInput.details` has one shape (17tnw2bv6up): an object from field path to a list of messages, or None."""

import sys
from collections.abc import AsyncIterator
from typing import Annotated, Any

import pytest
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from bast import Bast
from bast.errors import MAX_DETAILED_ERRORS, ROOT_FIELD, InvalidInput, validation_details
from bast.pipeline import DECIMAL_TOO_LONG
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
    eithers: list[int | str] = []
    keyed: dict[Annotated[str, Field(min_length=3)], _Item] = {}
    pair: tuple[int, int] = (0, 0)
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
        errors = exc.errors(include_url=False, include_context=False, include_input=False)
    else:
        raise AssertionError("expected a validation error")
    return validation_details(errors, submitted)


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


def test_a_union_s_branches_are_dropped_when_an_object_was_sent() -> None:
    assert _details({"either": {"a": 1}}) == {"either": ["Input should be a valid integer", "Input should be a valid string"]}
    assert _details({"eithers": [1, {"a": 1}]}) == {
        "eithers.1": ["Input should be a valid integer", "Input should be a valid string"]
    }


def test_a_dict_key_s_error_is_on_the_key_without_pydantic_s_key_tag() -> None:
    assert _details({"keyed": {"ab": {"name": "x"}}}) == {"keyed.ab": ["String should have at least 3 characters"]}


def test_a_missing_tuple_item_keeps_its_index() -> None:
    assert _details({"pair": [1]}) == {"pair.1": ["Field required"]}


# --- an oversized Decimal is named by the path the client sent ------------------------------------------------

LONG_DECIMAL = "1" * 1100


@pytest.mark.parametrize("via", ["rest", "tool", "websocket"])  # the client doors that read a JSON number; GraphQL's scalar refuses it
async def test_an_oversized_decimal_is_named_by_its_path_on_every_door(client: TestClient, via: Via) -> None:
    result = await client.call("pay", {"total": "1", "money": [{"Amt": "1"}, {"Amt": LONG_DECIMAL}]}, via=via)
    result.assert_error("validation_error")
    assert result.details == {"money.1.Amt": [DECIMAL_TOO_LONG]}
    plain = await client.call("pay", {"total": LONG_DECIMAL, "money": []}, via=via)
    assert plain.details == {"total": [DECIMAL_TOO_LONG]}
    keyed = await client.call("pay", {"total": "1", "money": [], "by_day": {"5": LONG_DECIMAL}}, via=via)
    assert keyed.details == {"by_day.5": [DECIMAL_TOO_LONG]}


# --- at most `MAX_DETAILED_ERRORS` problems are named one by one --------------------------------------------------


class _Many(BaseModel):
    xs: list[int]


def _many(count: int) -> dict[str, list[str]]:
    submitted: dict[str, Any] = {"xs": ["a"] * count}
    try:
        _Many.model_validate(submitted)
    except ValidationError as exc:
        errors = exc.errors(include_url=False, include_context=False, include_input=False)
    else:
        raise AssertionError("expected a validation error")
    return validation_details(errors, submitted)


def test_up_to_the_cap_every_problem_is_named() -> None:
    assert MAX_DETAILED_ERRORS == 100
    details = _many(100)
    assert list(details) == [f"xs.{i}" for i in range(100)]


def test_past_the_cap_the_rest_are_counted_under_root() -> None:
    details = _many(250_000)  # about what a 1 MiB body can hold: only the first 100 are turned into paths
    assert len(details) == 101
    assert list(details)[:100] == [f"xs.{i}" for i in range(100)]
    assert details[ROOT_FIELD] == ["…and 249900 more problems"]
    assert _many(101)[ROOT_FIELD] == ["…and 1 more problem"]


@pytest.mark.parametrize("via", DOORS)
async def test_a_body_full_of_problems_is_answered_with_at_most_the_cap_on_every_door(client: TestClient, via: Via) -> None:
    result = await client.call("name_tags", {"name": "ok", "tags": [{"label": ""}] * 150}, via=via)
    result.assert_error("validation_error")
    assert result.details is not None and len(result.details) == 101
    assert result.details[ROOT_FIELD] == ["…and 50 more problems"]
