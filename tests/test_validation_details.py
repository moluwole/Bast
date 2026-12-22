"""`InvalidInput.details` has one shape (17tnw2bv6up, 17tnw2bvm2r): an object from field path to a list of
entries, each `{"code": ..., "message": ...}`, or None."""

import sys
from collections.abc import AsyncIterator
from typing import Annotated, Any

import pytest
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from bast import Bast
from bast.errors import DEFAULT_CODE, MAX_DETAILED_ERRORS, ROOT_FIELD, TOO_MANY_ERRORS, FieldError, InvalidInput, validation_details
from bast.pipeline import DECIMAL_TOO_LONG
from bast.settings import Settings
from bast.testing import TestClient
from bast.testing.result import Via


def _e(code: str, message: str) -> FieldError:
    return {"code": code, "message": message}


def test_a_bare_message_becomes_one_entry_with_the_default_code() -> None:
    assert DEFAULT_CODE == "invalid"
    assert InvalidInput("Taken", details={"email": "Already registered"}).details == {
        "email": [_e("invalid", "Already registered")]
    }


def test_an_entry_keeps_its_own_code() -> None:
    assert InvalidInput(details={"email": _e("already_registered", "Already registered")}).details == {
        "email": [_e("already_registered", "Already registered")]
    }


def test_a_list_may_mix_bare_messages_and_entries_in_order() -> None:
    assert InvalidInput(details={"password": ["Too short", _e("password_too_common", "Too common")]}).details == {
        "password": [_e("invalid", "Too short"), _e("password_too_common", "Too common")]
    }


def test_no_details_stay_none() -> None:
    assert InvalidInput("The request body is not valid JSON").details is None


def test_the_details_are_a_copy_of_what_was_given() -> None:
    entry = _e("too_short", "Too short")
    given: dict[str, list[Any]] = {"password": [entry]}
    refused = InvalidInput(details=given)
    given["password"].append("changed")
    entry["message"] = "changed"
    assert refused.details == {"password": [_e("too_short", "Too short")]}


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
        {"name": {"code": "x"}},  # an entry without a message
        {"name": {"message": "Required"}},  # an entry without a code
        {"name": {"code": "x", "message": "Required", "extra": 1}},  # an entry with another key
        {"name": {"code": "", "message": "Required"}},  # an empty code
        {"name": {"code": "x", "message": ""}},  # an empty message
        {"name": ""},  # an empty bare message
        {"name": ["Required", ""]},  # likewise, in a list
        {"name": {"code": 1, "message": "Required"}},  # a code that is not a str
        {"name": {"code": "x", "message": ["Required"]}},  # a message that is not a str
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
        "name": [_e("string_too_short", "String should have at least 1 character")],
        "tags.1.label": [_e("string_too_short", "String should have at least 1 character")],
    }


@pytest.mark.parametrize("via", DOORS)
async def test_a_too_long_value_is_field_to_messages_on_every_door(client: TestClient, via: Via) -> None:
    result = await client.call("name_tags", {"name": "abcdef", "tags": []}, via=via)
    result.assert_error("validation_error")
    assert result.details == {"name": [_e("string_too_long", "String should have at most 5 characters")]}


@pytest.mark.parametrize("via", DOORS)
async def test_a_hand_written_refusal_is_field_to_messages_on_every_door(client: TestClient, via: Via) -> None:
    result = await client.call("taken", {"name": "ada"}, via=via)
    result.assert_error("validation_error")
    assert result.message == "That name is taken"
    assert result.details == {"name": [_e("invalid", "Already taken")]}


@pytest.mark.parametrize("via", DOORS)
async def test_a_hand_written_entry_keeps_its_code_on_every_door(client: TestClient, via: Via) -> None:
    result = await client.call("coded", {"name": "ada"}, via=via)
    result.assert_error("validation_error")
    assert result.details == {"name": [_e("name_taken", "Already taken")]}


@pytest.mark.parametrize("via", DOORS)
async def test_an_app_value_error_is_value_error_on_every_door(client: TestClient, via: Via) -> None:
    result = await client.call("stock", {"sku": {"code": "none"}}, via=via)
    result.assert_error("validation_error")
    assert result.details == {"sku.code": [_e("value_error", "No such product")]}


@pytest.mark.parametrize("via", DOORS)
async def test_an_app_pydantic_custom_error_s_type_is_its_code_on_every_door(client: TestClient, via: Via) -> None:
    result = await client.call("stock", {"sku": {"code": "gone"}}, via=via)
    result.assert_error("validation_error")
    assert result.details == {"sku.code": [_e("out_of_stock", "Not enough stock")]}


@pytest.mark.parametrize("via", ["rest", "tool", "websocket", "internal"])  # GraphQL refuses both as `bad_request`
async def test_a_missing_and_an_unknown_field_are_field_to_messages(client: TestClient, via: Via) -> None:
    result = await client.call("name_tags", {"tags": [], "colour": "red"}, via=via)
    result.assert_error("validation_error")
    assert result.details == {
        "name": [_e("missing", "Field required")],
        "colour": [_e("extra_forbidden", "Extra inputs are not permitted")],
    }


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


