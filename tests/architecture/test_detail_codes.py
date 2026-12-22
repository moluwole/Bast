"""Validation-detail codes (owner's decision, 2026-12-22, ticket 17tnw2bvm2r): every entry of a `validation_error`'s
`details` that Bast writes is built as `bast.errors.FieldError(code=..., message=...)`, and its code is one of the
fixed detail codes listed in `docs/reference/errors.md` ("Detail codes"), which apps cannot rename. The list is a
contract with clients, so it names every code Bast writes and no other.

Static, read from the source of every `src/bast/**/*.py`:

- `test_every_detail_entry_is_built_as_field_error`: no dict display with exactly the keys `code` (a str, not a
  JSON-RPC number) and `message`. `tests/architecture/test_error_codes.py` leaves `FieldError(...)` out of its
  `public_code` rule by name, so an entry written any other way is an error payload there and a miss here.
- `test_every_details_argument_holds_entries`: a `details=` argument (or `InvalidInput`'s second positional one) is written out as entries (a dict of
  `FieldError(...)`, or of lists of them) or is one of the named pass-ons (`DETAILS_PASSED`).
- `test_every_field_error_is_a_detail_entry`: a `FieldError(...)` sits in a `details=` argument or in a named
  entry builder (`ENTRY_BUILDERS`), so the exclusion in `test_error_codes.py` never covers an error payload.
- `test_the_names_the_scan_reads_by_are_never_imported_under_another`: `FieldError`, `PydanticCustomError` and
  `DeliveryRefused` are read by name, so `from bast.errors import FieldError as Entry` (or `Entry = FieldError`) is
  refused.
- `test_every_detail_code_is_written_out`: the code of a `FieldError(...)` (one with no code, such as
  `FieldError(**entry)`, is refused), the type given to `PydanticCustomError(...)`, the reason Bast gives a
  `DeliveryRefused` (a call, or a subclass's `super().__init__`), and the code given to an internal refusal helper
  (`HELPERS`) is a str literal or a module-level str constant, except at the named sites that pass on a code Bast did
  not choose (`PASSED_ON`).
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
        ("types.py", "_Refused"),
    }
)
"""Internal helpers whose first argument is a detail code: (module, the name called)."""

PASSED_ON: Final = frozenset(
    {
        ("errors.py", "validation_details"),  # Pydantic's own `type`
        ("errors.py", "_field_error"),  # what the raise was given
        ("models/ids.py", "_primary_key"),  # Pydantic's own `type`, re-raised
        ("organizations/delivery.py", "DeliveryRefused.__init__"),  # the app's own reason, its code
        ("auth/password_policy.py", "_entry"),
        ("auth/email_policy.py", "entry"),  # an app rule's own entry
        ("uploads/resolve.py", "resolve_uploads"),  # a helper's code, checked where the helper is called
        ("search/results.py", "_refused"),  # likewise
        ("search/terms.py", "_refuse"),  # likewise
        ("types.py", "_refused"),  # likewise: `_Refused`'s code
    }
)
"""Sites that pass on a code Bast did not choose, or one checked elsewhere: (module, enclosing qualified name)."""

REFUSED_DELIVERY: Final = "DeliveryRefused"
"""`bast.organizations.DeliveryRefused(reason, ...)`: its reason is the entry's code, so a reason Bast gives (as a call,
or a subclass's `super().__init__`) is a detail code too."""

DETAILS_PASSED: Final = frozenset(
    {
        ("auth/password_policy.py", "{field: failures}"),  # entries `_entry` built
        ("auth/email_policy.py", "{field: [entry(message)]}"),  # an address rule's refusal, as `entry` built it
        ("auth/email_policy.py", "{field: [entry(found)]}"),  # likewise
        ("jobs/job.py", "validation_details(errors, inputs, declared=input_names(spec.input_model))"),
        ("pipeline.py", "validation_details(errors, submitted, declared=input_names(spec.input_model))"),
        ("organizations/actions.py", "missing"),  # a dict of `FieldError`, annotated so
        ("organizations/delivery.py", "refused.details"),  # a `DeliveryRefused`'s own, re-raised
        ("testing/client.py", "failure.get('details')"),  # a door's answer, read back
        ("testing/doors.py", "error_details(exc)"),
        ("testing/doors.py", "error.get('details')"),
        ("testing/doors.py", "extensions.get('details')"),
    }
)
"""`details=` arguments that are not written out as entries, each passing on entries built elsewhere:
(module, the argument as written)."""

