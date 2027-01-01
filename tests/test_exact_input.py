"""The exact read's numbers settled for the input they are read for (`bast._json.exact_input`): a number read
exactly keeps its text (`bast._json.NumberText`) until the input's schema says what it is for. A `Decimal` gets
it from the text and never through a float; a float, an `int`, a `str` or anything else (`Any` too) gets the
float, made once; a union holding a `Decimal`, a validator that runs before the type and a strict `Decimal` get
the float that keeps the text (`JsonNumber`), as every number did before. What a client sees does not change: each
case here reads as it did when every number was read as a `JsonNumber` (the owner's ruling (b), round 5)."""

import dataclasses
import enum
import json
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Literal, TypedDict, cast

import pytest
from pydantic import AfterValidator, AliasChoices, AliasPath, BaseModel, BeforeValidator, ConfigDict, Field, RootModel, ValidationError
from pydantic import condecimal, create_model

from bast import _json
from bast.pipeline import _read_numbers  # pyright: ignore[reportPrivateUsage]
from bast.types import BigInt, Int32


class Line(BaseModel):
    amount: Decimal = Field(alias="Amount")
    rate: float = 0.0
    note: Any = None


class LooseLine(BaseModel):
    model_config = ConfigDict(extra="allow", populate_by_name=True)
    amount: Decimal = Field(alias="Amount")


class AliasExtra(BaseModel):
    model_config = ConfigDict(extra="allow")
    amount: Decimal = Field(alias="Amount")


class Paths(BaseModel):
    model_config = ConfigDict(extra="allow")
    first: Decimal = Field(Decimal(0), validation_alias=AliasPath("a", 0))
    either: Decimal = Field(Decimal(0), validation_alias=AliasChoices("b", AliasPath("c", "d")))
    plain: Decimal = Field(Decimal(0), validation_alias=AliasPath("e"))


class StrictLine(BaseModel):
    model_config = ConfigDict(strict=True)
    amount: Decimal = Decimal(0)
    rate: float = 0.0


class Tree(BaseModel):
    amount: Decimal
    children: list["Tree"] = []


class Shape(TypedDict):
    amount: Decimal
    rate: float


@dataclasses.dataclass
class Point:
    amount: Decimal
    rate: float = 0.0


class Ratio(float, enum.Enum):
    HALF = 0.5
    QUARTER = 0.25


def _seen(value: Any) -> str:
    return f"{type(value).__name__}:{value}"


TARGETS: dict[str, Any] = {
    "Decimal": Decimal,
    "float": float,
    "int": int,
    "str": str,
    "bool": bool,
    "Any": Any,
    "Decimal | None": Decimal | None,
    "float | Decimal": float | Decimal,
    "Decimal | float": Decimal | float,
    "Decimal | str": Decimal | str,
    "int | Decimal": int | Decimal,
    "int | float": int | float,
    "list[Decimal]": list[Decimal],
    "list[float]": list[float],
    "list[Any]": list[Any],
    "dict[str, Any]": dict[str, Any],
    "dict[str, Decimal]": dict[str, Decimal],
    "tuple[Decimal, float]": tuple[Decimal, float],
    "tuple[float, ...]": tuple[float, ...],
    "set[float]": set[float],
    "strict Decimal": Annotated[Decimal, Field(strict=True)],
    "condecimal": condecimal(max_digits=3, decimal_places=1),
    "Decimal > 1": Annotated[Decimal, Field(gt=1)],
    "before on float": Annotated[float, BeforeValidator(lambda v: float(len(str(v))) if isinstance(v, float) else v)],
    "before on Decimal": Annotated[Decimal, BeforeValidator(lambda v: Decimal(str(v)) * 2 if isinstance(v, float) else v)],
    "after on Any": Annotated[Any, AfterValidator(_seen)],
    "after on Decimal": Annotated[Decimal, AfterValidator(lambda v: v * 2)],
    "after on list[Any]": Annotated[list[Any], AfterValidator(lambda v: [_seen(x) for x in v])],
    "Line": Line,
    "LooseLine": LooseLine,
    "AliasExtra": AliasExtra,
    "Paths": Paths,
    "StrictLine": StrictLine,
    "Tree": Tree,
    "Shape": Shape,
    "Point": Point,
    "RootModel": RootModel[list[Decimal]],
    "BigInt": BigInt,
    "Int32": Annotated[int, Int32],
    "Literal[0.5]": Literal[0.5],
    "datetime": datetime,
    "Ratio": Ratio,
    "list[Line] | None": list[Line] | None,
}

