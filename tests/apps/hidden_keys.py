"""An app (`database`, `mcp`, `realtime`, `cache`) whose actions return a result class with a hidden key, in each form a
return annotation may take (tests/test_hidden_keys.py, 17tnw2bwghf). Every hidden value is `LEAK`.

It declares its model itself, so it is built with the `fresh_process` fixture."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Annotated, Any, Generic, Literal, NamedTuple, NewType, TypedDict, TypeVar

import typing_extensions
from pydantic import BaseModel, Field, JsonValue, PlainSerializer, SecretStr

from bast import Action, Context, Model, OffsetPage, Page, field
from bast.cache import Cached

T = TypeVar("T")
Hidden = Annotated[str, Field(exclude=True)]
HiddenIf = Annotated[str, Field(exclude_if=lambda value: value == "LEAK")]
Masked = Annotated[str, PlainSerializer(lambda value: "***")]


class Plain(TypedDict):
    value: int
    token: Hidden


class Row(TypedDict, Generic[T]):
    value: T
    token: Hidden


class NewRow[X](TypedDict):
    value: X
    token: Hidden


class LaterRow(typing_extensions.TypedDict, Generic[T]):
    value: T
    token: Hidden


class RowChild(Row[int]):
    extra: int


@dataclass
class Data(Generic[T]):
    value: T
    token: Hidden


class Shape(BaseModel, Generic[T]):
    value: T
    token: Hidden


@dataclass
class Box(Generic[T]):
    row: T


class Pair(NamedTuple):
    row: Plain
    number: int


class Holding(NamedTuple, Generic[T]):
    row: T


type Alias = Row[int]
type PlainAlias = Plain
type AliasOf[X] = Row[X]
type ListOf[X] = list[X]
type WithPlain[X] = tuple[Plain, X]
type MaybeOf[X] = X | None
type MaybePlain[X] = Plain | None
LaterAlias = typing_extensions.TypeAliasType("LaterAlias", Row[int])
MaybeLater = typing_extensions.TypeAliasType("MaybeLater", Row[int] | None)
Renamed: Any = NewType("Renamed", Plain)  # pyright: ignore

KEYS: Any = {"value": 1, "token": "LEAK"}
FORMS: dict[str, tuple[Any, Any]] = {
    "plain": (Plain, KEYS),
    "generic": (Row[int], KEYS),
    "generic_open": (Row, KEYS),
    "generic_new": (NewRow[int], KEYS),
    "generic_later": (LaterRow[int], KEYS),
    "generic_child": (RowChild, {**KEYS, "extra": 2}),
    "generic_in_generic": (Row[Row[int]], {"value": KEYS, "token": "LEAK"}),
    "listed": (list[Row[int]], [KEYS]),
    "keyed": (dict[str, Row[int]], {"a": KEYS}),
    "paired": (tuple[Row[int], int], (KEYS, 1)),
    "sequence": (Sequence[Row[int]], [KEYS]),
    "mapping": (Mapping[str, Row[int]], {"a": KEYS}),
    "optional": (Row[int] | None, KEYS),
    "union": (Row[int] | str, KEYS),
    "annotated": (Annotated[Row[int], "a note"], KEYS),
    "alias": (Alias, KEYS),
    "alias_plain": (PlainAlias, KEYS),
    "alias_generic": (AliasOf[int], KEYS),
    "alias_list": (ListOf[Row[int]], [KEYS]),
    "alias_inside": (WithPlain[int], (KEYS, 1)),
    "alias_later": (LaterAlias, KEYS),
    "new_type": (Renamed, KEYS),
    "data": (Data[int], Data(1, "LEAK")),
    "boxed": (Box[Row[int]], Box(KEYS)),
    "shape": (Shape[int], Shape[int](value=1, token="LEAK")),
    "named_tuple": (Pair, Pair(KEYS, 1)),
    "named_tuple_generic": (Holding[Row[int]], Holding(KEYS)),
    "paged": (Page[Row[int]], Page([KEYS], None)),
    "paged_optional": (Page[Plain | None], Page([KEYS, None], None)),
    "paged_lists": (Page[list[Plain]], Page([[KEYS]], None)),
    "numbered": (OffsetPage[Row[int]], OffsetPage([KEYS], 1, 1, 1, False)),
    "listed_pages": (list[Page[Plain]], [Page([KEYS], None)]),
}
"""A name, the return annotation and the value answered: it holds a visible `1` and a hidden `LEAK`."""

R = Row[int]
NONES: dict[str, tuple[Any, Any]] = {
    "none_optional": (R | None, None),
    "none_alias": (MaybeOf[R], None),
    "none_alias_plain": (MaybePlain[int], None),
    "none_alias_later": (MaybeLater, None),
    "none_json": (R | JsonValue, None),
    "none_literal": (R | Literal["a", None], None),
    "none_alias_in_union": (R | MaybeOf[int], None),
    "none_listed": (list[MaybeOf[R]], [None]),
    "none_listed_later": (list[MaybeLater], [None]),
    "none_listed_json": (list[R | JsonValue], [None]),
    "none_keyed": (dict[str, MaybeOf[R]], {"a": None}),
    "none_keyed_json": (dict[str, R | JsonValue], {"a": None}),
}
"""Return annotations that allow a `None`, each with one."""


class Guarded(TypedDict, Generic[T]):
    value: T
    maybe: HiddenIf
    masked: Masked
    secret: SecretStr


@dataclass
class GuardedData(Generic[T]):
    value: T
    maybe: HiddenIf
    masked: Masked
    secret: SecretStr


class GuardedPair(NamedTuple):
    row: Guarded[int]


GUARDS: Any = {"value": 1, "maybe": "LEAK", "masked": "LEAK", "secret": SecretStr("LEAK")}
GUARDED: dict[str, tuple[Any, Any]] = {
    "guarded_keys": (Guarded[int], GUARDS),
    "guarded_data": (GuardedData[int], GuardedData(**GUARDS)),
    "guarded_pair": (GuardedPair, GuardedPair(GUARDS)),
}


class Vault(Model):
    title: str
    code: str = field(hidden=True)

    class Meta:
        global_model = True


class Keeps(TypedDict, Generic[T]):
    item: T


def _action(name: str, returns: Any, value: Any, **options: Any) -> None:
    async def handle(self: Action, ctx: Context) -> Any:
        return value

    handle.__annotations__ = {"ctx": Context, "return": returns}
    body = {"__doc__": f"{name}.", "__module__": __name__, "policy": "public", "mutates": False, "tool": True, "handle": handle}
    type(name.title().replace("_", ""), (Action,), body | options)  # declaring it registers it


for _name, (_tp, _value) in (FORMS | NONES | GUARDED).items():
    _action(_name, _tp, _value)
for _name, (_tp, _value) in FORMS.items():
    _action(f"cached_{_name}", _tp, _value, tool=True, cached=Cached(ttl=60))


class KeepVault(Action):
    """A record in a generic row."""

    policy = "public"
    mutates = True
    tool = True

    async def handle(self, ctx: Context) -> Keeps[Vault]:
        vault = Vault(title="seen", code="LEAK")
        await vault.save()
        return {"item": vault}


class SaveWrong(Action):
    """Saves a record, then answers a value that is not what it declares."""

    policy = "public"
    mutates = True
    tool = True

    async def handle(self, ctx: Context) -> Row[int]:
        await Vault(title="saved", code="LEAK").save()
        wrong: Any = {"value": "not a number", "token": "LEAK"}
        return wrong
