"""The public API shows no engine: `bast/__init__.py` imports none, and no exported name is, or is built
on, an engine class.

See `tests/architecture/__init__.py`: do not edit these rules to make a change pass.
"""

import inspect
from types import ModuleType
from typing import cast

import bast
from tests.architecture._bast import ENGINES, bast_imports, describe, is_under


def test_the_package_root_imports_no_engine() -> None:
    root = [e for e in bast_imports() if e.source == "bast"]
    assert root, "the scan found no imports in bast/__init__.py"
    assert [describe(e) for e in root if is_under(e.target, *ENGINES)] == []


def _engine_modules(value: object) -> set[str]:
    modules = {type(value).__module__}
    if isinstance(value, ModuleType):
        modules.add(value.__name__)
    elif isinstance(getattr(value, "__module__", None), str):
        modules.add(cast(str, getattr(value, "__module__")))  # a function, or an instance's class
    if isinstance(value, type):
        modules |= {klass.__module__ for klass in inspect.getmro(value)}
        modules |= {klass.__module__ for klass in inspect.getmro(type(value))}  # the metaclass
    return {m for m in modules if is_under(m, *ENGINES)}


def test_no_exported_name_is_built_on_an_engine_class() -> None:
    assert len(bast.__all__) > 40  # every export is checked, not a few
    leaks = {name: _engine_modules(getattr(bast, name)) for name in bast.__all__}
    assert {name: modules for name, modules in leaks.items() if modules} == {}
