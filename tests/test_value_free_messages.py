"""No `validation_error` message repeats what the caller sent (17tnw2bu3tv): Pydantic's messages whose template holds
text taken from the input (a character of a UUID, the tag sent, the length sent, a parser's note on the input) are
replaced by Bast's value-free wording, on every door (`bast.errors.validation_details`)."""

import datetime
import re
import uuid
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo

import pytest
from pydantic import Base64Bytes, BaseModel, ByteSize, Field, ImportString, Json, ValidationError, field_validator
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


def pydantics_own_templates() -> list[tuple[str, str]]:
    """Every `PydanticCustomError(type, template, ...)` in the installed `pydantic` package (its Python layer, not in
    pydantic_core's catalogue): the type and the template, where both are written out."""
    import ast
    import pathlib

    import pydantic

    found: list[tuple[str, str]] = []
    for path in pathlib.Path(pydantic.__file__).parent.rglob("*.py"):
        if "v1" in path.relative_to(pathlib.Path(pydantic.__file__).parent).parts:
            continue  # pydantic.v1 is not what Bast validates with
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call) or len(node.args) < 2:
                continue
            name = node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", "")
            kind, template = node.args[0], node.args[1]
            if name == "PydanticCustomError" and isinstance(kind, ast.Constant) and isinstance(template, ast.Constant):
                found.append((str(kind.value), str(template.value)))
    return found


PYDANTIC_SCHEMA_SIDE = frozenset({"max_val", "type_name"})
"""Placeholders of pydantic's own templates filled from the schema or the input's type, never its value: a color's
range, the type a `Sequence` refuses."""


def test_pydantics_own_messages_with_input_derived_text_are_replaced() -> None:
    """A message of pydantic's Python layer (`zoneinfo_str`, `byte_size_unit`, `import_error`, `base64_decode`, an
    email's reason) is outside pydantic_core's catalogue: a pydantic upgrade adding one that fills in the input fails
    here."""
    templates = pydantics_own_templates()
    assert ("zoneinfo_str", "invalid timezone: {value}") in templates  # the scan finds them
    unreplaced = sorted(
        {
            (kind, template)
            for kind, template in templates
            if set(re.findall(r"\{(\w+)\}", template)) - SCHEMA_SIDE - PYDANTIC_SCHEMA_SIDE
            and kind not in _VALUE_FREE
            and template != "value is not a valid email address: {reason}"  # replaced by its prefix (`_message`)
        }
    )
    assert unreplaced == []


def test_the_table_names_only_pydantic_types() -> None:
    own = {kind for kind, _template in pydantics_own_templates()}
    assert set(_VALUE_FREE) <= {entry["type"] for entry in list_all_errors()} | own


class Pydantics(BaseModel):
    tz: ZoneInfo | None = None
    size: ByteSize | None = None
    path: ImportString[Any] | None = None
    blob: Base64Bytes | None = None


@pytest.mark.parametrize(
    ("submitted", "path", "code", "message"),
    [
        ({"tz": MARKER}, "tz", "zoneinfo_str", "Input should be a valid IANA time zone"),
        ({"size": f"12 {MARKER}"}, "size", "byte_size_unit", "Could not interpret the byte unit"),
        ({"path": MARKER}, "path", "import_error", "Invalid python path"),
        ({"blob": "a"}, "blob", "base64_decode", "Base64 decoding error"),
    ],
)
def test_pydantics_own_input_derived_message_is_replaced(
    submitted: dict[str, Any], path: str, code: str, message: str
) -> None:
    with pytest.raises(ValidationError) as raised:
        Pydantics.model_validate(submitted)
    errors = raised.value.errors(include_url=False, include_input=False)
    result = validation_details(errors, submitted)
    assert result == {path: [FieldError(code=code, message=message)]}
    assert MARKER not in repr(result)


def test_an_emails_reason_is_not_told() -> None:
    """email-validator's reason can quote the address (pydantic passes it through as `value_error`)."""
    from pydantic_core import PydanticCustomError

    class Mail(BaseModel):
        to: str

        @field_validator("to")
        @classmethod
        def check(cls, value: str) -> str:
            reason = f"The part after the @-sign is not valid. It should have a period: {value}"
            raise PydanticCustomError("value_error", "value is not a valid email address: {reason}", {"reason": reason})

    with pytest.raises(ValidationError) as raised:
        Mail.model_validate({"to": f"{MARKER}@x"})
    result = validation_details(raised.value.errors(include_url=False, include_input=False), {"to": "..."})
    assert result == {"to": [FieldError(code="value_error", message="value is not a valid email address")]}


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


# --- review round 1: union branch labels, aliases behind dataclasses, TypedDicts and `type` aliases --------------

import dataclasses as _dataclasses  # noqa: E402
from typing import TypedDict  # noqa: E402

import pydantic.dataclasses  # noqa: E402
from pydantic import AfterValidator  # noqa: E402


@pydantic.dataclasses.dataclass
class Card:
    card_name: str = Field("", alias="card-name")


class Row(TypedDict, total=False):
    row_name: Annotated[str, Field(alias="row-name")]


type Rows = list[Person]

import typing_extensions  # noqa: E402

class Tagged(BaseModel):
    te_name: str = Field("", alias="te-name")


Aliased = typing_extensions.TypeAliasType("Aliased", Tagged)


@_dataclasses.dataclass
class Plain:
    plain_name: str = Field("", alias="plain-name")


def _same(value: Inner) -> Inner:
    return value


class Shapes(BaseModel):
    u: dict[str, int] | str | None = None
    f: Annotated[Inner, AfterValidator(_same)] | int | None = None
    card: Card | None = None
    row: Row | None = None
    rows: Rows = []
    te: Aliased | None = None
    plain: Plain | None = None


def shaped(submitted: dict[str, Any]) -> dict[str, list[FieldError]]:
    try:
        Shapes.model_validate(submitted)
    except ValidationError as exc:
        errors = exc.errors(include_url=False, include_input=False)
    else:
        raise AssertionError("validated")
    return validation_details(errors, submitted, declared=input_names(Shapes))


def test_input_names_reach_dataclasses_typeddicts_and_type_aliases() -> None:
    assert input_names(Shapes) >= {"card", "row", "rows", "card-name", "row-name", "first-name", "e-mail"}
    assert _dataclasses.is_dataclass(Card)


@pytest.mark.parametrize(
    ("submitted", "path"),
    [
        ({"u": {"alice": "x"}}, "u.alice"),  # a union's branch label (`dict[str,int]`) is not a key the caller sent
        ({"f": {"n": "x"}}, "f.n"),  # nor is `function-after[...]`
        ({"card": {"card-name": 5}}, "card.card-name"),
        ({"row": {"row-name": 5}}, "row.row-name"),
        ({"rows": [{"first-name": 5}]}, "rows.0.first-name"),
        ({"te": {"te-name": 5}}, "te.te-name"),  # typing_extensions' TypeAliasType (review round 2)
        ({"plain": {"plain-name": 5}}, "plain.plain-name"),  # a stdlib dataclass's Field alias
    ],
)
def test_a_declared_name_or_a_branch_label_keeps_the_path(submitted: dict[str, Any], path: str) -> None:
    assert path in shaped(submitted)
