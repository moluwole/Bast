"""The soft delete and stamps modules stay in their layers.

`bast.models.soft_delete` is a models-layer mixin: inside Bast it imports only the models layer, Bast's errors and
its settings, never auth. `bast.auth.stamps` names `User`, so it lives in auth, and imports only the models layer,
auth's own models and Bast's errors. Neither imports an engine: the query filter is built in `bast.models.query`.
Both running and type-only imports count.
See `tests/architecture/__init__.py`: do not edit these rules to make a change pass.
"""

import pytest

from tests.architecture._bast import ENGINES, bast_imports, bast_modules, describe, is_under

SOFT_DELETE = "bast.models.soft_delete"
STAMPS = "bast.auth.stamps"

_stamps_pending = pytest.mark.xfail(strict=True, reason="bast.auth.stamps arrives in Task 4")


def _outside(source: str, *allowed: str) -> list[str]:
    return [
        describe(e)
        for e in bast_imports()
        if e.source == source and is_under(e.target, "bast") and not is_under(e.target, *allowed)
    ]


def test_the_soft_delete_module_exists() -> None:
    assert SOFT_DELETE in bast_modules()


@_stamps_pending
def test_the_stamps_module_exists() -> None:
    assert STAMPS in bast_modules()


def test_soft_delete_imports_only_models_errors_and_settings_inside_bast() -> None:
    assert _outside(SOFT_DELETE, "bast.models", "bast.errors", "bast.settings") == []


def test_stamps_import_only_models_auth_models_and_errors_inside_bast() -> None:
    assert _outside(STAMPS, "bast.models", "bast.auth.models", "bast.errors") == []


def test_neither_module_imports_an_engine() -> None:
    importing = [
        describe(e) for e in bast_imports() if e.source in (SOFT_DELETE, STAMPS) and is_under(e.target, *ENGINES)
    ]
    assert importing == []
