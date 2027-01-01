"""The checkers the rules are built on, run against planted imports (`fixtures/sample`).

A rule that cannot fail proves nothing: each test here plants the thing a rule looks for and checks the
checker finds it, or plants what a rule must ignore and checks it is ignored.
"""

from pathlib import Path

import pytest

from tests.architecture._imports import ImportEdge, cycles, dynamic_imports, scan
from tests.architecture._rules import engine_imports_outside, files_outside

SAMPLE_DIR = Path(__file__).resolve().parent / "fixtures" / "sample"
SAMPLE = "tests.architecture.fixtures.sample"


def _sample() -> list[ImportEdge]:
    return scan(SAMPLE_DIR, SAMPLE)


def _edges(source: str, target: str) -> list[ImportEdge]:
    return [e for e in _sample() if e.source == f"{SAMPLE}.{source}" and e.target == target]


def test_scan_resolves_from_package_import_submodule_to_the_submodule() -> None:
    (edge,) = _edges("a", f"{SAMPLE}.b")
    assert edge.kind == "module"


def test_scan_resolves_relative_imports() -> None:
    assert [e.kind for e in _edges("b", f"{SAMPLE}.a")] == ["module"]


def test_scan_tells_module_function_and_type_checking_imports_apart() -> None:
    assert [e.kind for e in _edges("d", f"{SAMPLE}.c")] == ["function"]
    assert [e.kind for e in _edges("d", f"{SAMPLE}.e")] == ["type_checking"]
    assert [e.kind for e in _edges("d", "json")] == ["module"]  # the `else:` of `if TYPE_CHECKING:` runs
    assert [e.kind for e in _edges("e", f"{SAMPLE}.a")] == ["module"]  # a class body runs at import time
    assert [e.kind for e in _edges("e", "sqlalchemy")] == ["function"]


def test_scan_records_the_names_imported() -> None:
    (edge,) = _edges("d", "json")
    assert edge.names == ()
    assert {e.names for e in _edges("b", SAMPLE)} == {("a",)}


def test_cycles_finds_the_module_level_cycle_only() -> None:
    # c <-> d (d's half inside a function) and d <-> e (d's half for type checking) cannot fail at import.
    assert cycles(_sample(), depth=5) == [[f"{SAMPLE}.a", f"{SAMPLE}.b"]]


def test_cycles_groups_modules_by_depth() -> None:
    # Cut to the package, every edge is inside one group: no cycle between groups.
    assert cycles(_sample(), depth=4) == []


def test_files_outside_refuses_a_module_that_does_not_exist() -> None:
    with pytest.raises(ValueError, match="no module bast.no_such_module"):
        files_outside("no_such_module")


def test_engine_rule_reports_a_planted_engine_import() -> None:
    violations = engine_imports_outside("sqlalchemy", allowed=["a"], root=SAMPLE_DIR.parent, package="sample")
    assert [v.source for v in violations] == [str(SAMPLE_DIR / "e.py")]


def test_engine_rule_passes_when_the_importer_is_allowed() -> None:
    assert engine_imports_outside("sqlalchemy", allowed=["e"], root=SAMPLE_DIR.parent, package="sample") == []


def test_engine_rule_matches_the_whole_name_only() -> None:
    # "sqlalchemy" must not match a module merely starting with it.
    assert engine_imports_outside("sqlalchem", allowed=[], root=SAMPLE_DIR.parent, package="sample") == []


def test_scan_refuses_a_relative_import_beyond_the_top_package(tmp_path: Path) -> None:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "__init__.py").write_text("")
    (tmp_path / "pkg" / "m.py").write_text("from ... import x\n")
    with pytest.raises(ValueError, match="beyond the top-level package"):
        scan(tmp_path / "pkg", "pkg")


def test_engine_rule_refuses_a_package_with_no_files(tmp_path: Path) -> None:
    (tmp_path / "empty").mkdir()
    with pytest.raises(ValueError, match="would check nothing"):
        engine_imports_outside("sqlalchemy", allowed=(), root=tmp_path, package="empty")


@pytest.mark.parametrize(
    ("source", "literal"),
    [
        ('import importlib\nimportlib.import_module("bast.database")', "bast.database"),
        ('import importlib as il\nil.import_module("bast.database")', "bast.database"),
        ('from importlib import import_module as im\nim("bast.database")', "bast.database"),
        ('import importlib\nimportlib.import_module(name="bast.database")', "bast.database"),
        ('__import__("bast.database")', "bast.database"),
        ('import builtins\nbuiltins.__import__("bast.database")', "bast.database"),
        ('import importlib\nn = "bast.database"\nimportlib.import_module(n)', None),
        ('import importlib\nimportlib.import_module("bast." + "database")', None),
        ('import importlib\nimportlib.import_module(f"{p}.session")', None),
        ('import importlib\nimportlib.import_module(".database", "bast")', None),  # relative: computed
        ('from importlib import *\nimport_module("bast.database")', "bast.database"),
    ],
)
def test_dynamic_imports_finds_every_form(source: str, literal: str | None) -> None:
    assert [call.literal for call in dynamic_imports(source)] == [literal]


