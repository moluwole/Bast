"""Error codes: every code Bast writes is one the `ERROR_CODES` setting may rename, and every door writes it through
`bast.errors.public_code`, so an app's mapping shows on every door and no door leaks a code the app renamed.

Static, read from the source of every `src/bast/**/*.py`:

- `test_every_code_bast_writes_is_listed`: each `code = "<str>"` class attribute, and each string literal passed
  as the code (positionally or by keyword) to `public_code(...)` (1st argument), `error_body(...)` (1st),
  `bast.realtime.protocol.error(...)` (2nd), graphql-ws's `_refusal(...)` (2nd), a connection's
  `_refuse(CloseCode..., "<str>", ...)` (2nd), or to a function of the same module that forwards its parameter as
  the code to one of these (storage's `_error(status, "<code>", ...)`), is in `bast.errors.BAST_ERROR_CODES`.
- `test_every_error_code_in_a_response_goes_through_public_code`: every `"code"` entry written into a dict whose
  value is not an int constant (a close code, a JSON-RPC code) has a call of `public_code(...)` as its value: a
  dict display with the key `"code"`, `dict(code=...)`, `.update(code=...)`, `.setdefault("code", ...)` and an
  assignment to `...["code"]`. No exemptions.

Each rule is first run on planted cases (`fixtures/error_codes_sample`) and must find them, and the scan of Bast
must have read its modules, so neither passes vacuously.

Limits: a code reaching a response some other way (a key other than `"code"`, a helper not named above) is the
door tests' to catch (`tests/test_error_codes.py`). See `tests/architecture/__init__.py`.
"""

import ast
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from bast.errors import BAST_ERROR_CODES
from tests.architecture._rules import SRC

PLANTED: Final = Path(__file__).resolve().parent / "fixtures" / "error_codes_sample"
BAST: Final = SRC / "bast"
MIN_BAST_FILES: Final = 200
"""Fewer files scanned means the scan went wrong, not that Bast shrank this much."""

PROTOCOL: Final = "realtime.protocol"
"""The module whose `error(id, code, ...)` writes a realtime error frame."""


@dataclass(frozen=True)
class Site:
    path: Path
    line: int
    text: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: {self.text}"


def _files(root: Path) -> list[Path]:
    return sorted(root.rglob("*.py"))


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(), filename=str(path))


def _name(func: ast.expr) -> str | None:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _protocol_error_names(tree: ast.Module, path: Path) -> set[str]:
    """The names `bast.realtime.protocol.error` goes by in this module."""
    names = {"error"} if path.parts[-2:] == ("realtime", "protocol.py") else set[str]()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or "").endswith(PROTOCOL):
            names |= {alias.asname or alias.name for alias in node.names if alias.name == "error"}
    return names


def _is_close_code(node: ast.expr) -> bool:
    return isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "CloseCode"


@dataclass(frozen=True)
class Sink:
    """Where a call that writes an error code takes the code: its positional index, or its keyword."""

    index: int
    keyword: str


WRITERS: Final = {"public_code": Sink(0, "code"), "error_body": Sink(0, "code"), "_refusal": Sink(1, "code")}
"""The helpers that write a code, by name; a function forwarding its parameter to one is found per module."""
REFUSE: Final = Sink(1, "error_code")
"""A connection's `_refuse(CloseCode..., error_code, ...)`."""
PROTOCOL_ERROR: Final = Sink(1, "code")


def _sink(call: ast.Call, forwarders: dict[str, Sink], protocol_errors: set[str]) -> Sink | None:
    """How `call` takes an error code, if it writes one."""
    func = call.func
    name = _name(func)
    if name is None:
        return None
    if name in WRITERS:
        return WRITERS[name]
    if name == "_refuse" and call.args and _is_close_code(call.args[0]):
        return REFUSE
    if isinstance(func, ast.Name) and name in protocol_errors:
        return PROTOCOL_ERROR
    if isinstance(func, ast.Attribute) and name == "error" and _name(func.value) == "protocol":
        return PROTOCOL_ERROR
    receiver_is_own = isinstance(func, ast.Name) or (
        isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id in ("self", "cls")
    )
    return forwarders.get(name) if receiver_is_own else None


def _code_argument(call: ast.Call, sink: Sink) -> ast.expr | None:
    if len(call.args) > sink.index:
        return call.args[sink.index]
    return next((kw.value for kw in call.keywords if kw.arg == sink.keyword), None)


