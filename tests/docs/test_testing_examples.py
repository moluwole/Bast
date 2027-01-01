"""The examples the testing pages (docs/testing/) show run as written.

`examples/memos` is the project the pages use for the audit log and the tool door. Its own tests are the
code the pages include, so this runs them, from a copy of the project, with the plugin and then by hand.
The notes app's tests (the rest of what the pages show) run in `tests/e2e/test_notes.py`.
"""

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.support.child_pytest import child_environment, run_child_pytest

REPO = Path(__file__).resolve().parents[2]


def test_the_memos_examples_pass(tmp_path: Path) -> None:
    project = tmp_path / "memos"
    shutil.copytree(REPO / "examples" / "memos", project, ignore=shutil.ignore_patterns("__pycache__", "*.db"))
    run_child_pytest(project)


def test_the_notes_additions_on_the_jobs_mail_storage_page_pass(tmp_path: Path) -> None:
    """The quote action, its test and the contract suites that page adds to the notes app run as written."""
    project = tmp_path / "notes"
    shutil.copytree(
        REPO / "examples" / "notes",
        project,
        ignore=shutil.ignore_patterns("__pycache__", "outbox", "storage", "*.db", "extras"),
    )
    extras = REPO / "examples" / "notes" / "extras"
    shutil.copy(extras / "quote_action.py", project / "actions" / "quote.py")
    shutil.copy(extras / "quote_tests.py", project / "tests" / "test_quote.py")
    shutil.copy(extras / "contract_tests.py", project / "tests" / "test_contracts.py")
    panther = Path(sys.executable).parent / "panther"
    made = subprocess.run(
        [str(panther), "create:mailer", "Postmark"], capture_output=True, text=True, cwd=project, timeout=60
    )
    assert made.returncode == 0, made.stdout + made.stderr
    result = run_child_pytest(project)
    assert " passed" in result.stdout


def test_the_child_environment_has_nothing_of_the_parents_database(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("BAST_TEST_DATABASE_URL", "TEST_DATABASE_URL", "TEST_REDIS_URL", "DATABASE_URL", "APP_KEY", "APP_ENV"):
        monkeypatch.setenv(name, "parent")
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw0")
    monkeypatch.setenv("PYTEST_XDIST_WORKER_COUNT", "2")
    monkeypatch.setenv("KEEP_ME", "yes")
    environment = child_environment()
    assert not [k for k in environment if k.startswith(("PYTEST_XDIST_", "PYTEST_CURRENT")) or "DATABASE_URL" in k]
    assert "TEST_REDIS_URL" not in environment and "APP_KEY" not in environment
    assert "APP_ENV" not in environment  # an example's suite must say it is a test itself (17tnw2bv6un)
    assert environment["KEEP_ME"] == "yes"
