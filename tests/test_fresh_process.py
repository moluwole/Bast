"""The `fresh_process` fixture (tests/conftest.py) leaves no module behind whose registrations it forgot.

ClickUp 17tnw2bpzzd: in a partial run where nothing imported the shop models at collection, a test that
built the shop app inside `fresh_process` imported `tests.support.shop_models` for the first time inside
the fixture's registry snapshot. The snapshot forgot the models declared inside (Customer, Order, ...), but
the module stayed in `sys.modules`, so the next import of the shop reused it without declaring them again:
`tests/test_cli.py` then generated migrations with no `orders` table. The full suite hid it, because other
test modules import the shop models at collection, outside any snapshot.

The regression runs the failing shape in a pytest subprocess, where nothing has imported the shop models
before `fresh_process` does (in this process other test modules imported them at collection).
"""

import os
import subprocess
import sys
from pathlib import Path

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
