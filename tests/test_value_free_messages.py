"""No `validation_error` message repeats what the caller sent (17tnw2bu3tv): Pydantic's messages whose template holds
text taken from the input (a character of a UUID, the tag sent, the length sent, a parser's note on the input) are
replaced by Bast's value-free wording, on every door (`bast.errors.validation_details`)."""

import datetime
import re
import uuid
from typing import Annotated, Any, Literal

import pytest
from pydantic import BaseModel, Field, Json, ValidationError
from pydantic_core._pydantic_core import list_all_errors  # pyright: ignore[reportPrivateUsage]  # the catalogue

from bast.errors import FieldError, validation_details
from bast.errors import _VALUE_FREE  # pyright: ignore[reportPrivateUsage]

MARKER = "hunter2SECRET"


class A(BaseModel):
    kind: Literal["a"]


class B(BaseModel):
    kind: Literal["b"]


class Everything(BaseModel):
    u: uuid.UUID | None = None
    pet: Annotated[A | B, Field(discriminator="kind")] | None = None
    xs: Annotated[list[int], Field(min_length=2)] | None = None
    ys: Annotated[list[int], Field(max_length=1)] | None = None
    zs: Annotated[list[int], Field(max_length=2)] | None = None
    d: datetime.date | None = None
    t: datetime.time | None = None
    dt: datetime.datetime | None = None
    td: datetime.timedelta | None = None
    j: Json[int] | None = None


def details(submitted: dict[str, Any]) -> dict[str, list[FieldError]]:
    try:
        Everything.model_validate(submitted)
    except ValidationError as exc:
        errors = exc.errors(include_url=False, include_input=False)
    else:
        raise AssertionError("validated")
    return validation_details(errors, submitted)


@pytest.mark.parametrize(
    ("submitted", "path", "code", "message"),
    [
        ({"u": MARKER}, "u", "uuid_parsing", "Input should be a valid UUID"),
        (
            {"pet": {"kind": MARKER}},
            "pet",
            "union_tag_invalid",
            "Input tag found using 'kind' does not match any of the expected tags: 'a', 'b'",
        ),
        ({"xs": [1]}, "xs", "too_short", "List should have at least 2 items after validation"),
        ({"ys": [1, 2]}, "ys", "too_long", "List should have at most 1 item after validation"),
        ({"zs": [1, 2, 3]}, "zs", "too_long", "List should have at most 2 items after validation"),
        ({"d": MARKER}, "d", "date_from_datetime_parsing", "Input should be a valid date or datetime"),
        ({"t": MARKER}, "t", "time_parsing", "Input should be in a valid time format"),
        ({"dt": MARKER}, "dt", "datetime_from_date_parsing", "Input should be a valid datetime or date"),
        ({"td": MARKER}, "td", "time_delta_parsing", "Input should be a valid timedelta"),
        ({"j": MARKER}, "j", "json_invalid", "Invalid JSON"),
    ],
)
def test_an_input_derived_message_is_replaced(submitted: dict[str, Any], path: str, code: str, message: str) -> None:
    assert details(submitted) == {path: [{"code": code, "message": message}]}


def test_a_message_without_input_derived_text_is_kept() -> None:
    assert details({"xs": [1, "x"]}) == {
        "xs.1": [{"code": "int_parsing", "message": "Input should be a valid integer, unable to parse string as an integer"}]
    }


def test_details_without_context_still_get_value_free_messages() -> None:
    """A caller passing `include_context=False` gets the wording without the schema's part, never Pydantic's own."""
    try:
        Everything.model_validate({"pet": {"kind": MARKER}, "xs": [1], "u": MARKER})
    except ValidationError as exc:
        errors = exc.errors(include_url=False, include_context=False, include_input=False)
    found = validation_details(errors, {"pet": {"kind": MARKER}, "xs": [1], "u": MARKER})
    assert found == {
        "u": [{"code": "uuid_parsing", "message": "Input should be a valid UUID"}],
        "pet": [{"code": "union_tag_invalid", "message": "Input tag does not match any of the expected tags"}],
        "xs": [{"code": "too_short", "message": "Too few items"}],
    }


SCHEMA_SIDE = frozenset(
    {
        "class_name", "method_name", "gt", "ge", "lt", "le", "multiple_of", "min_length", "max_length", "expected_plural",
        "field_type", "pattern", "expected", "encoding", "class", "discriminator", "expected_tags", "expected_schemes",
        "expected_version", "max_digits", "decimal_places", "whole_digits", "tz_expected",
    }
)
"""Placeholders of Pydantic's message templates filled from the schema (the rule), never from the input."""

