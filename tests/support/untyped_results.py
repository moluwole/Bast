"""Where the results of Bast's built-in actions have no declared fields (`tests/test_builtin_results.py`).

Run as a module it prints them, one a line, for every built-in there is: it imports every module of Bast, which a test process
must not do (a model or an action first imported inside a test is forgotten after it)."""

import importlib
import pkgutil
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from typing import Any, Literal, TypeAliasType, cast, get_args, get_origin

import bast
from bast.actions import ActionSpec, displaced, is_bast_action, registry
from bast.output_types import bare, is_object_output, object_fields

_PLAIN = (str, int, float, bool, Decimal, datetime, date, type(None))


def untyped(tp: Any, where: str) -> list[str]:
    """The places in the result type `tp` (named from `where`) that have neither a plain type nor declared fields."""
    tp = bare(tp)
    if isinstance(tp, TypeAliasType):
        return untyped(tp.__value__, where)
    if tp is None or tp in _PLAIN or getattr(tp, "__bast_record_ref__", False) or get_origin(tp) is Literal:
        return []
    if isinstance(tp, type) and issubclass(tp, Enum):
        return []
    if is_object_output(tp):
        fields = object_fields(tp)
        if not fields:
            return [where]
        return [found for field in fields for found in untyped(field.annotation, f"{where}.{field.name}")]
    args = get_args(tp)
    if get_origin(tp) is list:
        return untyped(args[0], f"{where}[]")
    if type(None) in args and len(args) == 2:  # `X | None`
        return [found for arg in args for found in untyped(arg, where)]
    return [where]


def builtins() -> list[ActionSpec]:
    """Every action Bast registers, with every one of its modules imported."""
    for module in pkgutil.walk_packages(cast(Any, bast).__path__, "bast."):
        if not module.name.endswith("__main__"):
            importlib.import_module(module.name)
    found = {id(spec): spec for table in (registry, displaced) for spec in table.values() if is_bast_action(spec.action_cls)}
    return list(found.values())


if __name__ == "__main__":
    for spec in builtins():
        for place in untyped(spec.output_type, spec.action_cls.__name__) or [""]:
            print(f"{spec.action_cls.__name__}\t{place}")
