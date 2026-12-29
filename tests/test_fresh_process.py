"""The `fresh_process` fixture (tests/conftest.py): it leaves no module behind whose registrations it forgot, and a
thread may import a module while it runs.

ClickUp 17tnw2bpzzd: in a partial run where nothing imported the shop models at collection, a test that
built the shop app inside `fresh_process` imported `tests.support.shop_models` for the first time inside
the fixture's registry snapshot. The snapshot forgot the models declared inside (Customer, Order, ...), but
the module stayed in `sys.modules`, so the next import of the shop reused it without declaring them again:
`tests/test_cli.py` then generated migrations with no `orders` table. The full suite hid it, because other
test modules import the shop models at collection, outside any snapshot.

The regression runs the failing shape in a pytest subprocess, where nothing has imported the shop models
before `fresh_process` does (in this process other test modules imported them at collection).
"""

import importlib
import os
import subprocess
import sys
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import ModuleType

import pytest

REPO = Path(__file__).resolve().parent.parent
DRIVER = "tests/support/fresh_process_driver.py::test_build_the_shop_app_in_a_fresh_process"


def test_the_cli_migrations_see_the_shop_models_after_a_fresh_process_first_imported_them(tmp_path: Path) -> None:
    """The subset that failed: a test builds the shop in `fresh_process` before anything else imported the
    shop models, then a CLI test generates and runs the shop's migrations, which must include `orders`;
    no model is mapped twice on the way (SQLAlchemy would warn that a class was replaced)."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("PYTEST_")}  # not an xdist worker
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:randomly",
            "-p",
            "no:xdist",
            "-p",
            "no:cacheprovider",
            "-W",
            "error::sqlalchemy.exc.SAWarning",
            f"--basetemp={tmp_path / 'basetemp'}",
            DRIVER,
            "tests/test_cli.py::test_migration_run_creates_tables",
        ],
        check=False,  # the assertion below shows the run's output
        capture_output=True,
        text=True,
        cwd=REPO,
        env=env,
        timeout=300,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "2 passed" in result.stdout, result.stdout


class _ImportsFromAThread(str):
    """A name in `sys.modules` that has another thread import a new module each time a loop looks at it: what a
    library's thread does to such a loop by chance happens every time."""

    folder: Path
    imported: list[str]

    def startswith(self, *args: object) -> bool:
        name = f"imported_meanwhile_{len(self.imported)}"
        (self.folder / f"{name}.py").touch()
        importlib.invalidate_caches()
        with ThreadPoolExecutor(max_workers=1) as thread:
            thread.submit(importlib.import_module, name).result(timeout=30)
        self.imported.append(name)
        return False


@pytest.fixture
def imports_from_a_thread(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[str], list[str]]]:
    """Add such a name to `sys.modules`; the answer is the list of what the thread imported, one for each look.

    Set up before `fresh_process`, so its last check runs after that fixture's clean-up."""
    monkeypatch.syspath_prepend(tmp_path)
    added: list[str] = []
    imported: list[str] = []

    def add(text: str) -> list[str]:
        name = _ImportsFromAThread(text)
        name.folder, name.imported = tmp_path, imported
        sys.modules[name] = ModuleType(text)
        added.append(text)
        return imported

    try:
        yield add
        assert len(imported) == 4, "the clean-up looks at the new name twice and at the old one once"
    finally:
        for name in (*added, *imported):
            sys.modules.pop(name, None)


def test_a_thread_may_import_a_module_while_fresh_process_runs(
    imports_from_a_thread: Callable[[str], list[str]], request: pytest.FixtureRequest
) -> None:
    """ClickUp 17tnw2bwzwx: `fresh_process` looped over `sys.modules` itself, so an import from another thread
    ended an unrelated test with "dictionary changed size during iteration", in its set-up or its clean-up."""
    imported = imports_from_a_thread("there_before_fresh_process")
    request.getfixturevalue("fresh_process")
    assert len(imported) == 1, "the set-up looks at every name once"
    imports_from_a_thread("first_imported_inside_fresh_process")