def test_dynamic_imports_ignores_other_calls() -> None:
    assert dynamic_imports('import json\njson.loads("{}")\nimport_module = print\n') == []


# --- test_public_ids.py: a door parsing an id, looking a record up or building an output itself ------------

PLANTED_DOOR = """
from bast.models.schema import build_output_model


async def handle(request):
    order = await Order.find_or_fail(int(request.path_params["id"]))
    others = await Order.where(id=request.query_params["id"]).get()
    named = UUID(request.headers["x-order"])
    return build_output_model(Order).model_validate(order)
"""


def test_public_id_rule_reports_planted_id_parsing_lookups_and_builders() -> None:
    from tests.architecture.test_public_ids import id_findings, violations

    found = id_findings("bast.rest", PLANTED_DOOR)
    assert sorted((f.function, f.call) for f in found) == [
        ("handle", "UUID"),
        ("handle", "build_output_model"),
        ("handle", "find_or_fail"),
        ("handle", "int"),
        ("handle", "where(id=)"),
    ]
    assert len(violations(found, {})) == 5
    allowed = {("bast.rest", "handle", call): (1, "planted") for call in ("UUID", "build_output_model", "find_or_fail", "int")}
    assert [v.split(" calls ")[1] for v in violations(found, allowed)] == ["where(id=)"]
    twice = id_findings("bast.rest", "def f(a, b):\n    return int(a) + int(b)\n")
    assert len(violations(twice, {("bast.rest", "f", "int"): (1, "planted: one allowed")})) == 1


def test_public_id_rule_ignores_the_resolver_and_other_calls() -> None:
    from tests.architecture.test_public_ids import id_findings

    through_the_resolver = (
        "from bast.models.ids import load_record, parse_path_id\n"
        "async def handle(model, text):\n"
        "    record = await load_record(model, parse_path_id(model, text))\n"
        "    return await model.where(name=text).first(), str(record.id)\n"
    )
    assert id_findings("bast.rest", through_the_resolver) == []


def test_public_id_rule_reports_a_door_without_a_walk() -> None:
    from tests.architecture.test_public_ids import unwalked

    assert unwalked({"bast.rest", "bast.new_door"}, {"bast.rest"}) == ["bast.new_door"]
    assert unwalked({"bast.rest"}, {"bast.rest", "bast.old_door"}) == []


PLANTED_ACTION = """
async def handle(self, ctx, key):
    shown = shown_id(key)
    leaked = key.id
    row = {"id": key.id, "name": key.name, "organization_id": await shown_key(Organization, key.organization_id)}
    row["user_id"] = leaked
    row["owner_id"] = shown
    ctx.emit("key.made", {"id": key.id})
    if key is None:
        raise InvalidInput("no", details={"user_id": "Not found"})
    return [{"id": k.id} for k in keys], {"id": shown_id(key), "creator_id": None}
"""


def test_public_id_rule_reports_a_primary_key_put_into_an_answer() -> None:
    from tests.architecture.test_public_ids import shown_id_findings, violations

    found = shown_id_findings("bast.auth.actions", PLANTED_ACTION)
    assert sorted((f.function, f.call) for f in found) == [("handle", '"id"'), ("handle", '"id"'), ("handle", '"user_id"')]
    assert len(violations(found, {})) == 3


def test_public_id_rule_reports_a_bare_integer_id_in_an_actions_input_or_output() -> None:
    from typing import Annotated

    from pydantic import BaseModel, Field, create_model

    from bast.models.ids import model_ref, shown_ref
    from tests.architecture.test_public_ids import Declared, bare_integer_ids

    class Out(BaseModel):
        id: int
        organization_id: int | None
        shown_id: shown_ref("User")  # pyright: ignore[reportInvalidTypeForm]
        count: int

    class Page(BaseModel):
        items: list[Out]

    bare = create_model("In", user_id=(Annotated[int, Field(ge=1)], ...), limit=(int, 20))
    typed = create_model("In", user_id=(model_ref("User"), ...), organization_id=(int, ...))
    specs = [
        Declared("planted", bare, Page),
        Declared("typed", typed, None, organization_argument="organization_id"),
    ]
    assert bare_integer_ids(specs) == [
        "planted takes user_id: int",
        "planted answers Out.id: int",
        "planted answers Out.organization_id: int",
    ]
    assert bare_integer_ids(specs, allowed=["planted.user_id", "planted.id", "planted.organization_id"]) == []


def test_public_id_rule_reports_a_builtin_module_without_a_walk() -> None:
    from tests.architecture.test_public_ids import NO_IDS, BUILTIN_WALKS, unwalked

    assert unwalked({"bast.auth.actions", "bast.new.actions"} - set(NO_IDS), BUILTIN_WALKS) == ["bast.new.actions"]
