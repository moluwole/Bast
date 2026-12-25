"""An app whose results hold a `None` their type allows, or does not (tests/test_typed_outputs_nones.py).

It declares its model itself, so it is built with the `fresh_process` fixture."""

from dataclasses import make_dataclass
from typing import Any, Literal, TypedDict

import typing_extensions
from pydantic import JsonValue, create_model

from bast import Action, Context, Model
from bast._naming import snake_case

type MaybeOf[V] = V | None
type AliasOf[V] = V
type Tree = dict[str, Tree] | None


class Plain(TypedDict):
    value: int


MaybeRow = typing_extensions.TypeAliasType("MaybeRow", Plain | None)


class NoneNote(Model):
    """A record a mutation saves before it answers."""

    title: str

    class Meta:
        global_model = True


ALLOWED: dict[str, tuple[Any, Any]] = {
    "json": (JsonValue, None),
    "maybe": (MaybeOf[int], None),
    "literal": (int | Literal["a", None], None),
    "string_literal": (str | Literal[1, None], None),
    "json_items": (list[JsonValue], [None]),
    "maybe_items": (list[MaybeOf[int]], [None]),
    "tree": (Tree, {"a": None}),
}
"""Field types with a `None` each allows: the cases of 17tnw2bwgha."""

REFUSED: dict[str, tuple[Any, Any]] = {
    "union": (int | str, None),
    "alias": (AliasOf[int], None),
    "alias_items": (list[AliasOf[int]], [None]),
}
"""Field types with a `None` none of them allows."""


def _kinds(name: str, tp: Any, value: Any) -> dict[str, tuple[Any, Any]]:
    """A Pydantic model, a dataclass and a TypedDict with one field of the type `tp`, each with `value` in it."""
    title = name.title().replace("_", "")
    model = create_model(f"{title}Model", raw=(tp, ...))
    data = make_dataclass(f"{title}Data", [("raw", tp)])
    keys = TypedDict(f"{title}Keys", {"raw": tp})  # pyright: ignore
    return {"model": (model, model.model_construct(raw=value)), "data": (data, data(value)), "keys": (keys, {"raw": value})}


def _action(name: str, returns: Any, value: Any, saves: bool = False) -> None:
    async def handle(self: Action, ctx: Context) -> Any:
        if saves:
            await NoneNote(title=name).save()
        return value

    handle.__annotations__ = {"ctx": Context, "return": returns}
    body = {"__doc__": f"{name}.", "__module__": __name__, "policy": "public", "mutates": saves, "handle": handle}
    cls = type(name.title().replace("_", ""), (Action,), body)
    assert snake_case(cls.__name__) == name
    globals()[cls.__name__] = cls


for _name, (_tp, _value) in (ALLOWED | REFUSED).items():
    for _kind, (_cls, _held) in _kinds(_name, _tp, _value).items():
        _action(f"{_name}_{_kind}", _cls, _held)
        _action(f"save_{_name}_{_kind}", _cls, _held, saves=True)

WHOLE: dict[str, tuple[Any, Any]] = {
    "whole_maybe": (MaybeOf[Plain], None),
    "whole_alias": (MaybeRow, None),
    "whole_literal": (Plain | Literal["a", None], None),
    "whole_json": (Plain | JsonValue, None),
    "whole_union": (Plain | MaybeOf[int], None),
}
"""Whole return types that hold a result class and allow `None`."""
for _name, (_tp, _value) in WHOLE.items():
    _action(_name, _tp, _value)