APP_OWNED = frozenset({"value_error", "assertion_error"})
"""The app's own message (a validator's `ValueError` or `assert`): not Bast's to rewrite (ruling, 2026-12-22)."""


def test_every_input_derived_placeholder_is_replaced() -> None:
    """A Pydantic upgrade adding a message that fills in text from the input fails here, not in a client's logs."""
    unreplaced = sorted(
        entry["type"]
        for entry in list_all_errors()
        if set(re.findall(r"\{(\w+)\}", entry["message_template_python"])) - SCHEMA_SIDE
        and entry["type"] not in _VALUE_FREE
        and entry["type"] not in APP_OWNED
    )
    assert unreplaced == []


def test_the_table_names_only_pydantic_types() -> None:
    assert set(_VALUE_FREE) <= {entry["type"] for entry in list_all_errors()}


def test_a_custom_error_of_a_listed_type_keeps_its_own_message() -> None:
    """Bast's (or an app's) own `PydanticCustomError` reusing a listed type, without the input-derived context, wrote
    its message itself: it is kept (a public id's "Input should be a valid Order id (a UUID)")."""
    from pydantic import field_validator
    from pydantic_core import PydanticCustomError

    class Ref(BaseModel):
        order: str

        @field_validator("order")
        @classmethod
        def check(cls, value: str) -> str:
            raise PydanticCustomError("uuid_parsing", "Input should be a valid {model} id (a UUID)", {"model": "Order"})

    try:
        Ref.model_validate({"order": MARKER})
    except ValidationError as exc:
        errors = exc.errors(include_url=False, include_input=False)
    assert validation_details(errors, {"order": MARKER}) == {
        "order": [{"code": "uuid_parsing", "message": "Input should be a valid Order id (a UUID)"}]
    }


# --- keys the caller chose, in a path (coordinator, 2026-12-22) ---------------------------------------------------

from pydantic import ConfigDict  # noqa: E402

from bast.errors import input_names  # noqa: E402


class Inner(BaseModel):
    n: int


class Person(BaseModel):
    model_config = ConfigDict(extra="forbid")

    first_name: str = Field("", alias="first-name")
    e_mail: str = Field("", validation_alias="e-mail")


class Keyed(BaseModel):
    model_config = ConfigDict(extra="forbid")

    person: Person | None = None
    people: list[Person] = []
    scores: dict[str, int] = {}
    groups: dict[str, Inner] = {}


def keyed(submitted: dict[str, Any], declared: Any = None) -> dict[str, list[FieldError]]:
    try:
        Keyed.model_validate(submitted)
    except ValidationError as exc:
        errors = exc.errors(include_url=False, include_input=False)
    else:
        raise AssertionError("validated")
    return validation_details(errors, submitted, declared=input_names(Keyed) if declared is None else declared)


def test_input_names_are_every_declared_field_and_alias_nested_ones_included() -> None:
    assert input_names(Keyed) >= {"person", "people", "scores", "groups", "first_name", "first-name", "e_mail", "e-mail", "n"}


@pytest.mark.parametrize(
    ("submitted", "path", "code"),
    [
        ({"person": {"first-name": 5}}, "person.first-name", "string_type"),  # a declared alias stays
        ({"people": [{}, {"e-mail": 5}]}, "people.1.e-mail", "string_type"),
        ({"person": {"colour": 1}}, "person.colour", "extra_forbidden"),  # an unknown key that is a name
        ({"person": {"owner@tenant.example": 1}}, "person", "extra_forbidden"),  # one that is not: its parent
        ({"person": {"a" * 65: 1}}, "person", "extra_forbidden"),
        ({"owner@tenant.example": 1}, "__root__", "extra_forbidden"),
        ({"colour": 1}, "colour", "extra_forbidden"),
        ({"scores": {"alice": "x"}}, "scores.alice", "int_parsing"),  # a mapping's key that is a name
        ({"scores": {"owner@tenant.example": "x"}}, "scores", "int_parsing"),  # one that is not: its parent
        ({"groups": {"owner@tenant.example": {"n": "x"}}}, "groups", "int_parsing"),  # nothing under it is named
    ],
)
def test_a_key_the_caller_chose_is_named_only_when_it_is_a_name(submitted: dict[str, Any], path: str, code: str) -> None:
    [(found, [entry])] = keyed(submitted).items()
    assert (found, entry["code"]) == (path, code)


def test_without_the_declared_names_every_key_must_be_a_name() -> None:
    """A caller that does not say which names the input declares gets the safe default: an alias that is not a
    GraphQL-style name is left out too."""
    assert list(keyed({"person": {"first-name": 5}}, declared=frozenset())) == ["person"]
