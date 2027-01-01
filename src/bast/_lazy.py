"""The model layer as the kernel sees it: only if something else has loaded it.

The kernel never imports `bast.models` (it pulls in SQLAlchemy). Until a module that declares
models has loaded it, no value can be a `Model`, a `Page` or an `OffsetPage`, so the kernel's checks ask these
functions instead of importing the classes.
"""

import sys
from typing import TYPE_CHECKING, Any, TypeGuard

if TYPE_CHECKING:
    from bast.models.base import Model
    from bast.models.query import OffsetPage, Page


def model_class() -> "type[Model] | None":
    """`bast.models.base.Model`, if it has been loaded."""
    base = sys.modules.get("bast.models.base")
    # No `cast`: it is a real call, and these run several times per request.
    return None if base is None else base.Model  # pyright: ignore[reportAny]


def page_class() -> "type[Page[Any]] | None":
    """`bast.models.query.Page`, if it has been loaded."""
    query = sys.modules.get("bast.models.query")
    return None if query is None else query.Page  # pyright: ignore[reportAny]


def offset_page_class() -> "type[OffsetPage[Any]] | None":
    """`bast.models.query.OffsetPage`, if it has been loaded."""
    query = sys.modules.get("bast.models.query")
    return None if query is None else query.OffsetPage  # pyright: ignore[reportAny]


def is_model_instance(value: object) -> "TypeGuard[Model]":
    model = model_class()
    return model is not None and isinstance(value, model)


def is_model_class(value: object) -> "TypeGuard[type[Model]]":
    model = model_class()
    return model is not None and isinstance(value, type) and issubclass(value, model)
