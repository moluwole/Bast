"""Run the Python examples of a docs page, each page in its own fresh interpreter.

`pytest docs` (docs/conftest.py) hands every untitled ```python block of a page to one `PageRunner`.
The runner starts a child Python (this file, run as a script) in an empty temporary directory, with
only an allowlisted environment (no settings, tokens or keys), so a page sees what a reader's fresh
shell sees and Bast's process-wide registries never leak from one page into another.

A block runs only when it is *complete*: every name it uses is defined by itself, by an earlier
block of the page that ran, or by a builtin, and every module it imports is installed (or its import
is guarded by `try`/`except ImportError`). Otherwise it is *partial* (a snippet of a larger project)
and is skipped with the reason. A missing name that is a forgotten import (`bast.Model` or
`datetime.date` with no `import`) is not a snippet: the block runs and fails. `classify` decides.

This module must not import pytest: the child imports it on every page.
"""

from __future__ import annotations

import ast
import asyncio
import builtins
import contextlib
import faulthandler
import importlib
import importlib.util
import inspect
import json
import os
import queue
import shutil
import signal
import subprocess
import sys
import symtable
import tempfile
import threading
import time
import traceback
import types
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any, Literal, cast

# The only environment the child gets: what Python, the OS and uv need, never a setting or a secret.
ENV_ALLOWLIST: frozenset[str] = frozenset({
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "TZ", "TMPDIR", "TEMP", "TMP",
    "SYSTEMROOT", "SYSTEMDRIVE", "COMSPEC", "PATHEXT", "WINDIR", "USERPROFILE", "APPDATA",
    "LOCALAPPDATA", "VIRTUAL_ENV", "PYTHONPATH", "PYTHONHASHSEED", "PYTHONIOENCODING", "PYTHONUTF8",
})  # fmt: skip
ENV_ALLOWED_PREFIXES: tuple[str, ...] = ("LC_",)  # not UV_: UV_PUBLISH_TOKEN, UV_INDEX_*_PASSWORD

INCLUDE_MARKER = "--8<--"
NAMES_LOST = "names earlier blocks of this page defined are lost"
BOUND_BEFORE_FAILING = "\n(later blocks of this page still see the names it bound before failing)"
STARTUP_TIMEOUT = 120.0  # starting a child is not the block's time; a loaded machine can be slow
STDERR_TAIL = 3000
OUT_OF_STEP = "the runner's replies are out of step; the page is restarted"
TRACE_WAIT = 1.0  # how long the parent waits for a hung child's stack trace
_TRACE_HEADERS = ("Current thread 0x", "Thread 0x")  # how faulthandler starts a thread's stack
_IMPORT_HANDLERS = frozenset({"ImportError", "ModuleNotFoundError"})
_NEVER_IMPORTED = frozenset({"antigravity", "this"})  # importing them opens a browser or prints
_MISSING = object()
_WRAPPER = "__block__"
# The names a module always has, and the one Python 3.14 adds itself to a block with annotations.
_MODULE_NAMES = frozenset({"__name__", "__doc__", "__builtins__", "__annotations__", "__conditional_annotations__"})
_BUILTINS = frozenset(dir(builtins))


# --- classify --------------------------------------------------------------------------------


def classify(source: str, defined: set[str]) -> list[str]:
    """The reasons `source` is partial: an empty list means it is complete and should run.

    `defined` holds the names earlier blocks of the page bound. Raises `SyntaxError` when the
    source does not parse (top-level `await` is allowed).
    """
    if INCLUDE_MARKER in source:
        return ["includes a file (--8<--)"]
    tree = compile(
        source, "<block>", "exec", flags=ast.PyCF_ONLY_AST | ast.PyCF_ALLOW_TOP_LEVEL_AWAIT, dont_inherit=True
    )
    assert isinstance(tree, ast.Module)
    missing = _free_names(source, tree) - defined - _BUILTINS - _MODULE_NAMES
    # `bast.Model` with no `import bast` is a forgotten import: let the block run and fail on it
    forgotten = {name for name in missing if _forgotten_import(name, tree)}
    reasons = sorted({f"uses {name}" for name in missing - forgotten} | _import_reasons(tree))
    if reasons and forgotten:
        reasons += [f"forgot import {name}?" for name in sorted(forgotten)]
    return reasons


