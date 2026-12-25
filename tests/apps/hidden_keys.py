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


class CloakedPlain(TypedDict):
    value: int
    token: Hidden


class CloakedRow(TypedDict, Generic[T]):
    value: T
    token: Hidden


class CloakedNewRow[X](TypedDict):
    value: X
    token: Hidden


class CloakedLaterRow(typing_extensions.TypedDict, Generic[T]):
    value: T
    token: Hidden


class CloakedRowChild(CloakedRow[int]):
    extra: int


@dataclass
class CloakedData(Generic[T]):
    value: T
    token: Hidden


class CloakedShape(BaseModel, Generic[T]):
    value: T
    token: Hidden


@dataclass
class CloakedBox(Generic[T]):
    row: T


class CloakedPair(NamedTuple):
    row: CloakedPlain
    number: int


class CloakedHolding(NamedTuple, Generic[T]):
    row: T


type CloakedAlias = CloakedRow[int]
type CloakedPlainAlias = CloakedPlain
type CloakedAliasOf[X] = CloakedRow[X]
type CloakedListOf[X] = list[X]
type CloakedWithPlain[X] = tuple[CloakedPlain, X]
type CloakedMaybeOf[X] = X | None
type CloakedMaybePlain[X] = CloakedPlain | None
CloakedLaterAlias = typing_extensions.TypeAliasType("CloakedLaterAlias", CloakedRow[int])
CloakedMaybeLater = typing_extensions.TypeAliasType("CloakedMaybeLater", CloakedRow[int] | None)
CloakedRenamed: Any = NewType("CloakedRenamed", CloakedPlain)  # pyright: ignore

KEYS: Any = {"value": 1, "token": "LEAK"}
FORMS: dict[str, tuple[Any, Any]] = {
    "plain": (CloakedPlain, KEYS),
    "generic": (CloakedRow[int], KEYS),
    "generic_open": (CloakedRow, KEYS),
    "generic_new": (CloakedNewRow[int], KEYS),
    "generic_later": (CloakedLaterRow[int], KEYS),
    "generic_child": (CloakedRowChild, {**KEYS, "extra": 2}),
    "generic_in_generic": (CloakedRow[CloakedRow[int]], {"value": KEYS, "token": "LEAK"}),
    "listed": (list[CloakedRow[int]], [KEYS]),
    "keyed": (dict[str, CloakedRow[int]], {"a": KEYS}),
    "paired": (tuple[CloakedRow[int], int], (KEYS, 1)),
    "sequence": (Sequence[CloakedRow[int]], [KEYS]),
    "mapping": (Mapping[str, CloakedRow[int]], {"a": KEYS}),
    "optional": (CloakedRow[int] | None, KEYS),
    "union": (CloakedRow[int] | str, KEYS),
    "annotated": (Annotated[CloakedRow[int], "a note"], KEYS),
    "alias": (CloakedAlias, KEYS),
    "alias_plain": (CloakedPlainAlias, KEYS),
    "alias_generic": (CloakedAliasOf[int], KEYS),
    "alias_list": (CloakedListOf[CloakedRow[int]], [KEYS]),
    "alias_inside": (CloakedWithPlain[int], (KEYS, 1)),
    "alias_later": (CloakedLaterAlias, KEYS),
    "new_type": (CloakedRenamed, KEYS),
    "data": (CloakedData[int], CloakedData(1, "LEAK")),
    "boxed": (CloakedBox[CloakedRow[int]], CloakedBox(KEYS)),
    "shape": (CloakedShape[int], CloakedShape[int](value=1, token="LEAK")),
    "named_tuple": (CloakedPair, CloakedPair(KEYS, 1)),
    "named_tuple_generic": (CloakedHolding[CloakedRow[int]], CloakedHolding(KEYS)),
    "paged": (Page[CloakedRow[int]], Page([KEYS], None)),
    "paged_optional": (Page[CloakedPlain | None], Page([KEYS, None], None)),
    "paged_lists": (Page[list[CloakedPlain]], Page([[KEYS]], None)),
    "numbered": (OffsetPage[CloakedRow[int]], OffsetPage([KEYS], 1, 1, 1, False)),
    "listed_pages": (list[Page[CloakedPlain]], [Page([KEYS], None)]),
}
"""A name, the return annotation and the value answered: it holds a visible `1` and a hidden `LEAK`."""

R = CloakedRow[int]
NONES: dict[str, tuple[Any, Any]] = {
    "none_optional": (R | None, None),
    "none_alias": (CloakedMaybeOf[R], None),
    "none_alias_plain": (CloakedMaybePlain[int], None),
    "none_alias_later": (CloakedMaybeLater, None),
    "none_json": (R | JsonValue, None),
    "none_literal": (R | Literal["a", None], None),
    "none_alias_in_union": (R | CloakedMaybeOf[int], None),
    "none_listed": (list[CloakedMaybeOf[R]], [None]),
    "none_listed_later": (list[CloakedMaybeLater], [None]),
    "none_listed_json": (list[R | JsonValue], [None]),
    "none_keyed": (dict[str, CloakedMaybeOf[R]], {"a": None}),
    "none_keyed_json": (dict[str, R | JsonValue], {"a": None}),
}
"""Return annotations that allow a `None`, each with one."""


class CloakedGuarded(TypedDict, Generic[T]):
    value: T
    maybe: HiddenIf
    masked: Masked
    secret: SecretStr


@dataclass
class CloakedGuardedData(Generic[T]):
    value: T
    maybe: HiddenIf
    masked: Masked
    secret: SecretStr


class CloakedGuardedPair(NamedTuple):
    row: CloakedGuarded[int]


GUARDS: Any = {"value": 1, "maybe": "LEAK", "masked": "LEAK", "secret": SecretStr("LEAK")}
GUARDED: dict[str, tuple[Any, Any]] = {
    "guarded_keys": (CloakedGuarded[int], GUARDS),
    "guarded_data": (CloakedGuardedData[int], CloakedGuardedData(**GUARDS)),
    "guarded_pair": (CloakedGuardedPair, CloakedGuardedPair(GUARDS)),
}


class CloakedVault(Model):
    title: str
    code: str = field(hidden=True)

    class Meta:
        global_model = True


class CloakedKeeps(TypedDict, Generic[T]):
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


class KeepCloakedVault(Action):
    """A record in a generic row."""

    policy = "public"
    mutates = True
    tool = True

    async def handle(self, ctx: Context) -> CloakedKeeps[CloakedVault]:
        vault = CloakedVault(title="seen", code="LEAK")
        await vault.save()
        return {"item": vault}


class SaveWrongRow(Action):
    """Saves a record, then answers a value that is not what it declares."""

    policy = "public"
    mutates = True
    tool = True

    async def handle(self, ctx: Context) -> CloakedRow[int]:
        await CloakedVault(title="saved", code="LEAK").save()
        wrong: Any = {"value": "not a number", "token": "LEAK"}
        return wrong
