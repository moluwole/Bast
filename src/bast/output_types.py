"""Which action results are object outputs, and the GraphQL type name a class asks for.

An object output is a class whose instances an action may return as a typed result: a Pydantic model
(not a Bast `Model`, not a `RootModel`), a dataclass, or a TypedDict. Every door reads its fields; the
GraphQL door gives it a named object type.

This module imports no engine: it is the kernel's view of object outputs.
"""

import typing
from collections.abc import Callable
from dataclasses import fields, is_dataclass
from typing import Any, Literal, cast

from bast._lazy import is_model_class, page_class
from bast.errors import ConfigurationError


def graphql_name[C: type](name: str) -> Callable[[C], C]:
    """A class decorator naming the GraphQL type a result class becomes: `@graphql_name("CreateWarehouseResult")`.

    Without it the type is named after the class. `ConfigurationError` when `name` is not a string."""
    if not isinstance(name, str):  # pyright: ignore[reportUnnecessaryIsInstance]  (a check for untyped callers)
        raise ConfigurationError(f"graphql_name takes the type name as a string, got {name!r}")

    def decorate(cls: C) -> C:
        setattr(cls, "__bast_graphql_name__", name)  # noqa: B010
        return cls

    return decorate


def is_typeddict(tp: Any) -> bool:
    """`typing.is_typeddict`, also for `typing_extensions.TypedDict` classes (a different class on
    some Pythons): both are `dict` subclasses that know their required keys."""
    return isinstance(tp, type) and issubclass(tp, dict) and hasattr(cast(object, tp), "__required_keys__")


def is_object_output(tp: Any) -> bool:
    """Whether `tp` is an object output class: a Pydantic model that is not a Bast model nor a
    `RootModel`, a dataclass (not a `Page`, which every door shows as a page), or a TypedDict. A class
    only, never an instance or a generic alias."""
    if not isinstance(tp, type):
        return False
    if is_model_class(tp) or _is_page(tp):
        return False
    if is_typeddict(tp) or is_dataclass(tp):
        return True
    from pydantic import BaseModel, RootModel  # lazy: the kernel's import of this module costs nothing

    return issubclass(tp, BaseModel) and not issubclass(tp, RootModel)


def _is_page(tp: Any) -> bool:
    page = page_class()
    return page is not None and (tp is page or typing.get_origin(tp) is page)


def contains_object_output(tp: Any) -> bool:
    """Whether the annotation `tp` mentions an object output class anywhere: at its root, in a union, in
    `Annotated`, or in the arguments of `list`, `tuple`, `dict` and other generics. A `Page` and a Bast
    model are not looked into: they render as they always have."""
    if is_object_output(tp):
        return True
    if is_model_class(tp) or _is_page(tp) or typing.get_origin(tp) is Literal:
        return False
    if typing.get_origin(tp) is typing.Annotated:
        return contains_object_output(typing.get_args(tp)[0])
    return any(contains_object_output(arg) for arg in typing.get_args(tp))


def object_field_types(cls: Any) -> list[Any] | None:
    """The annotations of an object class's fields: a Pydantic model's fields and computed fields, a
    dataclass's fields, a TypedDict's keys (a `NotRequired` key as `NotRequired[...]`). None for a dataclass
    or TypedDict whose annotations cannot be resolved: a caller that must be sure what it holds (the cache)
    then assumes the worst."""
    from pydantic import BaseModel  # lazy: the kernel's import of this module costs nothing

    if isinstance(cls, type) and issubclass(cls, BaseModel):
        computed = [info.return_type for info in cls.model_computed_fields.values()]
        return [info.annotation for info in cls.model_fields.values()] + computed
    plain = cast(type, cls)
    try:
        hints = typing.get_type_hints(plain, include_extras=True)
    except (NameError, TypeError):  # a forward reference that names nothing, or an annotation that is not a type
        return None
    if is_dataclass(plain):
        return [hints.get(item.name, item.type) for item in fields(plain)]
    return list(hints.values())