def _forgotten_import(name: str, tree: ast.Module) -> bool:
    """Whether a missing `name` reads as a module the block forgot to import.

    Only `bast` and the standard library count, and only when every use is `name.attr` with an
    `attr` the module has: `email.verified` or `print(token)` is a project's variable, not a module.
    """
    if name in _NEVER_IMPORTED or (name != "bast" and name not in sys.stdlib_module_names):
        return False
    attributes: set[str] = set()
    bases: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == name:
            attributes.add(node.attr)
            bases.add(id(node.value))
    uses = [node for node in ast.walk(tree) if isinstance(node, ast.Name) and node.id == name]
    if not uses or any(id(node) not in bases for node in uses):
        return False
    try:
        module = importlib.import_module(name)
    except Exception:  # noqa: BLE001 - a module that cannot be imported is no forgotten import
        return False
    return all(getattr(module, attribute, _MISSING) is not _MISSING for attribute in attributes)


def _free_names(source: str, tree: ast.Module) -> set[str]:
    """Names the block reads at module scope (from any nested scope) but never binds there."""
    try:
        top = symtable.symtable(source, "<block>", "exec")
        module = top
    except SyntaxError:
        # top-level await: analyse the body as an async function, whose locals are the bindings
        wrapped = ast.Module(
            body=[
                ast.AsyncFunctionDef(
                    name=_WRAPPER,
                    args=ast.arguments(posonlyargs=[], args=[], kwonlyargs=[], kw_defaults=[], defaults=[]),
                    body=tree.body or [ast.Pass()],
                    decorator_list=[],
                    type_params=[],
                )
            ],
            type_ignores=[],
        )
        top = symtable.symtable(ast.unparse(ast.fix_missing_locations(wrapped)), "<block>", "exec")
        module = next(child for child in top.get_children() if child.get_name() == _WRAPPER)

    bound: set[str] = set()
    used: set[str] = set()

    def visit(table: symtable.SymbolTable, of_class: frozenset[str] = frozenset()) -> None:
        for symbol in table.get_symbols():
            name = symbol.get_name()
            if table is module:
                if symbol.is_assigned() or symbol.is_imported() or symbol.is_namespace():
                    bound.add(name)
                if symbol.is_referenced():
                    used.add(name)
            else:
                if symbol.is_declared_global() and symbol.is_assigned():
                    bound.add(name)
                if symbol.is_referenced() and symbol.is_global() and name not in of_class:
                    used.add(name)
        for child in table.get_children():
            # Python 3.14 compiles annotations in a scope of their own, which sees the names of the class around it.
            annotations = str(child.get_type()) == "annotation" and str(table.get_type()) == "class"
            visit(child, frozenset(s.get_name() for s in table.get_symbols() if s.is_assigned() or s.is_imported()) if annotations else frozenset())

    visit(module)
    return used - bound - _comprehension_walrus_targets(tree)


def _comprehension_walrus_targets(tree: ast.Module) -> set[str]:
    """`[y := f(x) for x in xs]` binds `y` in the enclosing scope: the module, unless in a function."""
    targets: set[str] = set()

    def visit(node: ast.AST, in_comprehension: bool) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda | ast.ClassDef):
                continue
            if isinstance(child, ast.NamedExpr) and in_comprehension:  # its target is always a Name
                targets.add(child.target.id)
            comprehension = isinstance(child, ast.ListComp | ast.SetComp | ast.DictComp | ast.GeneratorExp)
            visit(child, in_comprehension or comprehension)

    visit(tree, False)
    return targets


def _import_reasons(tree: ast.Module) -> set[str]:
    reasons: set[str] = set()
    modules: set[str] = set()
    guarded = _guarded_imports(tree)
    for node in ast.walk(tree):
        if node in guarded:
            continue
        if isinstance(node, ast.Import):
            modules.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                reasons.add("relative import")
            elif node.module:
                modules.add(node.module.split(".")[0])
    if modules:
        importlib.invalidate_caches()
    for module in modules:
        if not _installed(module):
            reasons.add(f"imports {module}")
    return reasons


