"""Every door runs actions through the pipeline, and none reaches the data layer on its own.

A door is where a call comes in: it must run the action through `bast.doors.run_served` (authentication,
organization scoping, the policy check and audit, the same for every door), and must not import
SQLAlchemy, the database layer (`bast.database`) or model persistence (`bast.models.persistence`)
itself. Every import counts. See `tests/architecture/__init__.py`: do not edit these rules to make a
change pass.
"""

from tests.architecture._bast import bast_imports, describe, is_under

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

DATA_LAYER = ("sqlalchemy", "bast.database", "bast.models.persistence")

# (door, module, name): each the only name that door may take from that module, and why.
EXCEPTIONS = {
    ("bast.graphql", "bast.models.persistence", "load_related"): (
        "relation fields load through the model layer's batched loader, in a context for the same actor "
        "and organization as the parent field, scoped like Target.query() (organization filter, then "
        "the actor's policy scopes)"
    ),
    ("bast.graphql", "bast.database.session", "is_statement_timeout"): (
        "tells a statement the database stopped at its bound from other errors, to answer it as one"
    ),
    ("bast.graphql", "sqlalchemy.exc", "DBAPIError"): (
        "the exception type is_statement_timeout inspects, caught around a relation load"
    ),
}


def test_every_door_exists() -> None:
    modules = {e.source for e in bast_imports()}
    assert DOORS <= modules


def test_every_door_runs_actions_through_run_served() -> None:
    serving = {e.source for e in bast_imports() if e.target == "bast.doors" and "run_served" in e.names}
    assert sorted(DOORS - serving) == []


def _allowed(source: str, target: str, names: tuple[str, ...]) -> bool:
    return bool(names) and all((source, target, name) in EXCEPTIONS for name in names)


def test_no_door_reaches_the_data_layer() -> None:
    reaching = [
        describe(e)
        for e in bast_imports()
        if e.source in DOORS and is_under(e.target, *DATA_LAYER) and not _allowed(e.source, e.target, e.names)
    ]
    assert reaching == []


def test_every_exception_is_still_needed() -> None:
    taken = {(e.source, e.target, name) for e in bast_imports() for name in e.names}
    stale = sorted(set(EXCEPTIONS) - taken)
    assert stale == [], f"the code no longer needs these exceptions: remove them from EXCEPTIONS: {stale}"
