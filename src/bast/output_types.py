"""Which action results are object outputs, and the GraphQL type name a class asks for.

An object output is a class whose instances an action may return as a typed result: a Pydantic model
(not a Bast `Model`, not a `RootModel`), a dataclass, or a TypedDict. Every door reads its fields; the
GraphQL door gives it a named object type.

This module imports no engine: it is the kernel's view of object outputs.
"""

from collections.abc import Callable
from dataclasses import is_dataclass
from typing import Any, cast

from bast._lazy import is_model_class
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
    `RootModel`, a dataclass, or a TypedDict. A class only, never an instance or a generic alias."""
    if not isinstance(tp, type):
        return False
    if is_model_class(tp):
        return False
    if is_typeddict(tp) or is_dataclass(tp):
        return True
    from pydantic import BaseModel, RootModel  # lazy: the kernel's import of this module costs nothing

    return issubclass(tp, BaseModel) and not issubclass(tp, RootModel)