def _guarded_imports(tree: ast.Module) -> set[ast.AST]:
    """Imports in the body of a `try` whose handlers catch ImportError: the block copes without them."""
    guarded: set[ast.AST] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Try | ast.TryStar) and any(_catches_import_error(h) for h in node.handlers):
            for statement in node.body:
                guarded.update(n for n in ast.walk(statement) if isinstance(n, ast.Import | ast.ImportFrom))
    return guarded


def _catches_import_error(handler: ast.ExceptHandler) -> bool:
    """Only `except ImportError` or `ModuleNotFoundError` (alone or in a tuple) guard an import."""
    if handler.type is None:
        return False
    types_ = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    return any(isinstance(t, ast.Name) and t.id in _IMPORT_HANDLERS for t in types_)


def _installed(module: str) -> bool:
    if module in sys.modules:
        return True
    try:
        return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError):
        return False


# --- the child -------------------------------------------------------------------------------


def child_main() -> None:
    """Serve one page: a JSON line in (`id`, `source`, `where`, `timeout`), a JSON line out (`id`,
    `status`, `detail`)."""
    # the protocol keeps the real stdin and stdout on private fds; everything the examples print (or
    # a subprocess they start writes to fd 1) goes to stderr, and they read stdin from os.devnull
    protocol = os.fdopen(os.dup(1), "w", encoding="utf-8", buffering=1)
    requests = os.fdopen(os.dup(0), "r", encoding="utf-8")
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    devnull = os.open(os.devnull, os.O_RDONLY)
    os.dup2(devnull, 0)
    os.close(devnull)
    sys.stdin = open(os.devnull, encoding="utf-8")  # noqa: SIM115 - the child's stdin for its life
    sys.path[0] = ""  # like `python -c`: the working directory, not docs/
    # the page's namespace is a real `__main__` module, so dataclasses, typing.get_type_hints and
    # pickle find the page's names where they look for them
    main = types.ModuleType("__main__")
    sys.modules["__main__"] = main
    namespace: dict[str, Any] = main.__dict__

    def reply(request_id: str, status: str, detail: str) -> None:
        protocol.write(json.dumps({"id": request_id, "status": status, "detail": detail}) + "\n")
        protocol.flush()

    on_signal = hasattr(signal, "SIGUSR1")
    if on_signal:
        faulthandler.register(signal.SIGUSR1, file=sys.stderr, all_threads=True)
    protocol.write(json.dumps({"ready": True}) + "\n")
    protocol.flush()
    with asyncio.Runner() as runner:
        for line in requests:
            if not line.strip():
                continue
            request = json.loads(line)
            # where a hung block is stuck goes to stderr, which the timeout's detail shows: on
            # POSIX when the parent sends SIGUSR1, elsewhere shortly before the parent gives up
            timeout = float(request["timeout"])
            if not on_signal:
                faulthandler.dump_traceback_later(max(timeout - min(5.0, timeout / 4), 0.1), file=sys.stderr)
            try:
                status, detail = _run_block(request["source"], request["where"], namespace, runner)
            finally:
                if not on_signal:
                    faulthandler.cancel_dump_traceback_later()
            sys.stdout.flush()
            sys.stderr.flush()
            reply(request["id"], status, detail)


