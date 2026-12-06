"""Run the Python examples of a docs page, each page in its own fresh interpreter.

`pytest docs` (docs/conftest.py) hands every untitled ```python block of a page to one `PageRunner`.
The runner starts a child Python (this file, run as a script) in an empty temporary directory, with
the developer's settings removed from the environment, so a page sees what a reader's fresh shell
sees and Bast's process-wide registries never leak from one page into another.

A block runs only when it is *complete*: every name it uses is defined by itself, by an earlier
block of the page that ran, or by a builtin, and every module it imports is installed. Otherwise it
is *partial* (a snippet of a larger project) and is skipped with the reason. `classify` decides.

This module must not import pytest: the child imports it on every page.
"""

from __future__ import annotations

import ast
import asyncio
import builtins
import contextlib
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
import traceback
import types
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any, Literal

CLEAN_ENV_PREFIXES: tuple[str, ...] = (
    "DATABASE_",
    "APP_KEY",
    "REDIS_",
    "TEST_",
    "BAST_",
    "MAIL_",
    "STORAGE_",
    "S3_",
    "AWS_",
)

INCLUDE_MARKER = "--8<--"
NAMES_LOST = "names earlier blocks of this page defined are lost"
BOUND_BEFORE_FAILING = "\n(later blocks of this page still see the names it bound before failing)"
STARTUP_TIMEOUT = 120.0  # starting a child is not the block's time; a loaded machine can be slow
STDERR_TAIL = 3000
_WRAPPER = "__block__"
_MODULE_NAMES = frozenset({"__name__", "__doc__", "__builtins__", "__annotations__"})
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
    reasons = {f"uses {name}" for name in _free_names(source, tree) - defined - _BUILTINS - _MODULE_NAMES}
    reasons |= _import_reasons(tree)
    return sorted(reasons)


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

    def visit(table: symtable.SymbolTable) -> None:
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
                if symbol.is_referenced() and symbol.is_global():
                    used.add(name)
        for child in table.get_children():
            visit(child)

    visit(module)
    return used - bound


def _import_reasons(tree: ast.Module) -> set[str]:
    reasons: set[str] = set()
    modules: set[str] = set()
    for node in ast.walk(tree):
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


def _installed(module: str) -> bool:
    if module in sys.modules:
        return True
    try:
        return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError):
        return False


# --- the child -------------------------------------------------------------------------------


def child_main() -> None:
    """Serve one page: a JSON line in (`source`, `where`), a JSON line out (`status`, `detail`)."""
    # the protocol keeps the real stdout; everything the examples print (or a subprocess they start
    # writes to fd 1) goes to stderr instead
    protocol = os.fdopen(os.dup(1), "w", encoding="utf-8", buffering=1)
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    sys.path[0] = ""  # like `python -c`: the working directory, not docs/
    # the page's namespace is a real `__main__` module, so dataclasses, typing.get_type_hints and
    # pickle find the page's names where they look for them
    main = types.ModuleType("__main__")
    sys.modules["__main__"] = main
    namespace: dict[str, Any] = main.__dict__

    def reply(status: str, detail: str) -> None:
        protocol.write(json.dumps({"status": status, "detail": detail}) + "\n")
        protocol.flush()

    protocol.write(json.dumps({"ready": True}) + "\n")
    protocol.flush()
    with asyncio.Runner() as runner:
        for line in sys.stdin:
            if not line.strip():
                continue
            request = json.loads(line)
            status, detail = _run_block(request["source"], request["where"], namespace, runner)
            sys.stdout.flush()
            sys.stderr.flush()
            reply(status, detail)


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
        try:
            proc.stdin.write(json.dumps({"source": source, "where": where}) + "\n")
            proc.stdin.flush()
        except (BrokenPipeError, OSError):
            return self._died()
        try:
            line = self._lines.get(timeout=self.timeout)
        except queue.Empty:
            self._stop()
            return Outcome(
                "failed",
                f"{where}: timed out after {self.timeout:g}s; the example process was killed and the next "
                f"block starts a new one, so {NAMES_LOST}",
            )
        if line is None:
            return self._died()
        answer = json.loads(line)
        return Outcome(answer["status"], answer["detail"])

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
        settings = _settings_names()
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(CLEAN_ENV_PREFIXES) and key.upper() not in settings
        }
        env["PYTHONDONTWRITEBYTECODE"] = "1"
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


def _settings_names() -> frozenset[str]:
    """Every environment variable Bast's settings read (`QUEUE_DRIVER`, `APP_URL`, ...)."""
    try:
        from bast.settings import Settings
    except ImportError:  # pragma: no cover - the runner is only used where Bast is installed
        return frozenset()
    return frozenset(name.upper() for name in Settings.model_fields)


def _pump(stream: IO[str] | None, lines: queue.Queue[str | None]) -> None:
    if stream is not None:
        with contextlib.suppress(ValueError, OSError):
            for line in stream:
                lines.put(line)
    lines.put(None)


if __name__ == "__main__":
    child_main()
