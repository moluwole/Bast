"""Validation-detail codes (owner's decision, 2026-12-22, ticket 17tnw2bvm2r): every entry of a `validation_error`'s
`details` that Bast writes is built as `bast.errors.FieldError(code=..., message=...)`, and its code is one of the
fixed detail codes listed in `docs/reference/errors.md` ("Detail codes"), which apps cannot rename. The list is a
contract with clients, so it names every code Bast writes and no other.

Static, read from the source of every `src/bast/**/*.py`:

- `test_every_detail_entry_is_built_as_field_error`: no dict display with exactly the keys `code` (a str, not a
  JSON-RPC number) and `message`. `tests/architecture/test_error_codes.py` leaves `FieldError(...)` out of its
  `public_code` rule by name, so an entry written any other way is an error payload there and a miss here.
- `test_every_detail_code_is_written_out`: the code of a `FieldError(...)`, the type given to
  `PydanticCustomError(...)`, and the code given to an internal refusal helper (`HELPERS`) is a str literal or a
  module-level str constant, except at the named sites that pass on a code Bast did not choose (`PASSED_ON`).
- `test_every_detail_code_bast_writes_is_in_the_catalogue` and `test_the_catalogue_lists_only_codes_bast_writes`.
- `test_every_detail_code_is_snake_case`.

Each rule is first run on planted cases (`fixtures/detail_codes_sample`) and must find them, so none passes
vacuously. Limits: a code built some other way (a helper not named in `HELPERS`) is the door tests' to catch.
"""

import ast
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

from tests.architecture._rules import SRC

BAST: Final = SRC / "bast"
PLANTED: Final = Path(__file__).resolve().parent / "fixtures" / "detail_codes_sample"
CATALOGUE: Final = SRC.parent / "docs" / "reference" / "errors.md"
HEADING: Final = "### Detail codes"
DETAIL_ENTRY: Final = "FieldError"

HELPERS: Final = frozenset(
    {
        ("uploads/resolve.py", "_Refused"),
        ("search/results.py", "_refused"),
        ("search/terms.py", "_refuse"),
    }
)
"""Internal helpers whose first argument is a detail code: (module, the name called)."""

PASSED_ON: Final = frozenset(
    {
        ("errors.py", "validation_details"),  # Pydantic's own `type`
        ("errors.py", "_field_error"),  # what the raise was given
        ("models/ids.py", "_primary_key"),  # Pydantic's own `type`, re-raised
        ("organizations/delivery.py", "__init__"),  # `DeliveryRefused`: the app's own reason
        ("auth/password_policy.py", "_entry"),  # an app rule's own entry
        ("uploads/resolve.py", "resolve_uploads"),  # a helper's code, checked where the helper is called
        ("search/results.py", "_refused"),  # likewise
        ("search/terms.py", "_refuse"),  # likewise
    }
)
"""Sites that pass on a code Bast did not choose, or one checked elsewhere: (module, enclosing function)."""


def catalogue_codes() -> set[str]:
    text = CATALOGUE.read_text()
    assert HEADING in text, f"{CATALOGUE} has no {HEADING!r} section"
    section = text.split(HEADING, 1)[1].split("\n#", 1)[0]
    return set(re.findall(r"^\| `([a-z][a-z0-9_]*)` \|", section, flags=re.MULTILINE))


@dataclass
class Found:
    codes: dict[str, list[str]] = field(default_factory=dict[str, list[str]])  # code -> its sites
    unwritten: list[str] = field(default_factory=list[str])
    displays: list[str] = field(default_factory=list[str])


def _name(func: ast.expr) -> str | None:
    if isinstance(func, ast.Name):
        return func.id
    return func.attr if isinstance(func, ast.Attribute) else None


def _constants(tree: ast.Module) -> dict[str, str]:
    constants: dict[str, str] = {}
    for node in tree.body:
        target = node.target if isinstance(node, ast.AnnAssign) else (node.targets[0] if isinstance(node, ast.Assign) else None)
        value = node.value if isinstance(node, ast.AnnAssign | ast.Assign) else None
        if isinstance(target, ast.Name) and isinstance(value, ast.Constant) and isinstance(value.value, str):
            constants[target.id] = value.value
    return constants