def _run_block(source: str, where: str, namespace: dict[str, Any], runner: asyncio.Runner) -> tuple[str, str]:
    try:
        reasons = classify(source, set(namespace))
    except SyntaxError as error:
        error.filename = where
        return "failed", "".join(traceback.format_exception_only(error))
    if reasons:
        return "skipped", "partial example: " + ", ".join(reasons)
    before = dict(namespace)  # holds the old values, so an `is` check below is sound
    try:
        # dont_inherit: this file's `from __future__ import annotations` must not leak into the page
        code = compile(source, where, "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT, dont_inherit=True)
        result = eval(code, namespace)  # noqa: S307 - running the docs' own examples is the point
        if code.co_flags & inspect.CO_COROUTINE:
            runner.run(result)
    except BaseException as error:  # noqa: BLE001 - SystemExit from an example is its failure too
        if isinstance(error, KeyboardInterrupt):
            raise
        detail = _format(error)
        if _changed(before, namespace):
            detail += BOUND_BEFORE_FAILING
        return "failed", detail
    return "passed", ""


def _changed(before: dict[str, Any], after: dict[str, Any]) -> bool:
    """Whether a block bound, rebound or deleted a page name (`__builtins__`, which eval adds, aside)."""
    names = (before.keys() | after.keys()) - {"__builtins__"}
    return any(name not in before or name not in after or before[name] is not after[name] for name in names)


def _format(error: BaseException) -> str:
    """The traceback without this file's own frames, so it starts at the page."""
    here = os.path.abspath(__file__)
    tb = error.__traceback__
    while tb is not None and os.path.abspath(tb.tb_frame.f_code.co_filename) == here:
        tb = tb.tb_next
    return "".join(traceback.format_exception(type(error), error, tb))


# --- the parent ------------------------------------------------------------------------------


@dataclass(frozen=True)
class Outcome:
    status: Literal["passed", "skipped", "failed"]
    detail: str


class PageRunner:
    """The parent side: one child interpreter for one page, started on the first block."""

    def __init__(self, timeout: float = 60.0) -> None:
        self.timeout = timeout
        self._root = Path(tempfile.mkdtemp(prefix="bast-docs-"))
        self.workdir = str(self._root / "cwd")
        os.mkdir(self.workdir)
        self._proc: subprocess.Popen[str] | None = None
        self._lines: queue.Queue[str | None] = queue.Queue()
        self._stderr: IO[bytes] | None = None
        self._stderr_path: Path | None = None
        self._starts = 0
        self._closed = False

    def run(self, source: str, where: str) -> Outcome:
        if self._closed:
            raise RuntimeError("PageRunner is closed")
        if self._proc is None or self._proc.poll() is not None:
            started = self._start()
            if started is not None:
                return started
        proc = self._proc
        assert proc is not None and proc.stdin is not None
        request_id = uuid.uuid4().hex
        request = {"id": request_id, "source": source, "where": where, "timeout": self.timeout}
        try:
            proc.stdin.write(json.dumps(request) + "\n")
            proc.stdin.flush()
        except (BrokenPipeError, OSError):
            return self._died()
        try:
            line = self._lines.get(timeout=self.timeout)
        except queue.Empty:
            tail = self._hang_trace()
            self._stop()
            detail = (
                f"{where}: timed out after {self.timeout:g}s; the example process was killed and the next "
                f"block starts a new one, so {NAMES_LOST}"
            )
            if tail:
                detail += "\n--- its stderr (last lines; where it hung) ---\n" + tail
            return Outcome("failed", detail)
        if line is None:
            return self._died()
        answer = _parse_reply(line, request_id)
        if answer is None:
            # a block wrote to the protocol's fd: nothing the child says next can be trusted
            self._stop()
            return Outcome("failed", f"{where}: {OUT_OF_STEP}, so {NAMES_LOST}")
        return answer

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._stop()
        shutil.rmtree(self._root, ignore_errors=True)

    def __enter__(self) -> PageRunner:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- internals --

    def _start(self) -> Outcome | None:
        self._stop()
        self._starts += 1
        self._stderr_path = self._root / f"stderr-{self._starts}.log"
        self._stderr = open(self._stderr_path, "wb")  # noqa: SIM115 - lives as long as the child
        env = _child_env(os.environ)
        self._lines = queue.Queue()
        self._proc = subprocess.Popen(
            [sys.executable, "-u", str(Path(__file__).resolve())],
            cwd=self.workdir,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self._stderr,
            text=True,
            encoding="utf-8",
            start_new_session=True,
        )
        threading.Thread(target=_pump, args=(self._proc.stdout, self._lines), daemon=True).start()
        try:
            ready = self._lines.get(timeout=max(self.timeout, STARTUP_TIMEOUT))
        except queue.Empty:
            self._stop()
            return Outcome("failed", "the example process did not start in time")
        if ready is None:
            return self._died()
        return None

    def _died(self) -> Outcome:
        proc = self._proc
        code = proc.wait() if proc is not None else None
        tail = self._stderr_tail()
        self._stop()
        detail = (
            f"the example process exited (code {code}); the next block starts a new one, "
            f"so {NAMES_LOST}"
        )
        if tail:
            detail += "\n--- its stderr (last lines) ---\n" + tail
        return Outcome("failed", detail)

    def _hang_trace(self) -> str:
        """The hung child's stack trace, or the end of its stderr when no trace comes."""
        proc = self._proc
        path = self._stderr_path
        if proc is None or path is None or proc.poll() is not None or not hasattr(signal, "SIGUSR1"):
            return _from_last_trace(self._stderr_tail(), _TRACE_HEADERS)
        start = path.stat().st_size
        with contextlib.suppress(OSError):
            os.kill(proc.pid, signal.SIGUSR1)
        deadline = time.monotonic() + TRACE_WAIT
        size = start
        while time.monotonic() < deadline:
            time.sleep(0.05)
            grown = path.stat().st_size
            if grown > start and grown == size:
                break  # it grew, then stopped growing: the trace is written
            size = grown
        with open(path, "rb") as stderr:
            stderr.seek(start)
            trace = stderr.read().decode("utf-8", errors="replace").strip()
        return trace[:STDERR_TAIL * 2] if trace else _from_last_trace(self._stderr_tail(), _TRACE_HEADERS)

    def _stderr_tail(self) -> str:
        if self._stderr is not None:
            with contextlib.suppress(OSError):
                self._stderr.flush()
        if self._stderr_path is None or not self._stderr_path.exists():
            return ""
        data = self._stderr_path.read_bytes()[-STDERR_TAIL:]
        return data.decode("utf-8", errors="replace").strip()

    def _stop(self) -> None:
        proc, self._proc = self._proc, None
        if proc is not None:
            if proc.poll() is None:
                with contextlib.suppress(OSError):
                    if hasattr(os, "killpg"):
                        os.killpg(proc.pid, signal.SIGKILL)
                    else:  # pragma: no cover - Windows
                        proc.kill()
            for stream in (proc.stdin, proc.stdout):
                if stream is not None:
                    with contextlib.suppress(OSError):
                        stream.close()
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=30)
        if self._stderr is not None:
            self._stderr.close()
            self._stderr = None


