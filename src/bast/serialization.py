"""Turning action results into JSON: what every door sends back.

`to_jsonable` converts a result into plain JSON values (dict, list, str, int, float, bool, None):

- a `Model` through its output model (`Model.output_model()`), so only declared fields leave;
- a `Page` as `{"items": [...], "next_cursor": ...}`;
- `Decimal` as a string (no float rounding); `datetime` as ISO-8601 with its offset, UTC as `Z`
  (a naive datetime is taken to be UTC); `date` as ISO-8601;
- a pydantic `BaseModel` via `model_dump(mode="json")`, and a dataclass instance through
  `TypeAdapter(type(value))`; a record held in either dumps through its output model;
- dicts (string keys), lists and tuples recursively.

Anything else is a `TypeError`: a result the framework does not know how to show is a bug, never
something to guess at (`repr` could leak internals).

`to_python` is the same conversion for a page template (`bast.views`): the same fields leave (a model's output
model, so never a hidden field, also for a record held in a `BaseModel` or a dataclass), but `Decimal`,
`datetime` and `date` stay as they are, for a template to format.
"""

import re
from collections.abc import Callable
from dataclasses import is_dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Final, cast

import orjson
from pydantic import BaseModel, TypeAdapter
from pydantic_core import PydanticSerializationError

from bast._lazy import is_model_instance, page_class

if TYPE_CHECKING:
    from bast.actions import ActionSpec
    from bast.models.base import Model
    from bast.models.query import Page


def to_jsonable(value: object) -> Any:
    """`value` as plain JSON values; `TypeError` for anything not listed in the module docstring."""
    if value is None or isinstance(value, bool | int | float | str):
        return value
    # Models and pages exist only once the model layer is loaded; the kernel never imports it.
    if is_model_instance(value):
        return type(value).output_model().model_validate(value).model_dump(mode="json")
    page_type = page_class()
    if page_type is not None and isinstance(value, page_type):
        page = cast("Page[Model]", value)
        return {"items": _models(page.items), "next_cursor": page.next_cursor}
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return _datetime(value)
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if _is_dataclass_instance(value):
        return _dataclass_adapter(type(value)).dump_python(value, mode="json")
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in cast(dict[object, object], value).items():
            if not isinstance(key, str):
                raise TypeError(f"Cannot serialize a dict key of type {type(key).__name__}")
            out[key] = to_jsonable(item)
        return out
    if isinstance(value, list | tuple):
        return [to_jsonable(item) for item in cast(list[object] | tuple[object, ...], value)]
    raise TypeError(f"Cannot serialize a value of type {type(value).__name__}")


def to_python(value: object) -> Any:
    """`value` as `to_jsonable` gives it, except that `Decimal`, `datetime` and `date` values are kept (a model
    dumped in python mode): what a page's `run` hands its template. `TypeError` for anything `to_jsonable` refuses."""
    if value is None or isinstance(value, bool | int | float | str | Decimal | date):
        return value
    if is_model_instance(value):
        return type(value).output_model().model_validate(value).model_dump(mode="python")
    page_type = page_class()
    if page_type is not None and isinstance(value, page_type):
        page = cast("Page[Model]", value)
        if not page.items:
            return {"items": [], "next_cursor": page.next_cursor}
        model = _one_model(page.items)
        if model is None:
            items = [to_python(item) for item in page.items]
        else:
            adapter = model.output_list_adapter()
            items = adapter.dump_python(adapter.validate_python(page.items, from_attributes=True), mode="python")
        return {"items": items, "next_cursor": page.next_cursor}
    if isinstance(value, BaseModel):
        return _held_records(value.model_dump(mode="python"))
    if _is_dataclass_instance(value):
        return _held_records(_dataclass_adapter(type(value)).dump_python(value, mode="python"))
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in cast(dict[object, object], value).items():
            if not isinstance(key, str):
                raise TypeError(f"Cannot serialize a dict key of type {type(key).__name__}")
            out[key] = to_python(item)
        return out
    if isinstance(value, list | tuple):
        return [to_python(item) for item in cast(list[object] | tuple[object, ...], value)]
    raise TypeError(f"Cannot serialize a value of type {type(value).__name__}")


# Each dataclass keeps its adapter in its own `__dict__`, built on first use: the class and its adapter
# go away together (a cache keyed by the class would keep the class alive through the adapter). A class
# that refuses the attribute gets a new adapter on each use.
_ADAPTER_ATTR: Final = "__bast_type_adapter__"


def _is_dataclass_instance(value: object) -> bool:
    return is_dataclass(value) and not isinstance(value, type)


def _dataclass_adapter(cls: type) -> "TypeAdapter[Any]":
    adapter = cls.__dict__.get(_ADAPTER_ATTR)  # this class's own, never a base dataclass's
    if adapter is None:
        adapter = TypeAdapter(cls)
        try:
            setattr(cls, _ADAPTER_ATTR, adapter)
        except (AttributeError, TypeError):  # a class that refuses new attributes: used uncached
            pass
    return cast("TypeAdapter[Any]", adapter)


def _held_records(value: Any) -> Any:
    """A python-mode dump with each record it holds (python mode keeps a record itself) replaced by
    `to_python(record)`, its output model's fields; every other value as it is."""
    if is_model_instance(value):
        return to_python(value)
    if isinstance(value, dict):
        return {key: _held_records(item) for key, item in cast(dict[Any, Any], value).items()}
    if isinstance(value, list):
        return [_held_records(item) for item in cast(list[Any], value)]
    if isinstance(value, tuple):
        return tuple(_held_records(item) for item in cast(tuple[Any, ...], value))
    return value