class _Finder(ast.NodeVisitor):
    def __init__(self, module: str, constants: dict[str, str], found: Found) -> None:
        self.module, self.constants, self.found = module, constants, found
        self.function = "<module>"

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        outer, self.function = self.function, node.name
        self.generic_visit(node)
        self.function = outer

    visit_AsyncFunctionDef = visit_FunctionDef  # pyright: ignore[reportAssignmentType]

    def _site(self, node: ast.AST) -> str:
        return f"{self.module}:{getattr(node, 'lineno', 0)}: {ast.unparse(node)}"

    def _code(self, code: ast.expr, node: ast.AST) -> None:
        if isinstance(code, ast.Constant) and isinstance(code.value, str):
            self.found.codes.setdefault(code.value, []).append(self._site(node))
        elif isinstance(code, ast.Name) and code.id in self.constants:
            self.found.codes.setdefault(self.constants[code.id], []).append(self._site(node))
        elif (self.module, self.function) not in PASSED_ON:
            self.found.unwritten.append(self._site(node))

    def visit_Dict(self, node: ast.Dict) -> None:
        keys = [k.value for k in node.keys if isinstance(k, ast.Constant) and isinstance(k.value, str)]
        if len(node.keys) == 2 and sorted(keys) == ["code", "message"]:
            code = node.values[keys.index("code")]
            number = isinstance(code, ast.UnaryOp) or (isinstance(code, ast.Constant) and not isinstance(code.value, str))
            if not number:
                self.found.displays.append(self._site(node))
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        callee = _name(node.func)
        if callee == DETAIL_ENTRY:
            code = next((kw.value for kw in node.keywords if kw.arg == "code"), node.args[0] if node.args else None)
            if code is not None:
                self._code(code, node)
        elif node.args and (callee == "PydanticCustomError" or (self.module, callee) in HELPERS):
            self._code(node.args[0], node)
        self.generic_visit(node)


def scan(root: Path) -> Found:
    found = Found()
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text())
        _Finder(path.relative_to(root).as_posix(), _constants(tree), found).visit(tree)
    return found


# --- the rules ----------------------------------------------------------------------------------------


def test_every_detail_entry_is_built_as_field_error() -> None:
    assert scan(BAST).displays == []


def test_every_detail_code_is_written_out() -> None:
    assert scan(BAST).unwritten == []


def test_every_detail_code_bast_writes_is_in_the_catalogue() -> None:
    unlisted = {code: sites for code, sites in scan(BAST).codes.items() if code not in catalogue_codes()}
    assert unlisted == {}


def test_the_catalogue_lists_only_codes_bast_writes() -> None:
    assert catalogue_codes() - set(scan(BAST).codes) == set()


def test_every_detail_code_is_snake_case() -> None:
    assert [code for code in sorted(scan(BAST).codes) if not re.fullmatch(r"[a-z][a-z0-9_]*", code)] == []


# --- the checkers find planted cases ------------------------------------------------------------------


def _planted(marker: str) -> list[int]:
    lines = (PLANTED / "planted.py").read_text().splitlines()
    return [number for number, line in enumerate(lines, start=1) if f"# {marker}:" in line]


def _lines(sites: list[str]) -> list[int]:
    return sorted(int(site.split(":", 2)[1]) for site in sites)


def test_the_checkers_find_the_planted_cases() -> None:
    found = scan(PLANTED)
    assert _lines(found.displays) == _planted("planted-display"), found.displays
    assert _lines(found.unwritten) == _planted("planted-unwritten"), found.unwritten
    unlisted = [site for code, sites in found.codes.items() if code not in catalogue_codes() for site in sites]
    assert _lines(unlisted) == _planted("planted-unlisted"), unlisted


def test_the_scan_reads_bast() -> None:
    found = scan(BAST)
    assert len(found.codes) > 50
    # a guard on the scan itself: codes written as a FieldError, a PydanticCustomError and a helper's argument
    assert {"decimal_too_long", "upload_reference", "invalid_reference", "cursor_mismatch"} <= set(found.codes)
