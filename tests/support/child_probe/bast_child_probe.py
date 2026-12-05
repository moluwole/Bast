"""A pytest plugin for the child of `tests/support/child_pytest.py`: records which database the Bast
plugin would pick for this session (the scheme only, never a URL) in the file named by the environment."""

import os
from pathlib import Path


def pytest_sessionfinish(session: object) -> None:
    from bast.testing.database import test_database_url

    target = os.environ.get("BAST_CHILD_PROBE_FILE")
    if target:
        Path(target).write_text(test_database_url(Path("/probe")).split("://", 1)[0])
