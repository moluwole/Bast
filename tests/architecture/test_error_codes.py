"""Error codes: every code Bast writes is one the `ERROR_CODES` setting may rename, and every door writes it through
`bast.errors.public_code`, so an app's mapping shows on every door and no door leaks a code the app renamed.

Static, read from the source of every `src/bast/**/*.py`:

- `test_every_code_bast_writes_is_listed`: each `code = "<str>"` class attribute of a `BastError` subclass, and each
  string literal passed as the code (positionally or by keyword) to `public_code(...)` (1st argument),
  `error_body(...)` (1st), `bast.realtime.protocol.error(...)` (2nd), graphql-ws's `_refusal(...)` (2nd), a
  connection's `_refuse(CloseCode..., "<str>", ...)` (2nd), or to a function of the same module that forwards its
  parameter as the code to one of these (storage's `_error(status, "<code>", ...)`), is in
  `bast.errors.BAST_ERROR_CODES`. A class is a `BastError` subclass when its bases lead to `BastError` by name,
  resolved statically across Bast's sources and the scanned files (no module is imported); a class of any other kind
  with a `code` attribute is not an error and is left alone.
- `test_every_error_code_in_a_response_goes_through_public_code`: every `"code"` entry of an error payload whose
  value is not an int constant (a close code, a JSON-RPC code) has a call of `public_code(...)` as its value. An
  error payload is a dict (a display or `dict(...)`) with the key `"code"` that also has the key `"message"`, or
  that is the value of an `"error"`, `"extensions"` or `"data"` key, of a name `extensions` or a subscript
  `[...]["error"|"extensions"|"data"]` it is assigned to, or of an `extensions=` keyword; and a write to a dict
  whose expression names `error`, `extensions` or `data` on its path (`body["extensions"]["code"] = ...`,
  `error.update(code=...)`, `body["error"].setdefault("code", ...)`). Any other dict with a `"code"` key (an
  OAuth-like `{"code": ..., "expires_in": ...}`) is not an error payload. One exclusion, by the owner's decision
  (2026-12-22, ticket 17tnw2bvm2r): a validation-detail entry built as `bast.errors.FieldError(code=...,
  message=...)` (`DETAIL_ENTRY`). Its code is a detail code from the fixed catalogue in `docs/reference/errors.md`,
  which an app cannot rename, not an error code; `tests/architecture/test_detail_codes.py` holds those entries to
  the catalogue and to being built only this way. The error's own code (`validation_error`) still goes through
  `public_code`. A dict display with `code` and `message` keys stays in scope however it is used.
- `test_the_scope_covers_every_wrapped_code`: every `"code"` entry Bast writes through `public_code(...)` is in that
  scope, so unwrapping any of them breaks the rule above.

Each rule is first run on planted cases (`fixtures/error_codes_sample`) and must find them, and keep the planted
cases out of its scope, and the scan of Bast must have read its modules, so neither passes vacuously.

Limits: a code reaching a response some other way (a key other than `"code"`, a helper not named above, an error
payload of another shape) is the door tests' to catch (`tests/test_error_codes.py`). See
`tests/architecture/__init__.py`.
"""

import ast
from collections.abc import Iterator
from functools import cache
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from bast.errors import BAST_ERROR_CODES
from tests.architecture._rules import SRC

PLANTED: Final = Path(__file__).resolve().parent / "fixtures" / "error_codes_sample"
BAST: Final = SRC / "bast"
MIN_BAST_FILES: Final = 200
"""Fewer files scanned means the scan went wrong, not that Bast shrank this much."""

DETAIL_ENTRY: Final = "FieldError"
"""The one call excluded from the `public_code` rule (owner's decision, 2026-12-22, 17tnw2bvm2r): it builds a
validation-detail entry, whose code is a fixed detail code (`tests/architecture/test_detail_codes.py`), not an
error code."""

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


ERROR_BASE: Final = "BastError"


def _class_bases(path: Path) -> dict[str, frozenset[str]]:
    """Every class declared in `path`, by name: the names of its bases."""
    return {
        node.name: frozenset(name for base in node.bases if (name := _name(base)) is not None)
        for node in ast.walk(_parse(path))
        if isinstance(node, ast.ClassDef)
    }


@cache
def _bast_class_bases() -> tuple[tuple[str, frozenset[str]], ...]:
    return tuple(item for path in _files(BAST) for item in _class_bases(path).items())


def error_classes(files: list[Path]) -> frozenset[str]:
    """The names of the `BastError` subclasses declared in Bast or in `files`: classes whose bases lead to
    `BastError` by name (to a fixpoint), read statically, so nothing is imported."""
    bases: dict[str, set[str]] = {}
    extra = (item for path in files if BAST not in path.parents for item in _class_bases(path).items())
    for name, parents in (*_bast_class_bases(), *extra):
        bases.setdefault(name, set()).update(parents)
    found = {ERROR_BASE}
    changed = True
    while changed:
        changed = False
        for name, parents in bases.items():
            if name not in found and parents & found:
                found.add(name)
                changed = True
    return frozenset(found)


