"""The examples the testing pages (docs/testing/) show run as written.

`examples/memos` is the project the pages use for the audit log and the tool door. Its own tests are the
code the pages include, so this runs them, from a copy of the project, with the plugin and then by hand.
The notes app's tests (the rest of what the pages show) run in `tests/e2e/test_notes.py`.
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def test_the_memos_examples_pass(tmp_path: Path) -> None:
    project = tmp_path / "memos"
    shutil.copytree(REPO / "examples" / "memos", project, ignore=shutil.ignore_patterns("__pycache__", "*.db"))
    environment = {k: v for k, v in os.environ.items() if k not in ("DATABASE_URL", "APP_KEY", "PYTEST_CURRENT_TEST")}
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"],
        capture_output=True,
        text=True,
        cwd=project,
        env=environment,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
