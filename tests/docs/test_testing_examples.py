"""The examples the testing pages (docs/testing/) show run as written.

`examples/memos` is the project the pages use for the audit log and the tool door. Its own tests are the
code the pages include, so this runs them, from a copy of the project, with the plugin and then by hand.
The notes app's tests (the rest of what the pages show) run in `tests/e2e/test_notes.py`.
"""

import shutil
from pathlib import Path

import pytest

from tests.support.child_pytest import child_environment, run_child_pytest

REPO = Path(__file__).resolve().parents[2]


def test_the_memos_examples_pass(tmp_path: Path) -> None:
    project = tmp_path / "memos"
    shutil.copytree(REPO / "examples" / "memos", project, ignore=shutil.ignore_patterns("__pycache__", "*.db"))
    run_child_pytest(project)


def test_the_child_environment_has_nothing_of_the_parents_database(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("BAST_TEST_DATABASE_URL", "TEST_DATABASE_URL", "TEST_REDIS_URL", "DATABASE_URL", "APP_KEY"):
        monkeypatch.setenv(name, "parent")
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw0")
    monkeypatch.setenv("PYTEST_XDIST_WORKER_COUNT", "2")
    monkeypatch.setenv("KEEP_ME", "yes")
    environment = child_environment()
    assert not [k for k in environment if k.startswith(("PYTEST_XDIST_", "PYTEST_CURRENT")) or "DATABASE_URL" in k]
    assert "TEST_REDIS_URL" not in environment and "APP_KEY" not in environment
    assert environment["KEEP_ME"] == "yes"