def _forwarders(tree: ast.Module, protocol_errors: set[str]) -> dict[str, Sink]:
    """This module's functions that pass a parameter on as the code of a call that writes one (to a fixpoint):
    storage's `_error(status, code, message)`, a connection's `_report_refusal(error_code, ...)`."""
    functions = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)]
    found: dict[str, Sink] = {}
    changed = True
    while changed:
        changed = False
        for function in functions:
            if function.name in found or function.name in WRITERS:
                continue
            params = [a.arg for a in (*function.args.posonlyargs, *function.args.args)]
            if params and params[0] in ("self", "cls"):
                params = params[1:]
            for call in (n for n in ast.walk(function) if isinstance(n, ast.Call)):
                sink = _sink(call, found, protocol_errors)
                argument = None if sink is None else _code_argument(call, sink)
                if isinstance(argument, ast.Name) and argument.id in params:
                    found[function.name] = Sink(params.index(argument.id), argument.id)
                    changed = True
                    break
    return found


def _literal(node: ast.expr | None) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def written_codes(path: Path) -> Iterator[tuple[Site, str]]:
    """Every literal code `path` writes: class attributes `code = "..."` and literal codes passed to a writer."""
    tree = _parse(path)
    protocol_errors = _protocol_error_names(tree, path)
    forwarders = _forwarders(tree, protocol_errors)
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            for stmt in node.body:
                target, value = None, None
                if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
                    target, value = stmt.targets[0], stmt.value
                elif isinstance(stmt, ast.AnnAssign):
                    target, value = stmt.target, stmt.value
                code = _literal(value)
                if isinstance(target, ast.Name) and target.id == "code" and code is not None:
                    yield Site(path, stmt.lineno, f"class {node.name}: code = {code!r}"), code
        elif isinstance(node, ast.Call):
            sink = _sink(node, forwarders, protocol_errors)
            code = None if sink is None else _literal(_code_argument(node, sink))
            if code is not None:
                yield Site(path, node.lineno, ast.unparse(node)), code


def unlisted_codes(files: list[Path]) -> list[str]:
    found = (written for path in files for written in written_codes(path))
    return [f"{site} ({code!r})" for site, code in found if code not in BAST_ERROR_CODES]


def _is_int(node: ast.expr) -> bool:
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        node = node.operand
    return isinstance(node, ast.Constant) and isinstance(node.value, int)


def _through_public_code(node: ast.expr) -> bool:
    return isinstance(node, ast.Call) and _name(node.func) == "public_code"


def bare_codes(path: Path) -> Iterator[Site]:
    """Every `"code"` entry of a dict written in `path` whose value is neither an int nor `public_code(...)`."""
    for node in ast.walk(_parse(path)):
        values: list[ast.expr] = []
        if isinstance(node, ast.Dict):
            values = [v for k, v in zip(node.keys, node.values, strict=True) if _literal(k) == "code"]
        elif isinstance(node, ast.Call) and _name(node.func) in ("dict", "update"):
            values = [kw.value for kw in node.keywords if kw.arg == "code"]
        elif isinstance(node, ast.Call) and _name(node.func) == "setdefault" and len(node.args) == 2:
            values = [node.args[1]] if _literal(node.args[0]) == "code" else []
        elif isinstance(node, ast.Assign):
            subscripts = [t for t in node.targets if isinstance(t, ast.Subscript) and _literal(t.slice) == "code"]
            values = [node.value] if subscripts else []
        for value in values:
            if not _is_int(value) and not _through_public_code(value):
                yield Site(path, value.lineno, ast.unparse(node))


def unmapped_codes(files: list[Path]) -> list[str]:
    return [str(site) for path in files for site in bare_codes(path)]


# --- the checkers find planted cases ------------------------------------------------------------------


def _planted_lines(marker: str) -> list[int]:
    """The lines of the planted module carrying `# <marker>:`."""
    lines = (PLANTED / "planted.py").read_text().splitlines()
    return [number for number, line in enumerate(lines, start=1) if f"# {marker}:" in line]


def _lines(found: list[str]) -> list[int]:
    return sorted(int(f.split(":", 2)[1]) for f in found)


def test_the_listing_rule_finds_planted_codes() -> None:
    found = unlisted_codes(_files(PLANTED))
    assert _lines(found) == _planted_lines("planted-code"), found
    assert len(found) == 8, found


def test_the_public_code_rule_finds_planted_dicts() -> None:
    found = unmapped_codes(_files(PLANTED))
    assert _lines(found) == _planted_lines("planted-dict"), found  # never `public_code(...)` nor an int code
    assert len(found) == 7, found


def test_the_scan_reads_bast() -> None:
    files = _files(BAST)
    assert len(files) > MIN_BAST_FILES
    assert sum(1 for path in files for _ in written_codes(path)) > len(BAST_ERROR_CODES)


# --- the rules ----------------------------------------------------------------------------------------


def test_every_code_bast_writes_is_listed() -> None:
    assert unlisted_codes(_files(BAST)) == []


def test_every_error_code_in_a_response_goes_through_public_code() -> None:
    assert unmapped_codes(_files(BAST)) == []