def written_codes(path: Path, errors: frozenset[str] | None = None) -> Iterator[tuple[Site, str]]:
    """Every literal code `path` writes: class attributes `code = "..."` of a `BastError` subclass (one of
    `errors`, by name; default: those `error_classes` finds for `path`) and literal codes passed to a writer."""
    tree = _parse(path)
    errors = error_classes([path]) if errors is None else errors
    protocol_errors = _protocol_error_names(tree, path)
    forwarders = _forwarders(tree, protocol_errors)
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name in errors:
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
    errors = error_classes(files)
    found = (written for path in files for written in written_codes(path, errors))
    return [f"{site} ({code!r})" for site, code in found if code not in BAST_ERROR_CODES]


def _is_int(node: ast.expr) -> bool:
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        node = node.operand
    return isinstance(node, ast.Constant) and isinstance(node.value, int)


def _through_public_code(node: ast.expr) -> bool:
    return isinstance(node, ast.Call) and _name(node.func) == "public_code"


ERROR_KEYS: Final = frozenset({"error", "extensions", "data"})
"""The keys (and names) under which a dict is an error payload, whatever else it holds."""


def _path_names(node: ast.expr) -> set[str]:
    """The names along an expression's path: `body["error"].x` is {"body", "error", "x"}."""
    names: set[str] = set()
    while True:
        if isinstance(node, ast.Subscript):
            if (key := _literal(node.slice)) is not None:
                names.add(key)
            node = node.value
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
            node = node.value
        elif isinstance(node, ast.Call):
            node = node.func
        else:
            if isinstance(node, ast.Name):
                names.add(node.id)
            return names


def _keys(node: ast.Dict | ast.Call) -> dict[str, ast.expr]:
    """The literal keys of a dict display or a `dict(...)` call, with their values."""
    if isinstance(node, ast.Dict):
        return {key: v for k, v in zip(node.keys, node.values, strict=True) if (key := _literal(k)) is not None}
    return {kw.arg: kw.value for kw in node.keywords if kw.arg is not None}


def _parents(tree: ast.Module) -> dict[ast.AST, ast.AST]:
    return {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}


def _is_error_payload(node: ast.Dict | ast.Call, parents: dict[ast.AST, ast.AST]) -> bool:
    """Whether the dict `node` builds is an error payload (see the module docstring)."""
    if "message" in _keys(node):
        return True
    parent = parents.get(node)
    if isinstance(parent, ast.Dict):  # the value of an "error", "extensions" or "data" key
        return any(_literal(k) in ERROR_KEYS for k, v in zip(parent.keys, parent.values, strict=True) if v is node)
    if isinstance(parent, ast.keyword):  # extensions={...}, or error=/data= of a dict(...)
        owner = parents.get(parent)
        in_dict_call = isinstance(owner, ast.Call) and _name(owner.func) == "dict"
        return parent.arg == "extensions" or (parent.arg in ERROR_KEYS and in_dict_call)
    if isinstance(parent, ast.Assign | ast.AnnAssign) and parent.value is node:
        targets = parent.targets if isinstance(parent, ast.Assign) else [parent.target]
        return any(
            (isinstance(t, ast.Name) and t.id == "extensions")
            or (isinstance(t, ast.Subscript) and _literal(t.slice) in ERROR_KEYS)
            for t in targets
        )
    return False


@dataclass(frozen=True)
class Entry:
    """A `"code"` entry written into a dict: its value, whether the dict is an error payload, and whether it is a
    validation-detail entry (`DETAIL_ENTRY(...)`)."""

    site: Site
    value: ast.expr
    in_scope: bool
    detail: bool = False


def code_entries(path: Path) -> Iterator[Entry]:
    """Every `"code"` entry written into a dict in `path`, in the rule's scope or not."""
    tree = _parse(path)
    parents = _parents(tree)
    for node in ast.walk(tree):
        found: list[tuple[ast.expr, bool]] = []
        detail = isinstance(node, ast.Call) and _name(node.func) == DETAIL_ENTRY
        if isinstance(node, ast.Dict) or (isinstance(node, ast.Call) and _name(node.func) in ("dict", DETAIL_ENTRY)):
            value = _keys(node).get("code")
            if value is not None:
                found = [(value, _is_error_payload(node, parents))]
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "update":
            on_path = bool(_path_names(node.func.value) & ERROR_KEYS)
            found = [(kw.value, on_path) for kw in node.keywords if kw.arg == "code"]
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "setdefault":
            if len(node.args) == 2 and _literal(node.args[0]) == "code":
                found = [(node.args[1], bool(_path_names(node.func.value) & ERROR_KEYS))]
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Subscript) and _literal(target.slice) == "code":
                    found.append((node.value, bool(_path_names(target.value) & ERROR_KEYS)))
        for value, in_scope in found:
            yield Entry(Site(path, value.lineno, ast.unparse(node)), value, in_scope, detail)