def _one_model(items: "list[Model]") -> "type[Model] | None":
    """The model of every item, if they are all records of one model (a page from a query always
    is; a page built by hand may hold anything, and is then written item by item)."""
    first = items[0]
    if not is_model_instance(first):
        return None
    model = type(first)
    return model if all(type(item) is model for item in items) else None


def _models(items: "list[Model]") -> list[Any]:
    """A page's records as JSON values: one validation and one dump for the whole list (the same
    output as `to_jsonable` on each record)."""
    if not items:
        return []
    model = _one_model(items)
    if model is None:
        return [to_jsonable(item) for item in items]
    adapter = model.output_list_adapter()
    return adapter.dump_python(adapter.validate_python(items, from_attributes=True), mode="json")


def dumps(value: object) -> bytes:
    """`value` encoded as JSON bytes: the same bytes as `orjson.dumps(to_jsonable(value))`.

    A record, or a page of records of one model, is written by its output model straight to JSON
    (no intermediate dicts, as `to_jsonable` builds); anything else goes through `to_jsonable`.
    """
    if is_model_instance(value):
        adapter = type(value).output_adapter()
        return adapter.dump_json(adapter.validate_python(value, from_attributes=True))
    page = _page_json(value)
    if page is not None:
        return page
    if isinstance(value, BaseModel):  # what `to_jsonable` gives one (a record and a page are not BaseModels)
        return orjson.dumps(value.model_dump(mode="json"))
    return orjson.dumps(to_jsonable(value))


_EXPECTED: Final = re.compile(r"Expected `([^`]{1,200})`")
_GOT: Final = re.compile(r"input_type=([A-Za-z_][\w.]{0,200})")


class ResultMismatch(TypeError):
    """An action's result does not match its declared return type. Its message names types only, never a
    value: the doors log it as an internal error."""


def result_mismatch(output_type: Any, exc: PydanticSerializationError) -> ResultMismatch:
    """`exc` (Pydantic refusing to dump a value as `output_type`) as a `ResultMismatch` naming only the
    declared type and the types Pydantic expected and got; Pydantic's own message holds the value."""
    message = str(exc)
    expected = ", ".join(dict.fromkeys(_EXPECTED.findall(message))) or "?"
    got = ", ".join(dict.fromkeys(_GOT.findall(message))) or "?"
    return ResultMismatch(f"The result does not match its declared type {output_type!r}: expected {expected}, got {got}")


class JsonRenderer:
    """An action result as the JSON of its declared return type: `TypeAdapter(output_type).dump_json`.

    Only the declared fields leave (a TypedDict key the class does not declare is dropped, a missing
    `NotRequired` key stays missing), and a record held anywhere in it dumps through its output model.
    A value that does not match the declared type (a dict where a Pydantic model or a dataclass is
    declared, a leaf of the wrong type) is refused with a `ResultMismatch` rather than dumped by
    inference, which would send its undeclared keys; an instance of a subclass dumps the declared
    fields only. Build one per action (see `renderer_for`), not per call."""

    __slots__ = ("adapter", "output_type")

    def __init__(self, output_type: Any) -> None:
        self.output_type: Any = output_type
        self.adapter: TypeAdapter[Any] = TypeAdapter(output_type)

    def __call__(self, value: object) -> bytes:
        try:
            return self.adapter.dump_json(value, warnings="error")
        except PydanticSerializationError as exc:
            raise result_mismatch(self.output_type, exc) from None

    def __repr__(self) -> str:
        return f"JsonRenderer({self.output_type!r})"


def renderer_for(output_type: Any) -> Callable[[object], bytes]:
    """How a door that sends JSON renders an action declared to return `output_type`: a `JsonRenderer` when
    the annotation mentions an object output class (a Pydantic model, a dataclass or a TypedDict; see
    `bast.output_types`), else `dumps` itself, so every other result is sent as it always was. A new
    `JsonRenderer` is built on each call: call it once per action."""
    from bast.output_types import contains_object_output  # on use: the kernel takes no feature module at import

    return JsonRenderer(output_type) if contains_object_output(output_type) else dumps


_renderers: dict[str, tuple["ActionSpec", Callable[[object], bytes]]] = {}


def renderer_of(spec: "ActionSpec") -> Callable[[object], bytes]:
    """The renderer (see `renderer_for`) of `spec`'s declared return type, built once per spec: for the doors
    that hold no route of their own (tools, WebSocket). Kept by action name, so it never outgrows the
    registry; a name declared again (a test's registry reset) builds a new one."""
    held = _renderers.get(spec.name)
    if held is not None and held[0] is spec:
        return held[1]
    render = renderer_for(spec.output_type)
    _renderers[spec.name] = (spec, render)
    return render


def _page_json(value: object) -> bytes | None:
    """A page of records of one model as JSON bytes, written by the output model; else None."""
    page_type = page_class()
    if page_type is None or not isinstance(value, page_type):
        return None
    page = cast("Page[Model]", value)
    model = _one_model(page.items) if page.items else None
    if model is None:
        return None
    adapter = model.output_list_adapter()
    items = adapter.dump_json(adapter.validate_python(page.items, from_attributes=True))
    return b'{"items":' + items + b',"next_cursor":' + orjson.dumps(page.next_cursor) + b"}"


def _datetime(value: datetime) -> str:
    aware = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    text = aware.isoformat()
    # The same spelling pydantic uses for model output: UTC as "Z".
    return text[:-6] + "Z" if text.endswith("+00:00") else text
