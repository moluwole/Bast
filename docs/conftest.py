"""`pytest docs`: run every complete ```python example of the docs, each page in a fresh interpreter.

A block that is a snippet of a larger project (it uses a name or imports a module it never
defines) is skipped with the reason: `pytest docs -rs` lists them. A complete block that cannot run
here (it needs a server) takes `<!-- skip: next -->` on the line before it. Titled blocks
(```python title="app.py"```) are files of a project and are not collected here.
How it works: docs/examples_runner.py. The main suite (`uv run pytest`) never collects docs/.
"""

import importlib.util
import sys
from collections.abc import Generator
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from sybil import Example, Sybil
from sybil.parsers.markdown import CodeBlockParser, SkipParser

ROOT = Path(__file__).resolve().parent.parent
SPLITS_PAGES = frozenset({"load", "worksteal", "loadgroup"})


def _load_runner() -> ModuleType:
    name = "bast_docs_examples_runner"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name("examples_runner.py"))
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


examples_runner = _load_runner()


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config: pytest.Config) -> None:
    # A page's blocks share one namespace (one child), so they must stay on one xdist worker.
    # `load` (what `-n auto` alone means), `worksteal` and `loadgroup` spread a page's blocks across
    # workers; `loadfile` keeps each page whole. `loadscope`, `each` and `no` already do.
    if getattr(config.option, "dist", None) in SPLITS_PAGES:
        config.option.dist = "loadfile"


def setup(namespace: dict[str, Any]) -> None:
    namespace["_runner"] = examples_runner.PageRunner()


def teardown(namespace: dict[str, Any]) -> None:
    namespace["_runner"].close()


def evaluate(example: Example) -> str | None:
    path = Path(example.path).resolve()
    try:
        where = f"{path.relative_to(ROOT).as_posix()}:{example.line}"
    except ValueError:
        where = f"{path}:{example.line}"
    outcome = example.namespace["_runner"].run(example.parsed, where)
    if outcome.status == "skipped":
        pytest.skip(outcome.detail)  # pytest_runtest_makereport reports it at the page's line
    if outcome.status == "failed":
        return outcome.detail
    return None


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo[None]) -> Generator[None, Any, None]:
    """Report a skipped block at its page and line, not at the pytest or Sybil line that raised."""
    outcome = yield
    report: pytest.TestReport = outcome.get_result()
    example = getattr(item, "example", None)
    if not report.skipped or not isinstance(example, Example) or not isinstance(report.longrepr, tuple):
        return
    path = Path(example.path).resolve()
    try:
        page = path.relative_to(item.config.rootpath).as_posix()
    except ValueError:
        page = str(path)
    report.longrepr = (page, example.line, report.longrepr[2])


pytest_collect_file = Sybil(
    parsers=[CodeBlockParser(language="python", evaluator=evaluate), SkipParser()],
    patterns=["*.md"],
    setup=setup,
    teardown=teardown,
).pytest()