def bare_codes(path: Path) -> Iterator[Site]:
    """Every `"code"` entry of an error payload written in `path` whose value is neither an int nor
    `public_code(...)`, leaving out a validation-detail entry (`DETAIL_ENTRY(...)`, see the module docstring)."""
    for entry in code_entries(path):
        if entry.detail:
            continue  # the owner's decision, 2026-12-22 (17tnw2bvm2r): a detail code, not an error code
        if entry.in_scope and not _is_int(entry.value) and not _through_public_code(entry.value):
            yield entry.site


def unmapped_codes(files: list[Path]) -> list[str]:
    return [str(site) for path in files for site in bare_codes(path)]


def wrapped_out_of_scope(files: list[Path]) -> list[str]:
    """The `"code"` entries written through `public_code(...)` that are not in the rule's scope."""
    return [
        str(entry.site)
        for path in files
        for entry in code_entries(path)
        if _through_public_code(entry.value) and not entry.in_scope
    ]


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
    assert len(found) == 10, found


def test_the_public_code_rule_finds_planted_dicts() -> None:
    found = unmapped_codes(_files(PLANTED))
    assert _lines(found) == _planted_lines("planted-dict"), found  # never `public_code(...)` nor an int code
    assert len(found) == 10, found


def test_a_planted_detail_entry_is_excluded_by_name_only() -> None:
    """The planted `FieldError(...)` entry is read as an error payload's code and left out by name; a dict display
    with `code` and `message` keys is still found (`planted-dict: a code not through public_code`)."""
    planted = _files(PLANTED)
    details = [entry for path in planted for entry in code_entries(path) if entry.detail]
    assert [entry.site.text for entry in details] == ["FieldError(code='made_up_detail', message='No')"], details
    assert all(entry.in_scope for entry in details)
    assert not any("made_up_detail" in site for site in unmapped_codes(planted))


def test_the_planted_non_errors_are_out_of_scope() -> None:
    """The planted cases marked kept for their scope: a class that is no `BastError`, and dicts with a `"code"` key
    that are no error payload, whatever their code."""
    planted = _files(PLANTED)
    classes = error_classes(planted)
    assert {"MadeUpError", "MadeUpDenial", "MadeUpDeeper", "Listed"} <= classes
    assert "MadeUp" not in classes
    out_of_scope = sorted(entry.site.text for path in planted for entry in code_entries(path) if not entry.in_scope)
    assert out_of_scope == [
        "body.update(code=exc.code)",
        "body['code'] = exc.code",
        "{'code': 'abc123', 'expires_in': 60}",
        "{'code': 1000}",
    ], out_of_scope
    assert wrapped_out_of_scope(planted) == []


def test_the_scan_reads_bast() -> None:
    files = _files(BAST)
    assert len(files) > MIN_BAST_FILES
    errors = error_classes(files)
    assert sum(1 for path in files for _ in written_codes(path, errors)) > len(BAST_ERROR_CODES)
    assert sum(1 for path in files for entry in code_entries(path) if _through_public_code(entry.value)) > 10


# Run in a child process: importing every module declares models (the search suite's `SuiteNote`, say) and
# actions in this process's registries, which other tests expect to declare themselves.
_DECLARED_ERRORS = """
import importlib, pkgutil, bast
from bast.errors import BastError
for module in pkgutil.walk_packages(bast.__path__, "bast."):
    importlib.import_module(module.name)
def below(cls):
    for sub in cls.__subclasses__():
        yield sub
        yield from below(sub)
print("\\n".join(sorted({c.__name__ for c in below(BastError) if c.__module__.startswith("bast.")})))
"""


def test_the_error_classes_read_statically_are_bast_s() -> None:
    """Every `BastError` subclass Bast declares, in any of its modules, is found by name, unimported. The modules
    are imported in a child process, so this process's model and action registries stay as they were."""
    import subprocess
    import sys

    found = subprocess.run([sys.executable, "-c", _DECLARED_ERRORS], capture_output=True, text=True, check=False)
    assert found.returncode == 0, found.stderr
    declared = set(found.stdout.split())
    assert len(declared) > 20
    assert declared <= error_classes([])


# --- the rules ----------------------------------------------------------------------------------------


def test_every_code_bast_writes_is_listed() -> None:
    assert unlisted_codes(_files(BAST)) == []


def test_every_error_code_in_a_response_goes_through_public_code() -> None:
    """Every error payload's code goes through `public_code`. Excluded, by name: a validation-detail entry built as
    `FieldError(...)` (the owner's decision, 2026-12-22, 17tnw2bvm2r; see `DETAIL_ENTRY`)."""
    assert unmapped_codes(_files(BAST)) == []


def test_the_scope_covers_every_wrapped_code() -> None:
    """Every code Bast writes through `public_code(...)` is in the rule's scope: unwrapping any one is caught."""
    assert wrapped_out_of_scope(_files(BAST)) == []
