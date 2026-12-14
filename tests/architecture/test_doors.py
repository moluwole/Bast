"""Every door runs actions through the pipeline, and none reaches the data layer on its own.

A door is where a call comes in: it must run the action through `bast.doors.run_served` (authentication,
organization scoping, the policy check and audit, the same for every door), and must not import
SQLAlchemy, the database layer (`bast.database`) or model persistence (`bast.models.persistence`)
itself. Every import counts. The push side of GraphQL subscriptions opens its own contexts too, so the
same data-layer rule covers it. See `tests/architecture/__init__.py`: do not edit these rules to make a
change pass.
"""

import ast
from pathlib import Path

import pytest

from bast import _EXPORTS  # pyright: ignore[reportPrivateUsage]  # where each public name lives

from tests.architecture._bast import bast_imports, bast_modules, describe, is_under
from tests.architecture._imports import dynamic_imports
from tests.architecture._rules import SRC

# Each door module, with the `via` it serves actions as.
DOORS = frozenset(
    {
        "bast.rest",  # via="rest"
        "bast.graphql",  # via="graphql"
        "bast.mcp.door",  # via="tool"
        "bast.realtime.connection",  # via="websocket"
        "bast.views.pages",  # via="page"
    }
)

# Not doors (no action runs through them), but they open contexts of their own (via="websocket") to
# check and push subscriptions, so they keep out of the data layer just the same.
PUSH_SIDE = frozenset({"bast._graphql_subscriptions", "bast.realtime.runtime", "bast.realtime.graphql_ws"})

DATA_LAYER = ("sqlalchemy", "bast.database", "bast.models.persistence")

# (door, module, name): each the only name that door may take from that module, and why.
EXCEPTIONS = {
    ("bast.graphql", "bast.models.persistence", "load_related"): (
        "relation fields load through the model layer's batched loader, in a context for the same actor "
        "and organization as the parent field, scoped like Target.query() (organization filter, then "
        "the actor's policy scopes), and each loaded value is then checked against the get/list policy"
    ),
    ("bast.graphql", "bast.database.session", "is_statement_timeout"): (
        "tells a statement the database stopped at its bound from other errors, to answer it as one"
    ),
    ("bast.graphql", "sqlalchemy.exc", "DBAPIError"): (
        "the exception type is_statement_timeout inspects, caught around a relation load"
    ),
    ("bast.realtime.runtime", "sqlalchemy", "select"): (
        "the existence check behind a lost subscription: read as the system, read-only; it only tells the "
        "record's own subscribers whether it was deleted or they lost sight of it"
    ),
}

# The only modules that may import the database layer or model persistence at all (any import kind), so
# a helper module cannot carry the data layer into a door. Packages cover their modules.
DATABASE_IMPORTERS = (
    "bast.database",
    "bast.models",
    "bast.app",
    "bast.audit",
    "bast.auth.actions",
    "bast.cache.invalidation",
    "bast.cli",
    "bast.graphql",  # the named EXCEPTIONS above, and nothing else
    "bast.modules.database",
    "bast.notifications.sending",
    "bast.organizations.actions",
    "bast.testing.database",
    "bast.testing.pytest",
)
PERSISTENCE_IMPORTERS = ("bast.models", "bast.graphql")  # bast.graphql: load_related only (EXCEPTIONS)

# Files that import a module whose name is computed at runtime, how many such calls each makes, and why.
# A computed name hides its import from every rule here, so each one is reviewed: a new one fails, in a
# new file or as an extra call in a listed one (a change to a listed call is left to code review). A
# literal name outside Bast (an optional extra's package) is fine where its engine rule allows it; a
# literal Bast name never is (import it normally).
DYNAMIC_EXCEPTIONS = {
    "bast/__init__.py": (1, "the lazy public names: each loads the module _EXPORTS names for it"),
    "bast/app.py": (2, "the app's own packages (Bast(modules=...)), imported with every module in them"),
    "bast/cli.py": (1, "the app named on the command line (module:attr)"),
    "bast/config.py": (1, "the app's config package: every config/<name>.py, through load_config_module"),
    "bast/modules/__init__.py": (3, "a feature's module definition and the Bast packages it declares"),
    "bast/storage/s3.py": (1, "the HTTP library's error type, for whichever of aiohttp or httpx is installed"),
    "bast/testing/pytest.py": (1, "the app factory named in the pytest options (module:function)"),
}