def _details(submitted: dict[str, Any]) -> dict[str, list[FieldError]]:
    try:
        _Input.model_validate(submitted)
    except ValidationError as exc:
        errors = exc.errors(include_url=False, include_context=False, include_input=False)
    else:
        raise AssertionError("expected a validation error")
    return validation_details(errors, submitted)


EITHER = [_e("int_type", "Input should be a valid integer"), _e("string_type", "Input should be a valid string")]


def test_list_indexes_and_dict_keys_join_the_path_with_dots() -> None:
    assert _details({"items": [{"name": "a"}, {"name": ""}], "counts": {"x": "y"}}) == {
        "items.1.name": [_e("string_too_short", "String should have at least 1 character")],
        "counts.x": [_e("int_parsing", "Input should be a valid integer, unable to parse string as an integer")],
    }


def test_a_union_s_branches_are_not_part_of_the_path() -> None:
    assert _details({"either": []}) == {"either": EITHER}


def test_a_problem_with_the_whole_input_is_under_root_without_the_value_error_prefix() -> None:
    assert _details({"pinned": True}) == {ROOT_FIELD: [_e("value_error", "Pinned notes cannot be created")]}
    assert ROOT_FIELD == "__root__"


def test_a_missing_nested_field_keeps_its_name() -> None:
    assert _details({"items": [{}]}) == {"items.0.name": [_e("missing", "Field required")]}


def test_a_union_s_branches_are_dropped_when_an_object_was_sent() -> None:
    assert _details({"either": {"a": 1}}) == {"either": EITHER}
    assert _details({"eithers": [1, {"a": 1}]}) == {"eithers.1": EITHER}


def test_a_dict_key_s_error_is_on_the_key_without_pydantic_s_key_tag() -> None:
    assert _details({"keyed": {"ab": {"name": "x"}}}) == {"keyed.ab": [_e("string_too_short", "String should have at least 3 characters")]}


def test_a_missing_tuple_item_keeps_its_index() -> None:
    assert _details({"pair": [1]}) == {"pair.1": [_e("missing", "Field required")]}


# --- an oversized Decimal is named by the path the client sent ------------------------------------------------

LONG_DECIMAL = "1" * 1100
TOO_LONG = _e("decimal_too_long", DECIMAL_TOO_LONG)


@pytest.mark.parametrize("via", ["rest", "tool", "websocket"])  # the client doors that read a JSON number; GraphQL's scalar refuses it
async def test_an_oversized_decimal_is_named_by_its_path_on_every_door(client: TestClient, via: Via) -> None:
    result = await client.call("pay", {"total": "1", "money": [{"Amt": "1"}, {"Amt": LONG_DECIMAL}]}, via=via)
    result.assert_error("validation_error")
    assert result.details == {"money.1.Amt": [TOO_LONG]}
    plain = await client.call("pay", {"total": LONG_DECIMAL, "money": []}, via=via)
    assert plain.details == {"total": [TOO_LONG]}
    keyed = await client.call("pay", {"total": "1", "money": [], "by_day": {"5": LONG_DECIMAL}}, via=via)
    assert keyed.details == {"by_day": [TOO_LONG]}  # a key the caller chose is named only when it is a name


# --- at most `MAX_DETAILED_ERRORS` problems are named one by one --------------------------------------------------


class _Many(BaseModel):
    xs: list[int]


def _many(count: int) -> dict[str, list[FieldError]]:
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
    assert TOO_MANY_ERRORS == "too_many_errors"
    assert details[ROOT_FIELD] == [_e("too_many_errors", "…and 249900 more problems")]
    assert _many(101)[ROOT_FIELD] == [{"code": "too_many_errors", "message": "…and 1 more problem"}]


def test_past_the_cap_a_problem_with_the_whole_input_comes_before_the_count() -> None:
    whole: list[Any] = [{"type": "value_error", "loc": (), "msg": "Value error, Pick one"}]
    each: list[Any] = [{"type": "int_parsing", "loc": ("xs", i), "msg": "Not a number"} for i in range(120)]
    details = validation_details([*whole, *each], {"xs": ["a"] * 120})
    assert len(details) == 100  # `__root__` and the first 99 items: 100 problems named, in 100 keys
    assert details[ROOT_FIELD] == [_e("value_error", "Pick one"), _e("too_many_errors", "…and 21 more problems")]


@pytest.mark.parametrize("via", DOORS)
async def test_a_body_full_of_problems_is_answered_with_at_most_the_cap_on_every_door(client: TestClient, via: Via) -> None:
    result = await client.call("name_tags", {"name": "ok", "tags": [{"label": ""}] * 150}, via=via)
    result.assert_error("validation_error")
    assert result.details is not None and len(result.details) == 101
    assert result.details[ROOT_FIELD] == [_e("too_many_errors", "…and 50 more problems")]
