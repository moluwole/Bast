"""OAuth's own rules: off costs nothing, its tokens are read by the MCP door alone, and its engine imports are named.

- `bast.oauth` is not loaded at module level outside itself: with the feature off, no app imports it.
- Only the named modules import `bast.oauth` at all, in any way (`OAUTH_IMPORTERS`). An OAuth token acts through `/mcp`
  only, so no other door may reach the code that reads one. The accounts and organizations modules reach
  `bast.oauth.accounts` alone, to delete a person's connections.
- The modules that speak SQLAlchemy or Starlette are named in `test_engines.py`, and the others (`clients`, which
  fetches a client's document, above all) are refused there.

Each rule is also run against planted violations (`fixtures/oauth_tree`, or edges written here), so none passes
vacuously. See `tests/architecture/__init__.py`: do not edit these rules to make a change pass.
"""

from collections.abc import Iterable
from pathlib import Path

import pytest

from tests.architecture._bast import bast_imports, describe, is_under
from tests.architecture._imports import ImportEdge, Kind
from tests.architecture._rules import engine_imports_outside
from tests.architecture.test_engines import SQLALCHEMY, STARLETTE

FIXTURES = Path(__file__).resolve().parent / "fixtures"

# module -> what of `bast.oauth` it may import.
OAUTH_IMPORTERS: dict[str, tuple[str, ...]] = {
    "bast.modules.oauth": ("bast.oauth",),  # installs the feature
    "bast.mcp.door": ("bast.oauth.metadata", "bast.oauth.step"),  # the 401 sign-in challenge
    "bast.auth.actions": ("bast.oauth.accounts",),  # a soft-deleted user's connections go
    "bast.organizations.actions": ("bast.oauth.accounts",),  # a removed member's connections go
    "bast.organizations.models": ("bast.oauth.accounts",),  # a soft-deleted membership's connections go
}

OAUTH_SQLALCHEMY = ("oauth.accounts", "oauth.authorize", "oauth.consent", "oauth.step", "oauth.token")
OAUTH_STARLETTE = ("oauth.authorize", "oauth.metadata", "oauth.step", "oauth.token")
PLANTED = tuple(p.stem for p in sorted((FIXTURES / "oauth_tree" / "oauth").glob("*.py")) if p.stem != "__init__")
ENGINE_RULES = [("sqlalchemy", SQLALCHEMY, OAUTH_SQLALCHEMY), ("starlette", STARLETTE, OAUTH_STARLETTE)]


def loaded_at_module_level(edges: Iterable[ImportEdge]) -> list[ImportEdge]:
    """Every module-level import of `bast.oauth` by a module outside it."""
    return [
        e for e in edges if e.kind == "module" and is_under(e.target, "bast.oauth") and not is_under(e.source, "bast.oauth")
    ]


def misplaced_imports(edges: Iterable[ImportEdge]) -> list[ImportEdge]:
    """Every import of `bast.oauth`, of any kind, that `OAUTH_IMPORTERS` does not name."""
    outside = [e for e in edges if is_under(e.target, "bast.oauth") and not is_under(e.source, "bast.oauth")]
    return [e for e in outside if not is_under(e.target, *OAUTH_IMPORTERS.get(e.source, ()))]


def _edge(source: str, target: str, kind: Kind = "function") -> ImportEdge:
    return ImportEdge(source, target, names=(), kind=kind, line=1)


def test_oauth_is_not_loaded_unless_the_feature_is_on() -> None:
    assert [describe(e) for e in loaded_at_module_level(bast_imports())] == []


def test_a_module_level_import_of_oauth_is_found() -> None:
    planted = [_edge("bast.app", "bast.oauth.models", "module"), _edge("bast.app", "bast.oauth.models")]
    assert loaded_at_module_level(planted) == planted[:1]


def test_only_the_named_modules_import_oauth() -> None:
    assert [describe(e) for e in misplaced_imports(bast_imports())] == []


def test_every_named_importer_still_imports_what_it_is_named_for() -> None:
    edges = list(bast_imports())
    stale = [
        (source, target)
        for source, targets in OAUTH_IMPORTERS.items()
        for target in targets
        if not any(e.source == source and is_under(e.target, target) for e in edges)
    ]
    assert stale == [], f"these no longer import it: remove them from OAUTH_IMPORTERS: {stale}"


def test_a_door_or_an_unnamed_part_of_oauth_is_refused() -> None:
    allowed = _edge("bast.mcp.door", "bast.oauth.step")
    refused = [_edge("bast.rest", "bast.oauth.step"), _edge("bast.auth.actions", "bast.oauth.token")]
    assert misplaced_imports([allowed, *refused]) == refused


@pytest.mark.parametrize(("engine", "allowed", "expected"), ENGINE_RULES, ids=["sqlalchemy", "starlette"])
def test_the_engine_lists_accept_the_named_oauth_modules_and_refuse_the_rest(
    engine: str, allowed: tuple[str, ...], expected: tuple[str, ...]
) -> None:
    named = tuple(m for m in allowed if is_under(m, "oauth"))
    assert sorted(named) == sorted(expected)
    found = engine_imports_outside(engine, named, root=FIXTURES, package="oauth_tree")
    assert sorted(Path(v.source).stem for v in found) == [m for m in PLANTED if f"oauth.{m}" not in expected]