def test_every_door_exists() -> None:
    assert sorted((DOORS | PUSH_SIDE) - bast_modules()) == []


def test_every_door_runs_actions_through_run_served() -> None:
    serving = {
        e.source
        for e in bast_imports()
        if e.target == "bast.doors" and "run_served" in e.names and e.kind == "module"
    }
    assert sorted(DOORS - serving) == []


def _allowed(source: str, target: str, names: tuple[str, ...]) -> bool:
    return bool(names) and all((source, target, name) in EXCEPTIONS for name in names)


def test_no_door_or_push_side_module_reaches_the_data_layer() -> None:
    reaching = [
        describe(e)
        for e in bast_imports()
        if e.source in DOORS | PUSH_SIDE
        and is_under(e.target, *DATA_LAYER)
        and not _allowed(e.source, e.target, e.names)
    ]
    assert reaching == []


def test_every_exception_is_still_needed() -> None:
    taken = {(e.source, e.target, n) for e in bast_imports() if e.kind != "type_checking" for n in e.names}
    stale = sorted(set(EXCEPTIONS) - taken)
    assert stale == [], f"the code no longer needs these exceptions: remove them from EXCEPTIONS: {stale}"


def _takes_pipeline(name: str) -> bool:
    """Whether `from bast import <name>` gives the pipeline: the module, a lazy export of it, or `*`."""
    return name in ("pipeline", "*") or _EXPORTS.get(name) == "bast.pipeline"


def test_no_door_reaches_the_pipeline_around_its_middleware() -> None:
    # run_served runs run_action inside the installed action middleware (rate limits among it); a door
    # that imported bast.pipeline in any form could call run_action without it.
    reaching = [
        describe(e)
        for e in bast_imports()
        if e.source in DOORS | PUSH_SIDE
        and (
            is_under(e.target, "bast.pipeline")
            or (e.target == "bast" and any(_takes_pipeline(n) for n in e.names))
        )
    ]
    assert reaching == []


def test_no_door_loads_modules_by_hand() -> None:
    # importlib, builtins and sys reach modules by name (import_module through a variable, getattr,
    # sys.modules, find_spec): a door has no reason to, so none may import them at all.
    loading = [
        describe(e)
        for e in bast_imports()
        if e.source in DOORS | PUSH_SIDE and is_under(e.target, "importlib", "builtins", "sys", "os")
    ]
    assert loading == []


RUNNERS = frozenset({"exec", "eval", "compile", "__builtins__", "__import__"})


def test_no_door_runs_code_from_strings() -> None:
    # exec("from bast.pipeline import run_action") or __builtins__.__import__ would import unseen.
    found: list[str] = []
    for module in sorted(DOORS | PUSH_SIDE):
        path = SRC / Path(*module.split("."))
        path = path / "__init__.py" if path.is_dir() else path.with_suffix(".py")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Name) and node.id in RUNNERS:
                found.append(f"{module}:{node.lineno} uses {node.id}")
    assert found == []


@pytest.mark.parametrize(
    ("layer", "allowed"),
    [("bast.database", DATABASE_IMPORTERS), ("bast.models.persistence", PERSISTENCE_IMPORTERS)],
)
def test_only_the_named_modules_import_the_data_layer(layer: str, allowed: tuple[str, ...]) -> None:
    importers = {e.source for e in bast_imports() if is_under(e.target, layer) and not is_under(e.source, layer)}
    assert sorted(m for m in importers if not is_under(m, *allowed)) == []
    stale = [m for m in allowed if m != layer and not any(is_under(i, m) for i in importers)]
    assert stale == [], f"these no longer import {layer}: remove them from its list: {stale}"


def test_no_bast_module_is_imported_by_a_computed_or_literal_name() -> None:
    files = sorted((SRC / "bast").rglob("*.py"))
    assert len(files) > 100
    computed: dict[str, int] = {}
    named: list[str] = []
    for path in files:
        where = path.relative_to(SRC).as_posix()
        for call in dynamic_imports(path.read_text(encoding="utf-8")):
            if call.literal is None:
                computed[where] = computed.get(where, 0) + 1
            elif call.literal.split(".")[0] == "bast":
                named.append(f"{where}:{call.line} imports {call.literal!r} by name")
    assert named == []
    expected = {where: count for where, (count, _) in DYNAMIC_EXCEPTIONS.items()}
    assert computed == expected, "a computed import was added or removed: review it, then update the list"
