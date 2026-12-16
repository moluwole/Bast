"""Typed outputs: the shape check is compiled once per declared type into one plan, run as a checker generated
per class (`ShapeCheck.fast`, the predicate every result goes through) and, only once it refused a value, as the
interpreted walk that says where (`ShapeCheck.slow`). Both run the one plan, so they always agree (Vera L4)."""

from dataclasses import dataclass, field
from typing import Annotated, Any, Literal, NotRequired, TypedDict

import pytest
from pydantic import BaseModel, Field

from bast.output_types import ShapeCheck, shape_check
from bast.serialization import ResultMismatch
from tests.test_typed_outputs import a_record, store  # noqa: F401  # pyright: ignore[reportUnusedImport]  (store: a fixture)


class Leaf(BaseModel):
    sku: str
    qty: int
    note: str | None = None


class Branch(BaseModel):
    title: str
    leaves: list[Leaf]
    maybe: Leaf | None = None
    tags: set[str] = set()
    pairs: tuple[int, ...] = ()
    by_name: dict[str, Leaf] = {}
    nested: list[list[Leaf | None]] = []
    gone: str = Field(default="x", exclude=True)
    sometimes: str | int = Field(default="s", exclude_if=lambda value: value == "skip")
    child: "Branch | None" = None


class Keys(TypedDict):
    name: str
    count: NotRequired[int]
    leaf: Leaf
    hidden: Annotated[str, Field(exclude=True)]


Odd = TypedDict("Odd", {"class": int, "a-b": list[Leaf]})


@dataclass
class Plain:
    title: str
    keys: list[Keys] = field(default_factory=list[Keys])
    odd: "Odd | None" = None


def leaf(**changes: Any) -> Leaf:
    values: dict[str, Any] = {"sku": "s", "qty": 1, "note": None} | changes
    return Leaf.model_construct(**values)


def branch(**changes: Any) -> Branch:
    values: dict[str, Any] = {
        "title": "t", "leaves": [leaf()], "maybe": None, "tags": {"a"}, "pairs": (1,), "by_name": {}, "nested": [],
        "gone": "x", "sometimes": "s", "child": None,
    }
    return Branch.model_construct(**(values | changes))


@dataclass
class Statuses:
    """`Literal` positions: one of the literal's values, of its type (Shadow LOW-1, round 3)."""

    status: Literal["open", "shut"]
    level: Literal[1, 2]
    maybe: Literal["x"] | None = None
    many: list[Literal["open", "shut"]] = field(default_factory=list[Literal["open", "shut"]])


def statuses(**changes: Any) -> Statuses:
    values: dict[str, Any] = {"status": "open", "level": 1, "maybe": None, "many": ["shut"]} | changes
    return Statuses(**values)


CASES: list[tuple[Any, list[Any]]] = [
    (Branch, [
        branch(), branch(title=None), branch(leaves=None), branch(leaves=(leaf(),)), branch(leaves=[None]),
        branch(leaves=[leaf(sku=None)]), branch(leaves=[leaf(note=None)]), branch(maybe=leaf(qty=None)),
        branch(maybe={"sku": "s"}), branch(tags=None), branch(tags=["a"]), branch(pairs=[1]), branch(pairs=None),
        branch(by_name={"k": leaf(sku=None)}), branch(by_name={"k": None}), branch(by_name=None),
        branch(nested=[[None, leaf()]]), branch(nested=[[leaf(qty=None)]]), branch(nested=[(leaf(),)]),
        branch(gone=None), branch(sometimes=None), branch(sometimes="skip"), branch(child=branch()),
        branch(child=branch(child=branch(title=None))), {"title": "t"}, None, 3,
    ]),
    (Keys, [
        {"name": "n", "leaf": leaf(), "hidden": "h"}, {"name": "n", "leaf": leaf()}, {"leaf": leaf()},
        {"name": None, "leaf": leaf()}, {"name": "n", "count": None, "leaf": leaf()}, {"name": "n", "leaf": None},
        {"name": "n", "leaf": leaf(qty=None)}, {"name": "n", "leaf": {"sku": "s"}}, leaf(), None,
    ]),
    (list[Keys] | None, [None, [], [{"name": "n", "leaf": leaf()}], [None], ({"name": "n", "leaf": leaf()},)]),
    (Plain, [
        Plain("t"), Plain(None), Plain("t", keys=[{"name": "n", "leaf": leaf()}]),  # pyright: ignore[reportArgumentType]
        Plain("t", keys=[{"leaf": leaf()}]), Plain("t", odd={"class": 1, "a-b": []}),  # pyright: ignore[reportArgumentType]
        Plain("t", odd={"class": None, "a-b": []}), Plain("t", odd={"class": 1, "a-b": [leaf(sku=None)]}),  # pyright: ignore[reportArgumentType]
        Plain("t", odd={"class": 1}),  # pyright: ignore[reportArgumentType]
    ]),
    (Statuses, [
        statuses(), statuses(status="ajar"), statuses(status=None), statuses(status=object()), statuses(level=True),
        statuses(level=None), statuses(maybe=None), statuses(maybe="x"), statuses(maybe="y"), statuses(many=["open", "ajar"]),
    ]),
]