NUMBERS = ["0.5", "0.10", "1e3", "1E+2", "-0.0", "2e-308", "1e300", "12", "18446744073709551616", "123.456e-3"]
VALUES = [
    *NUMBERS,
    "[0.5, 1.25, 7]",
    "[0.10, 2e-308]",
    '{"Amount": 0.10, "rate": 2e-308, "note": [1e3, {"x": 0.5}], "extra": 1.5}',
    '{"amount": 1e3, "Amount": 2.5, "children": [{"amount": 0.10}]}',
    '{"amount": 0.10, "rate": 0.5}',
    '[{"Amount": 0.5, "note": 1.5}]',
    '{"a": 0.5, "b": [1e3]}',
    '{"a": [0.10, 2.5], "b": 0.25, "c": {"d": 1e3}, "e": 2e-308, "f": 0.5}',
    '{"c": {"d": 0.10}, "first": 1.5}',
    '"0.5"',
    "true",
    "null",
]


def _outcome(model: type[BaseModel], raw: Any) -> str:
    try:
        validated = model.model_validate(raw)
    except ValidationError as exc:
        return "refused " + repr([(e["type"], e["loc"], e["msg"]) for e in exc.errors(include_url=False)])
    too_long = _read_numbers(validated)
    if too_long is not None:
        return f"too long {too_long!r}"
    return repr((_typed(validated.__dict__["value"]), _typed(validated.__dict__["pad"])))


def _typed(value: Any) -> Any:
    """`value` with each leaf's type named, so a float and a `Decimal` of the same value tell apart."""
    if isinstance(value, BaseModel):
        return (type(value).__name__, {k: _typed(v) for k, v in value.__dict__.items()}, _typed(value.__pydantic_extra__))
    if isinstance(value, dict):
        return {k: _typed(v) for k, v in value.items()}  # pyright: ignore[reportUnknownVariableType]
    if isinstance(value, list | tuple | set):
        return (type(value).__name__, sorted(map(repr, map(_typed, value))))  # pyright: ignore[reportUnknownArgumentType]
    if dataclasses.is_dataclass(value):
        return (type(value).__name__, _typed(dataclasses.asdict(value)))  # pyright: ignore[reportArgumentType]
    return (type(value).__name__, repr(value))


def _before(body: str) -> Any:
    """`body` read as the exact read read it before round 5: each number with a fraction or an exponent, and each
    integer past 64 bits, a `JsonNumber` keeping its text."""

    def integer(text: str) -> Any:
        value = int(text)
        return value if -(2**63) <= value <= 2**64 - 1 else _json.JsonNumber(text)

    return json.loads(body, parse_float=_json.JsonNumber, parse_int=integer)


@pytest.mark.parametrize("target", TARGETS)
def test_every_target_reads_a_number_as_it_did_when_every_number_was_a_json_number(target: str) -> None:
    model = create_model(
        "Input", __config__=ConfigDict(extra="forbid"), value=(TARGETS[target], ...), pad=(Any, None)
    )
    refused = 0
    for value in VALUES:
        body = '{"value": ' + value + ", \"pad\": 18446744073709551616}"
        expected = _outcome(model, _before(body))
        refused += expected.startswith("refused")
        read = _json.exact_input(model, _json.loads(body.encode(), exact_fractions=True))
        assert _outcome(model, read) == expected, (target, value)
    assert refused < len(VALUES) or target == "strict Decimal", "every value refused: the case reads nothing"


def test_the_exact_read_keeps_each_numbers_text_and_makes_no_float() -> None:
    found = _json.loads(b'[0.10, 2e-308, 1e300, 18446744073709551616, 7, "0.5"]', exact_fractions=True)
    assert [type(item) for item in found] == [_json.NumberText] * 4 + [int, str]
    assert found[:4] == ["0.10", "2e-308", "1e300", "18446744073709551616"]


def test_a_decimal_target_never_goes_through_a_float(monkeypatch: pytest.MonkeyPatch) -> None:
    """Neither the holder's float nor a `JsonNumber` is made for a `Decimal`, in a list, a nested model or a dict."""

    def no_float(self: object) -> float:
        raise AssertionError("a float was made")

    monkeypatch.setattr(_json.NumberText, "__float__", no_float, raising=False)
    monkeypatch.setattr(_json.JsonNumber, "__init__", no_float)
    model = create_model(
        "Input", values=(list[Decimal], ...), line=(Line, ...), by_name=(dict[str, Decimal], ...), maybe=(Decimal | None, ...)
    )
    body = b'{"values": [2e-308, 0.10, 1e300], "line": {"Amount": 9e-309}, "by_name": {"a": 1e-995}, "maybe": 5e-324}'
    validated: Any = model.model_validate(_json.exact_input(model, _json.loads(body, exact_fractions=True)))
    assert validated.values == [Decimal("2e-308"), Decimal("0.10"), Decimal("1e300")]
    assert validated.line.amount == Decimal("9e-309")
    assert validated.by_name == {"a": Decimal("1e-995")}
    assert validated.maybe == Decimal("5e-324")