def _child_env(environ: Mapping[str, str]) -> dict[str, str]:
    """The allowlisted part of `environ`: no Bast setting, token or key reaches an example."""
    env = {
        key: value
        for key, value in environ.items()
        if key.upper() in ENV_ALLOWLIST or key.upper().startswith(ENV_ALLOWED_PREFIXES)
    }
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _parse_reply(line: str, request_id: str) -> Outcome | None:
    """The child's answer to request `request_id`, or None for any line that is not exactly that."""
    try:
        answer: object = json.loads(line)
    except ValueError:
        return None
    if not isinstance(answer, dict):
        return None
    fields = cast("dict[str, object]", answer)
    status, detail = fields.get("status"), fields.get("detail")
    if fields.get("id") != request_id or not isinstance(detail, str):
        return None
    if status == "passed":
        return Outcome("passed", detail)
    if status == "skipped":
        return Outcome("skipped", detail)
    if status == "failed":
        return Outcome("failed", detail)
    return None


def _from_last_trace(text: str, headers: tuple[str, ...]) -> str:
    """`text` from the last stack-trace header on, or all of it when there is none."""
    start = max(text.rfind(header) for header in headers)
    return text[start:] if start >= 0 else text


def _pump(stream: IO[str] | None, lines: queue.Queue[str | None]) -> None:
    if stream is not None:
        with contextlib.suppress(ValueError, OSError):
            for line in stream:
                lines.put(line)
    lines.put(None)


if __name__ == "__main__":
    child_main()
