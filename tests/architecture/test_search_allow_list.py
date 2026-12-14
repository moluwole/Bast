"""Search's database modules are named for their engines, and no other search module is.

Search keeps its table, its full-text SQL, the flush that writes entries, the scoped query and the migration
it writes on the app's own database, so those modules (and only those) are named in `test_engines.py`
(SQLAlchemy; Alembic for the migration alone) and in `test_doors.py` (`DATABASE_IMPORTERS`). Each rule is run
against planted imports (`fixtures/allow_list`, read as `bast`): the named modules pass, and a search module
not named (`across`, `results`, a planted one) is still refused. See `tests/architecture/__init__.py`.
"""

from pathlib import Path

import pytest

from tests.architecture._bast import bast_imports, is_under
from tests.architecture._imports import ImportEdge, scan
from tests.architecture._rules import EngineImport, engine_imports_outside
from tests.architecture.test_doors import DATABASE_IMPORTERS
from tests.architecture.test_engines import ALEMBIC, SQLALCHEMY

FIXTURES = Path(__file__).resolve().parent / "fixtures"
PLANTED = "allow_list"
PLANTED_DIR = FIXTURES / PLANTED

SEARCH_SQLALCHEMY = ("search.tables", "search.sql", "search.indexing", "search.database", "search.migration")
SEARCH_ALEMBIC = ("search.migration",)
SEARCH_DATABASE = tuple(f"bast.{m}" for m in SEARCH_SQLALCHEMY)

ENGINE_RULES = [("sqlalchemy", SQLALCHEMY, SEARCH_SQLALCHEMY), ("alembic", ALEMBIC, SEARCH_ALEMBIC)]
UNNAMED = ("across", "results", "planted")


def _search_names(allowed: tuple[str, ...], prefix: str = "") -> tuple[str, ...]:
    """The search modules a list names (the planted tree holds search only)."""
    return tuple(m for m in allowed if is_under(m, f"{prefix}search"))


def _planted_sources(violations: list[EngineImport]) -> list[str]:
    return sorted({Path(v.source).stem for v in violations})


def _database_importers_outside(edges: list[ImportEdge], allowed: tuple[str, ...]) -> list[str]:
    """`test_doors.py`'s rule: modules importing `bast.database` that the list does not cover."""
    layer = "bast.database"
    importers = {e.source for e in edges if is_under(e.target, layer) and not is_under(e.source, layer)}
    return sorted(m for m in importers if not is_under(m, *allowed))


@pytest.mark.parametrize(("engine", "allowed", "expected"), ENGINE_RULES, ids=["sqlalchemy", "alembic"])
def test_the_engine_list_names_search_s_database_modules_and_no_other(
    engine: str, allowed: tuple[str, ...], expected: tuple[str, ...]
) -> None:
    assert sorted(_search_names(allowed)) == sorted(expected), engine


def test_the_database_importers_name_search_s_database_modules_and_no_other() -> None:
    assert sorted(_search_names(DATABASE_IMPORTERS, "bast.")) == sorted(SEARCH_DATABASE)


@pytest.mark.parametrize(("engine", "allowed", "expected"), ENGINE_RULES, ids=["sqlalchemy", "alembic"])
def test_the_engine_rule_accepts_the_named_and_refuses_the_rest_of_a_planted_search(
    engine: str, allowed: tuple[str, ...], expected: tuple[str, ...]
) -> None:
    # Every planted module imports SQLAlchemy; of the named ones only `migration` imports Alembic.
    violations = engine_imports_outside(engine, _search_names(allowed), root=FIXTURES, package=PLANTED)
    assert _planted_sources(violations) == sorted(UNNAMED), (engine, expected)


def test_the_database_rule_accepts_the_named_and_refuses_the_rest_of_a_planted_search() -> None:
    refused = _database_importers_outside(scan(PLANTED_DIR, "bast"), _search_names(DATABASE_IMPORTERS, "bast."))
    assert refused == [f"bast.search.{m}" for m in sorted(UNNAMED)]


@pytest.mark.parametrize(("engine", "allowed", "expected"), ENGINE_RULES, ids=["sqlalchemy", "alembic"])
def test_bast_s_search_modules_import_the_engine_only_where_named(
    engine: str, allowed: tuple[str, ...], expected: tuple[str, ...]
) -> None:
    search_dir = str(Path(__file__).resolve().parents[2] / "src" / "bast" / "search")
    assert [v for v in engine_imports_outside(engine, allowed) if v.source.startswith(search_dir)] == []


def test_bast_s_search_modules_import_the_database_layer_only_where_named() -> None:
    refused = _database_importers_outside(list(bast_imports()), DATABASE_IMPORTERS)
    assert [m for m in refused if is_under(m, "bast.search")] == []


@pytest.mark.parametrize("module", ["bast.search.across", "bast.search.results"])
def test_other_search_modules_stay_off_every_list(module: str) -> None:
    assert not is_under(module, *(f"bast.{m}" for m in SQLALCHEMY))
    assert not is_under(module, *(f"bast.{m}" for m in ALEMBIC))
    assert not is_under(module, *DATABASE_IMPORTERS)
