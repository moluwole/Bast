"""One JSON codec: `bast._json` is the only module that reaches the JSON library underneath (pydantic_core's
`from_json` and `to_json`), and nothing in the repository imports orjson (ticket 17tnw2bu3tw: four advisories with
no fixed release). Changing the library then touches one file.

Every import counts, inside functions and type-only ones too, and so does reaching the functions through the
module (`pydantic_core.to_json`). The standard library's `json`, used on purpose where its own behaviour is the
point (logs, sealed mail, signed request bodies), is not covered here.

Do not edit this rule to make a change pass (see `tests/architecture/__init__.py`).
"""

import ast
from collections.abc import Iterator
from pathlib import Path
from typing import Final

import pytest

from tests.architecture._rules import REPO, SRC, engine_imports_outside

CODEC: Final = SRC / "bast" / "_json.py"
CODEC_FUNCTIONS: Final = frozenset({"from_json", "to_json"})
ORJSON_ROOTS: Final = ("src", "tests", "bench", "examples", "docs", "scripts")


def _python_files(*roots: Path) -> Iterator[Path]:
    for root in roots:
        yield from (path for path in root.rglob("*.py") if ".venv" not in path.parts)


def orjson_imports(source: str) -> list[int]:
    """The lines of `source` that import orjson (or a submodule of it), however they do it."""
    lines: list[int] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            lines.extend(node.lineno for alias in node.names if alias.name.split(".")[0] == "orjson")
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and (node.module or "").split(".")[0] == "orjson":
            lines.append(node.lineno)
        elif isinstance(node, ast.Call) and _calls_import(node) and _first_text(node) in {"orjson"}:
            lines.append(node.lineno)
    return lines


def codec_uses(source: str) -> list[int]:
    """The lines of `source` that reach pydantic_core's `from_json` or `to_json`: imported by name, or read off
    the module (`pydantic_core.to_json`, under any alias)."""
    lines: list[int] = []
    aliases: set[str] = set()
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            aliases.update(alias.asname or alias.name for alias in node.names if alias.name == "pydantic_core")
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module == "pydantic_core":
            lines.extend(node.lineno for alias in node.names if alias.name in CODEC_FUNCTIONS | {"*"})
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in CODEC_FUNCTIONS:
            if isinstance(node.value, ast.Name) and node.value.id in aliases:
                lines.append(node.lineno)
    return lines


def _calls_import(node: ast.Call) -> bool:
    func = node.func
    name = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""
    return name in {"import_module", "__import__"}


def _first_text(node: ast.Call) -> str | None:
    if node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
        return node.args[0].value.split(".")[0]
    return None


# --- the rules ------------------------------------------------------------------------------------


def test_bast_imports_no_orjson() -> None:
    assert engine_imports_outside("orjson", allowed=()) == []


def test_nothing_in_the_repository_imports_orjson() -> None:
    found = [
        f"{path.relative_to(REPO)}:{line}"
        for path in _python_files(*(REPO / root for root in ORJSON_ROOTS))
        for line in orjson_imports(path.read_text(encoding="utf-8"))
    ]
    assert found == []


def test_only_the_codec_reaches_pydantic_cores_json_functions() -> None:
    found = [
        f"{path.relative_to(REPO)}:{line}"
        for path in _python_files(SRC / "bast")
        if path != CODEC
        for line in codec_uses(path.read_text(encoding="utf-8"))
    ]
    assert found == []


def test_the_codec_still_uses_both_functions() -> None:
    """The rule above passes vacuously if the codec moved or stopped using them."""
    assert len(codec_uses(CODEC.read_text(encoding="utf-8"))) >= 2


def test_no_dependency_names_orjson() -> None:
    pyproject = (REPO / "pyproject.toml").read_text(encoding="utf-8")
    assert "orjson" not in pyproject


# --- the checkers find planted violations ---------------------------------------------------------


@pytest.mark.parametrize(
    "source",
    [
        "import orjson\n",
        "import orjson as j\n",
        "from orjson import dumps\n",
        "def f():\n    import orjson\n",
        "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    import orjson\n",
        "import importlib\nimportlib.import_module('orjson')\n",
        "__import__('orjson')\n",
    ],
)
def test_the_orjson_checker_finds_a_planted_import(source: str) -> None:
    assert orjson_imports(source) != []


@pytest.mark.parametrize(
    "source",
    [
        "from pydantic_core import to_json\n",
        "from pydantic_core import from_json as fj\n",
        "from pydantic_core import *\n",
        "import pydantic_core\npydantic_core.to_json(1)\n",
        "import pydantic_core as pc\npc.from_json(b'1')\n",
        "def f():\n    from pydantic_core import from_json\n",
    ],
)
def test_the_codec_checker_finds_a_planted_use(source: str) -> None:
    assert codec_uses(source) != []


@pytest.mark.parametrize(
    "source",
    ["import json\njson.loads('1')\n", "from pydantic_core import core_schema, PydanticCustomError\n", "x.to_json()\n"],
)
def test_the_checkers_leave_other_code_alone(source: str) -> None:
    assert (orjson_imports(source), codec_uses(source)) == ([], [])
