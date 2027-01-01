"""A result GraphQL types by what its Python type allows: a field or a list item that may be `None` is nullable
(17tnw2bwg0v). Arguments and input fields keep their types."""

import dataclasses
import enum
import re
from typing import Annotated, Any, Literal, TypedDict, TypeVar

import pytest
import typing_extensions
from pydantic import BaseModel, Field, JsonValue, RootModel, computed_field, create_model

from bast import Action, BigInt, Context
from bast.actions import spec_for
from bast.errors import ConfigurationError
from bast.graphql import build_schema

type MaybeOf[V] = V | None
type Same[V] = V
type Tree = dict[str, "Tree"] | None
type Branch = dict[str, "Branch"] | int
type Deep[V] = Same[V | int]
type Written = "int | None"
type Unknown[V] = V | Missing  # noqa: F821  (a name that cannot be resolved)
Json = typing_extensions.TypeAliasType("Json", "dict[str, Json] | None")
T = TypeVar("T")
Limited = TypeVar("Limited", int, str)
Bound = TypeVar("Bound", bound=int)


class Root(RootModel[int | None]):
    pass


class FullRoot(RootModel[int]):
    pass


class Later(RootModel["Name | None"]):
    """Its type is read before `Name` exists."""


Name = int


class Selfish(RootModel["Selfish | int"]):
    pass


class Ping(RootModel["Pong | int"]):
    pass


class Pong(RootModel["Ping | str"]):
    pass


class Level(enum.Enum):
    NONE = None
    HIGH = 1


class Size(enum.IntEnum):
    BIG = 1


NULLABLE: list[Any] = [
    Any,
    object,
    int | str | None,
    Annotated[int | str | None, Field(description="either")],
    Literal["a", None],
    int | Literal["a", None],
    dict[str, int] | list[int] | None,
    BigInt | str | None,
    JsonValue,
    MaybeOf[int],
    Tree,
    Root,
    Level,
    None,
    T,
    Same[Same[Any]],
    Same[Same[int | str | None]],
    Deep[None],
    Written,
    Json,
    Later,
    Unknown[int],
]
"""Types that allow `None` (or whose value can be `null`), none of them the `X | None` of one type."""
KNOWN_NULLABLE = [tp for tp in NULLABLE if getattr(tp, "__origin__", None) is not Unknown]
REQUIRED: list[Any] = [
    int,
    int | str,
    dict[str, Any],
    dict[str, int | None],
    tuple[int | None, int],
    Literal["a", "b"],
    Literal["a", 1],
    BigInt | str,
    Same[int],
    Same[Same[int]],
    Deep[str],
    Limited,
    Bound,
    Selfish,
    Ping,
    Pong,
    Branch,
    FullRoot,
    Size,
]
"""Types that do not, some with `None` inside."""


def sdl(returns: Any, takes: Any = int) -> str:
    async def handle(self: Any, ctx: Context, given: Any) -> Any:
        raise NotImplementedError

    handle.__annotations__ = {"ctx": Context, "given": takes, "return": returns}
    action = type("Answer", (Action,), {"__doc__": "Answer.", "__module__": __name__, "policy": "public", "handle": handle})
    return str(build_schema([spec_for(action)]))


def type_of(text: str, field: str) -> str:
    """The GraphQL type of the one field or argument called `field`."""
    [found] = re.findall(rf"\b{field}(?:\([^)]*\))?: ([^\s,)]+)", text)
    return found


@pytest.mark.parametrize("tp", NULLABLE, ids=str)
def test_a_field_whose_type_allows_none_is_nullable(tp: Any) -> None:
    assert type_of(sdl(create_model("Out", value=(tp, ...))), "value") == "JSON"


@pytest.mark.parametrize("tp", REQUIRED, ids=str)
def test_a_field_whose_type_does_not_stays_non_null(tp: Any) -> None:
    assert type_of(sdl(create_model("Out", value=(tp, ...))), "value").endswith("!")


@pytest.mark.parametrize("tp", NULLABLE, ids=str)
def test_a_list_item_that_may_be_none_is_nullable(tp: Any) -> None:
    out = create_model("Out", value=(list[tp], ...), inner=(list[list[tp]], ...))
    text = sdl(out)
    assert (type_of(text, "value"), type_of(text, "inner")) == ("[JSON]!", "[[JSON]!]!")


@pytest.mark.parametrize("tp", [list[Unknown[int]], list[list[Unknown[int]]]], ids=str)
def test_a_list_of_an_alias_that_names_nothing_is_refused_where_it_is_returned_whole(tp: Any) -> None:
    """It may name a type with a serializer, so it cannot be known how to send it (17tnw2bwghq)."""
    with pytest.raises(ConfigurationError, match="Unknown, which cannot be read"):
        sdl(tp)


@pytest.mark.parametrize("tp", KNOWN_NULLABLE, ids=str)
def test_a_list_returned_whole_has_nullable_items(tp: Any) -> None:
    assert type_of(sdl(list[tp]), "answer") == "[JSON]"


@pytest.mark.parametrize("tp", KNOWN_NULLABLE, ids=str)
def test_a_list_of_lists_returned_whole_has_nullable_items(tp: Any) -> None:
    assert type_of(sdl(list[list[tp]]), "answer") == "[[JSON]!]"


@pytest.mark.parametrize("tp", REQUIRED, ids=str)
def test_other_list_items_stay_non_null(tp: Any) -> None:
    assert type_of(sdl(list[tp]), "answer").endswith("!]")


def test_a_dataclass_typeddict_and_computed_field_follow_the_same_rule() -> None:
    @dataclasses.dataclass
    class Data:
        one: Any
        two: int | str

    class Keys(TypedDict):
        three: Any
        four: int | str

    class Computed(BaseModel):
        data: Data
        keys: Keys

        @computed_field
        @property
        def five(self) -> Any:
            return None

    text = sdl(Computed)
    assert {name: type_of(text, name) for name in ("one", "two", "three", "four", "five")} == {
        "one": "JSON", "two": "JSON!", "three": "JSON", "four": "JSON!", "five": "JSON",
    }


@pytest.mark.parametrize("tp", NULLABLE, ids=str)
def test_input_fields_keep_their_types(tp: Any) -> None:
    text = sdl(int, create_model("In", value=(tp, ...), many=(list[tp], ...)))
    assert (type_of(text, "value"), type_of(text, "many")) == ("JSON!", "[JSON!]!")


@pytest.mark.parametrize("tp", NULLABLE, ids=str)
def test_arguments_keep_their_types(tp: Any) -> None:
    assert type_of(sdl(int, tp), "given") == "JSON!"