ENTRY_BUILDERS: Final = frozenset(
    {
        ("errors.py", "_field_error"),
        ("errors.py", "validation_details"),
        ("auth/password_policy.py", "_entry"),
        ("auth/email_policy.py", "entry"),
        ("organizations/actions.py", "AcceptInvitation.handle"),  # `missing`, then its `details=`
    }
)
"""Functions that build entries for a `details=` elsewhere: (module, qualified name). A `FieldError(...)` anywhere
else that is not in a `details=` argument is refused, so `test_error_codes.py`'s exclusion of `FieldError(...)` from
its `public_code` rule never covers an error payload. A built-in password rule (a `__call__` in
`auth/password_policy.py`) is one too."""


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
    misplaced: list[str] = field(default_factory=list[str])  # a `FieldError(...)` outside a `details=` or a builder
    loose: list[str] = field(default_factory=list[str])  # a `details=` that is neither entries nor a named pass-on
    aliased: list[str] = field(default_factory=list[str])  # a name the scan reads by, imported under another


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
        self.function = "<module>"  # the enclosing qualified name: `Class.method`, or a function's name
        self.refused_class = False  # inside a subclass of `DeliveryRefused`
        self.in_details = 0

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        outer, outer_refused = self.function, self.refused_class
        self.function = node.name if outer == "<module>" else f"{outer}.{node.name}"
        self.refused_class = any(_name(base) == REFUSED_DELIVERY for base in node.bases)
        self.generic_visit(node)
        self.function, self.refused_class = outer, outer_refused

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        outer = self.function
        self.function = node.name if outer == "<module>" else f"{outer}.{node.name}"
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

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        for alias in node.names:
            if alias.name in (DETAIL_ENTRY, "PydanticCustomError", REFUSED_DELIVERY) and alias.asname not in (None, alias.name):
                self.found.aliased.append(self._site(node))

    def visit_Assign(self, node: ast.Assign) -> None:
        if isinstance(node.value, ast.Name) and node.value.id in (DETAIL_ENTRY, "PydanticCustomError", REFUSED_DELIVERY):
            self.found.aliased.append(self._site(node))
        self.generic_visit(node)

    def _details(self, value: ast.expr) -> None:
        def entries(given: ast.expr) -> bool:
            if isinstance(given, ast.List | ast.Tuple):
                return bool(given.elts) and all(entries(each) for each in given.elts)
            return isinstance(given, ast.Call) and _name(given.func) == DETAIL_ENTRY

        written = (isinstance(value, ast.Dict) and all(entries(each) for each in value.values)) or (
            isinstance(value, ast.DictComp) and entries(value.value)
        )
        if not written and (self.module, ast.unparse(value)) not in DETAILS_PASSED:
            self.found.loose.append(self._site(value))
        self.in_details += 1
        self.visit(value)
        self.in_details -= 1

    def _builder(self) -> bool:
        built_in_rule = self.module == "auth/password_policy.py" and self.function.endswith(".__call__")
        return built_in_rule or (self.module, self.function) in ENTRY_BUILDERS

    def visit_Call(self, node: ast.Call) -> None:
        callee = _name(node.func)
        if callee == DETAIL_ENTRY:
            code = next((kw.value for kw in node.keywords if kw.arg == "code"), node.args[0] if node.args else None)
            if code is None:  # `FieldError(**entry)`: no code to read
                self.found.unwritten.append(self._site(node))
            else:
                self._code(code, node)
            if not self.in_details and not self._builder():
                self.found.misplaced.append(self._site(node))
        elif node.args and (callee == "PydanticCustomError" or (self.module, callee) in HELPERS):
            self._code(node.args[0], node)
        elif node.args and callee == REFUSED_DELIVERY:
            self._code(node.args[0], node)
        elif (
            node.args
            and self.refused_class
            and callee == "__init__"
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Call)
            and _name(node.func.value.func) == "super"
        ):
            self._code(node.args[0], node)
        self.visit(node.func)
        for index, argument in enumerate(node.args):
            if index == 1 and callee == "InvalidInput":  # `InvalidInput(message, details)`
                self._details(argument)
            else:
                self.visit(argument)
        for keyword in node.keywords:
            if keyword.arg == "details":
                self._details(keyword.value)
            else:
                self.visit(keyword.value)


def scan(root: Path) -> Found:
    found = Found()
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text())
        _Finder(path.relative_to(root).as_posix(), _constants(tree), found).visit(tree)
    return found


# --- the rules ----------------------------------------------------------------------------------------


def test_every_detail_entry_is_built_as_field_error() -> None:
    assert scan(BAST).displays == []


def test_every_details_argument_holds_entries() -> None:
    assert scan(BAST).loose == []


def test_every_field_error_is_a_detail_entry() -> None:
    assert scan(BAST).misplaced == []


def test_the_names_the_scan_reads_by_are_never_imported_under_another() -> None:
    assert scan(BAST).aliased == []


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
    assert _lines(found.loose) == _planted("planted-loose"), found.loose
    assert _lines(found.misplaced) == _planted("planted-misplaced"), found.misplaced
    assert _lines(found.aliased) == _planted("planted-aliased"), found.aliased
    assert _lines(found.unwritten) == _planted("planted-unwritten"), found.unwritten
    unlisted = [site for code, sites in found.codes.items() if code not in catalogue_codes() for site in sites]
    assert _lines(unlisted) == _planted("planted-unlisted"), unlisted


def test_the_scan_reads_bast() -> None:
    found = scan(BAST)
    assert len(found.codes) > 50
    # a guard on the scan itself: codes written as a FieldError, a PydanticCustomError and a helper's argument
    assert {"decimal_too_long", "upload_reference", "invalid_reference", "cursor_mismatch", "limit"} <= set(found.codes)