@pytest.mark.parametrize("target", [list[float], list[Any], dict[str, Any], list[float | int], list[Line]])
def test_a_float_target_gets_its_float_made_once(target: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Each number read for a float (or for anything) is made a float once, from its text: all at once in Rust
    (`_FLOATS`, as `float()` makes it), or, where validation may see the number (a union), once by `float()`, as
    the `JsonNumber` it was. Neither validation nor the walk after it makes another."""
    made: list[str] = []
    bulk = _json._FLOATS  # pyright: ignore[reportPrivateUsage]

    def counted(self: str) -> float:
        made.append(self)
        return float(str.__str__(self))

    class Counting:
        def validate_json(self, data: bytes) -> list[float]:
            floats: list[float] = bulk.validate_json(data)
            made.extend(json.loads(data, parse_float=str, parse_int=str))
            return floats

    monkeypatch.setattr(_json.NumberText, "__float__", counted, raising=False)
    monkeypatch.setattr(_json, "_FLOATS", Counting())
    model = create_model("Input", values=(target, ...))
    numbers = ["2e-308", "0.5", "9e-309", "1e300", "18446744073709551616"]
    if target == list[Line]:
        numbers = [*numbers, "0.25"]
        body = '{"values": [{"Amount": 0.10, "rate": ' + '}, {"Amount": 0.10, "rate": '.join(numbers) + "}]}"
    elif target == dict[str, Any]:
        body = '{"values": {"x": [' + ", ".join(numbers) + "]}}"
    else:
        body = '{"values": [' + ", ".join(numbers) + "]}"
    read = _json.exact_input(model, _json.loads(body.encode(), exact_fractions=True))
    validated: Any = model.model_validate(read)
    assert _read_numbers(validated) is None
    assert sorted(made) == sorted(numbers)
    values: Any = validated.values
    if target == list[Line]:
        floats = [line.rate for line in values]
    else:
        floats = cast(list[Any], values["x"] if isinstance(values, dict) else values)
    assert [type(item) for item in floats] == [float] * len(numbers)
    assert floats == [float(number) for number in numbers]


def test_a_union_of_float_and_decimal_gets_the_float_as_before() -> None:
    """A union holding a `Decimal` reads the float that keeps the text, as every number was read before: Pydantic's
    smart union takes `float` for it, so `float | Decimal` gets a float, and `Decimal | str` the exact `Decimal`."""
    model = create_model("Input", a=(float | Decimal, ...), b=(Decimal | str, ...))
    read = _json.exact_input(model, _json.loads(b'{"a": 0.10, "b": 0.10}', exact_fractions=True))
    validated: Any = model.model_validate(read)
    assert type(validated.a) is float and validated.a == 0.1
    assert validated.b == Decimal("0.10") and str(validated.b) == "0.10"


def test_nothing_after_the_door_sees_a_holder() -> None:
    """The settled input holds no `NumberText` anywhere: not where the input takes anything, not under a key the
    input refuses, not in a value of the wrong shape."""
    model = create_model(
        "Input", __config__=ConfigDict(extra="forbid"), value=(Decimal, ...), values=(list[Decimal], ...), any=(Any, ...)
    )
    body = b'{"value": [0.5, {"x": 1.5}], "values": [0.5, [2.5]], "any": {"x": [1e3]}, "other": [0.25, {"y": 2e-308}]}'
    read = _json.exact_input(model, _json.loads(body, exact_fractions=True))
    holders: list[object] = []

    def find(value: Any) -> None:
        if type(value) is _json.NumberText:
            holders.append(value)
        elif isinstance(value, dict):
            for item in value.values():  # pyright: ignore[reportUnknownVariableType]
                find(item)
        elif isinstance(value, list):
            for item in value:  # pyright: ignore[reportUnknownVariableType]
                find(item)

    find(read)
    assert holders == []
    assert read["values"][0] == Decimal("0.5") and type(read["any"]["x"][0]) is float


def test_a_field_of_a_form_is_settled_for_its_own_type() -> None:
    model = create_model("Input", amount=(Decimal, ...), rate=(float, ...))
    amount = _json.exact_field(model, "amount", _json.loads(b"0.10", exact_fractions=True))
    rate = _json.exact_field(model, "rate", _json.loads(b"2e-308", exact_fractions=True))
    unknown = _json.exact_field(model, "other", _json.loads(b"[0.5]", exact_fractions=True))
    assert (type(amount), str(amount)) == (Decimal, "0.10")
    assert (type(rate), rate) == (float, 2e-308)
    assert [type(item) for item in unknown] == [float]


def test_a_multipart_json_part_is_settled_for_the_whole_input() -> None:
    """The `_json` part holds the input's own fields, so it is settled as a whole body is, not as one field."""
    from bast.uploads.multipart import BASE_FIELD, _value  # pyright: ignore[reportPrivateUsage]

    model = create_model("Input", amount=(Decimal, ...), rate=(float, ...))
    whole = _value(BASE_FIELD, '{"amount": 12345678901234567.89, "rate": 2e-308}', 64, model)
    field = _value("amount", "0.10", 64, model)
    assert (type(whole["amount"]), str(whole["amount"])) == (Decimal, "12345678901234567.89")
    assert (type(whole["rate"]), whole["rate"]) == (float, 2e-308)
    assert (type(field), str(field)) == (Decimal, "0.10")


@pytest.mark.parametrize(
    "body",
    [
        b'{"amount": 1e-99999999999999999999}',
        b'{"values": [0.5, 1e-99999999999999999999, 2.5]}',
        b'{"named": {"a": 0.5, "b": 1e-99999999999999999999}}',
    ],
    ids=["a-field", "list-fast-path", "dict-values"],
)
def test_a_number_decimal_cannot_hold_is_left_for_validation_to_refuse(body: bytes) -> None:
    """Settling never raises for a number `Decimal(text)` cannot hold (review round 5, Shadow M1): it is kept as the
    `JsonNumber` it was before, which validation refuses (`decimal_parsing`), naming no value."""
    from pydantic import ValidationError

    model = create_model(
        "Input", amount=(Decimal, Decimal(0)), values=(list[Decimal], []), named=(dict[str, Decimal], {})
    )
    read = _json.exact_input(model, _json.loads(body, exact_fractions=True))
    with pytest.raises(ValidationError) as refused:
        model.model_validate(read)
    assert [error["type"] for error in refused.value.errors()] == ["decimal_parsing"]


def test_an_overrides_extra_decimal_that_decimal_cannot_hold_is_left_for_validation_to_refuse() -> None:
    from pydantic import ValidationError

    from bast.actions import ExtraInput, _registry_snapshot, spec_for  # pyright: ignore[reportPrivateUsage]
    from bast.organizations.actions import InviteMember

    with _registry_snapshot():

        class PricedInvite(InviteMember, override=True):
            """Invite with a seat price."""

            class Extra(ExtraInput):
                seat_price: Decimal = Decimal("0")
                seat_prices: list[Decimal] = []

        model = spec_for(PricedInvite).input_model
        body = b'{"email": "a@example.com", "role": "member", "seat_price": 1e-99999999999999999999, "seat_prices": [1e-99999999999999999999]}'
        read = _json.exact_input(model, _json.loads(body, exact_fractions=True))
        with pytest.raises(ValidationError) as refused:
            model.model_validate(read)
        assert {error["type"] for error in refused.value.errors()} == {"decimal_parsing"}


@pytest.mark.parametrize("target", [Decimal | int, Decimal | str, float | Decimal, Annotated[Decimal, BeforeValidator(lambda v: v)]])
def test_numbers_validation_sees_are_counted_and_past_their_budget_refused(target: Any) -> None:
    """Each number read for a union holding a `Decimal`, or a validator before it, is a `JsonNumber` made in Python
    (review round 6, Vera H1): at most `_KEEP_MOST` of them are read, and one more is refused (`JSONTooCostly`), so
    the worst body stays within the cost bound (tests/test_json_cost.py). Pydantic decides each as before."""
    most = _json._KEEP_MOST  # pyright: ignore[reportPrivateUsage]
    listed: Any = list.__class_getitem__(target)
    model = create_model("Input", values=(listed, ...))
    at_most = b'{"values": [' + b",".join([b"0.5"] * most) + b"]}"
    read = _json.exact_input(model, _json.loads(at_most, exact_fractions=True))
    validated: Any = model.model_validate(read)
    expected = {Decimal | int: Decimal, Decimal | str: Decimal, float | Decimal: float}.get(target, Decimal)
    assert {type(value) for value in validated.values} == {expected}
    past = b'{"values": [' + b",".join([b"0.5"] * (most + 1)) + b"]}"
    with pytest.raises(_json.JSONTooCostly):
        _json.exact_input(model, _json.loads(past, exact_fractions=True))


def test_numbers_decimal_cannot_hold_count_against_the_same_budget() -> None:
    most = _json._KEEP_MOST  # pyright: ignore[reportPrivateUsage]
    model = create_model("Input", values=(list[Decimal], ...))
    past = b'{"values": [' + b",".join([b"1e-99999999999999999999"] * (most + 1)) + b"]}"
    with pytest.raises(_json.JSONTooCostly):
        _json.exact_input(model, _json.loads(past, exact_fractions=True))
    ints = b'{"values": [' + b",".join([b"7"] * (most + 1)) + b"]}"  # an integer is never counted
    assert len(_json.exact_input(create_model("Ints", values=(list[Decimal | int], ...)), _json.loads(ints, exact_fractions=True))["values"]) == most + 1
