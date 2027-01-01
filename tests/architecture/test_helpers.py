"""The helper modules stay small: `bast.money` and `bast.validation` import only Bast's errors and problems, and
the standard library.

They are pure functions and values that an app, a model and a door all use, so they must not pull in the
database, a door, or an engine. Both running and type-only imports count.
See `tests/architecture/__init__.py`: do not edit these rules to make a change pass.
"""

import sys

from tests.architecture._bast import ENGINES, bast_imports, bast_modules, describe, is_under

HELPERS = ("bast.money", "bast.validation")
ALLOWED = frozenset({"bast.errors", "bast.problems"})


def test_every_helper_module_exists() -> None:
    assert sorted(set(HELPERS) - bast_modules()) == []


def test_a_helper_imports_only_errors_and_problems_inside_bast() -> None:
    importing = [
        describe(e)
        for e in bast_imports()
        if e.source in HELPERS and is_under(e.target, "bast") and e.target not in ALLOWED
    ]
    assert importing == []


def test_a_helper_imports_no_engine() -> None:
    importing = [describe(e) for e in bast_imports() if e.source in HELPERS and is_under(e.target, *ENGINES)]
    assert importing == []


def test_a_helper_imports_only_the_standard_library_outside_bast() -> None:
    importing = [
        describe(e)
        for e in bast_imports()
        if e.source in HELPERS
        and not is_under(e.target, "bast")
        and e.target.partition(".")[0] not in sys.stdlib_module_names
    ]
    assert importing == []
