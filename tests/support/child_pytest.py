"""Run a copied example project's own tests in a child pytest, on a database of the child's own.

The child must not inherit what points at the parent's database: `BAST_TEST_DATABASE_URL` and
`TEST_DATABASE_URL` (which the test suite rewrites to the parent worker's database, so the child
would empty and drop the parent's tables), `DATABASE_URL`, and anything that says it is under pytest
or xdist. Left alone, the child chooses SQLite under its own `tmp_path`; `run_child_pytest` checks that
it did, through a probe plugin that records the database the plugin picked.
"""

import os
import subprocess
import sys
from pathlib import Path

__all__ = ["child_environment", "run_child_pytest"]

_REMOVED = (
    "BAST_TEST_DATABASE_URL",
    "TEST_DATABASE_URL",
    "TEST_REDIS_URL",
    "DATABASE_URL",
    "APP_KEY",
    "APP_ENV",
    "PYTEST_CURRENT_TEST",
    "BAST_TEST_ALLOW_ANY_DATABASE",
)

PROBE_FILE = "BAST_CHILD_PROBE_FILE"
_PROBE_DIR = Path(__file__).parent / "child_probe"


def child_environment(probe_file: Path | None = None) -> dict[str, str]:
    """`os.environ` without the database, key and pytest/xdist variables of the parent."""
    environment = {
        key: value
        for key, value in os.environ.items()
        if key not in _REMOVED and not key.startswith("PYTEST_XDIST_") and key != "PYTEST_ADDOPTS"
    }
    if probe_file is not None:
        environment[PROBE_FILE] = str(probe_file)
        environment["PYTHONPATH"] = os.pathsep.join(filter(None, [str(_PROBE_DIR), environment.get("PYTHONPATH")]))
    return environment


def run_child_pytest(project: Path, *, timeout: int = 120) -> subprocess.CompletedProcess[str]:
    """`python -m pytest -q` in `project`, with `child_environment`; asserts that it ran on SQLite."""
    probe = project.parent / f"{project.name}-probe.txt"
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "bast_child_probe"],
        capture_output=True,
        text=True,
        cwd=project,
        env=child_environment(probe),
        timeout=timeout,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    chosen = probe.read_text() if probe.exists() else "(the probe did not run)"
    assert chosen.startswith("sqlite"), f"the child pytest should run on its own SQLite, it chose: {chosen}"
    return result