@pytest.mark.parametrize(("declared", "values"), CASES, ids=lambda item: getattr(item, "__name__", None) or "values")
def test_the_generated_checker_and_the_walk_agree(declared: Any, values: list[Any]) -> None:
    check = shape_check(declared)
    assert isinstance(check, ShapeCheck)
    assert check.fast.__code__.co_filename == "<bast.output_types shape check>"
    refused_some = accepted_some = False
    for value in values:
        try:
            check.fast(value)
        except Exception as exc:  # noqa: BLE001
            fast_refused: bool = type(exc).__name__ == "_Failed"
            assert fast_refused, exc
        else:
            fast_refused = False
        try:
            check.slow(value)
        except Exception as exc:  # noqa: BLE001
            slow_refused: bool = type(exc).__name__ == "_Refused"
            assert slow_refused, exc
        else:
            slow_refused = False
        assert fast_refused == slow_refused, value
        if fast_refused:
            refused_some = True
            with pytest.raises(ResultMismatch, match="The result does not match its declared type"):
                check(value)
        else:
            accepted_some = True
            check(value)
    assert refused_some and accepted_some


def test_a_record_position_is_an_instance_check(store: Any) -> None:
    class Holds(BaseModel):
        record: store  # pyright: ignore[reportInvalidTypeForm]
        records: list[store]  # pyright: ignore[reportInvalidTypeForm]

    check = shape_check(Holds)
    assert check is not None
    record = a_record(store)
    check(Holds.model_construct(record=record, records=[record]))
    for bad, where in (({"id": 1}, "record"), (None, "record")):
        with pytest.raises(ResultMismatch, match=f"at {where}$"):
            check(Holds.model_construct(record=bad, records=[]))
    with pytest.raises(ResultMismatch, match=r"at records\[1\]$"):
        check(Holds.model_construct(record=record, records=[record, {"id": 1}]))


def test_nothing_to_check_is_none() -> None:
    assert shape_check(int | None) is None
    assert shape_check(Any) is None


def test_a_str_or_int_enum_member_is_one_of_a_literals_values() -> None:
    """A `StrEnum` or `IntEnum` member equal to a literal's `str` or `int` value is accepted, as Pydantic accepts
    it; `True` is still not `1`, nor `1` `True` (Cody L1, round 4)."""
    from enum import IntEnum, StrEnum

    from bast.serialization import JsonRenderer

    class Shade(StrEnum):
        A = "a"
        B = "b"

    class Rank(IntEnum):
        ONE = 1

    class Picks(TypedDict):
        shade: Literal["a", 1]
        rank: Literal["a", 1]
        flag: Literal[True]

    render = JsonRenderer(Picks)
    assert render({"shade": Shade.A, "rank": Rank.ONE, "flag": True}) == b'{"shade":"a","rank":1,"flag":true}'
    for bad in ({"shade": Shade.B}, {"rank": True}, {"flag": 1}, {"rank": 1.0}):
        with pytest.raises(ResultMismatch):
            render({"shade": "a", "rank": 1, "flag": True} | bad)
