"""Every code Bast itself puts in a `validation_error`'s `details` is listed in `docs/reference/errors.md`, and the
list names no code Bast does not raise (17tnw2bvm2r): the list is a contract with clients.

A code is found in Bast's source where it is written: a `{"code": ..., "message": ...}` entry, the type given to
`PydanticCustomError`, or the code given to one of the internal refusal helpers below. A code that is not written
out as a string (or a module-level string constant) is refused, except at the few sites that pass on a code Bast
did not choose."""

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "src" / "bast"
CATALOGUE = ROOT / "docs" / "reference" / "errors.md"
HEADING = "### Detail codes"

# Internal helpers whose first argument is a detail code: (module, the name called).
HELPERS = frozenset(
    {
        ("uploads/resolve.py", "_Refused"),
        ("search/results.py", "_refused"),
        ("search/terms.py", "_refuse"),
    }
)
# Sites that pass on a code Bast did not choose: (module, enclosing function).
PASSED_ON = frozenset(
    {
        ("errors.py", "validation_details"),  # Pydantic's own `type`
        ("errors.py", "_field_error"),  # what the raise gave
        ("models/ids.py", "_primary_key"),  # Pydantic's own `type`, re-raised
        ("organizations/delivery.py", "__init__"),  # `DeliveryRefused`: the app's reason
        ("auth/password_policy.py", "_entry"),  # an app rule's own entry
        ("uploads/resolve.py", "resolve_uploads"),  # a helper's code, checked where the helper is called
        ("search/results.py", "_refused"),  # likewise
        ("search/terms.py", "_refuse"),  # likewise
    }
)


def catalogue_codes() -> set[str]:
    text = CATALOGUE.read_text()
    assert HEADING in text, f"{CATALOGUE} has no {HEADING!r} section"
    section = text.split(HEADING, 1)[1].split("\n#", 1)[0]
    return set(re.findall(r"^\| `([a-z][a-z0-9_]*)` \|", section, flags=re.MULTILINE))


class _Finder(ast.NodeVisitor):
    def __init__(self, module: str, constants: dict[str, str]) -> None:
        self.module = module
        self.constants = constants
        self.function = "<module>"
        self.codes: set[str] = set()
        self.unwritten: list[str] = []

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        outer, self.function = self.function, node.name
        self.generic_visit(node)
        self.function = outer

    visit_AsyncFunctionDef = visit_FunctionDef  # type: ignore[assignment]

    def _code(self, node: ast.expr, line: int) -> None:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            self.codes.add(node.value)
        elif isinstance(node, ast.Name) and node.id in self.constants:
            self.codes.add(self.constants[node.id])
        elif (self.module, self.function) not in PASSED_ON:
            self.unwritten.append(f"{self.module}:{line} ({self.function})")

    def visit_Dict(self, node: ast.Dict) -> None:
        keys = [k.value for k in node.keys if isinstance(k, ast.Constant) and isinstance(k.value, str)]
        code = node.values[keys.index("code")] if sorted(keys) == ["code", "message"] and len(node.keys) == 2 else None
        number = isinstance(code, ast.UnaryOp) and isinstance(code.operand, ast.Constant)
        if code is not None and not number and not (isinstance(code, ast.Constant) and not isinstance(code.value, str)):
            self._code(code, node.lineno)  # a number is a JSON-RPC error's code, not a detail's
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        callee = node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", None)
        if node.args and (callee == "PydanticCustomError" or (self.module, callee) in HELPERS):
            self._code(node.args[0], node.lineno)
        self.generic_visit(node)


def _module_constants(tree: ast.Module) -> dict[str, str]:
    constants: dict[str, str] = {}
    for node in tree.body:
        target = node.target if isinstance(node, ast.AnnAssign) else (node.targets[0] if isinstance(node, ast.Assign) else None)
        value = node.value if isinstance(node, ast.AnnAssign | ast.Assign) else None
        if isinstance(target, ast.Name) and isinstance(value, ast.Constant) and isinstance(value.value, str):
            constants[target.id] = value.value
    return constants


def raised_codes() -> tuple[set[str], list[str]]:
    codes: set[str] = set()
    unwritten: list[str] = []
    for path in sorted(SOURCE.rglob("*.py")):
        tree = ast.parse(path.read_text())
        finder = _Finder(path.relative_to(SOURCE).as_posix(), _module_constants(tree))
        finder.visit(tree)
        codes |= finder.codes
        unwritten += finder.unwritten
    return codes, unwritten


def test_every_code_bast_raises_is_in_the_catalogue() -> None:
    codes, _ = raised_codes()
    assert codes - catalogue_codes() == set()


def test_the_catalogue_lists_only_codes_bast_raises() -> None:
    codes, _ = raised_codes()
    assert catalogue_codes() - codes == set()


def test_every_code_bast_raises_is_written_out() -> None:
    _, unwritten = raised_codes()
    assert unwritten == []


def test_every_code_is_snake_case() -> None:
    codes, _ = raised_codes()
    assert [code for code in sorted(codes) if not re.fullmatch(r"[a-z][a-z0-9_]*", code)] == []


def test_the_finder_sees_the_codes_bast_already_raises() -> None:
    codes, _ = raised_codes()  # a guard on the scan itself: these are written in three different ways
    assert {"decimal_too_long", "upload_reference", "public_id"} <= codes
