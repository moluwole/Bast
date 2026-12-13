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
