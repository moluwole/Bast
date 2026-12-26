"""After collection, tests/conftest.py takes what is already loaded out of the garbage collector's scans
(`gc.freeze`): walking a million objects that live to the end of the run was about an eighth of the suite's time."""

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROBE = """
import gc

def pytest_runtestloop(session):
    test = session.items[0].function
    late = not any(thing is test for thing in gc.get_objects())  # which leaves out what is frozen
    print(f"FROZEN {gc.get_freeze_count()} LATE {late} ENABLED {gc.isenabled()}")
"""


def test_what_collection_loaded_is_frozen_and_the_collector_stays_on(tmp_path: Path) -> None:
    """In a process of its own: tests/test_json_cost.py unfreezes whatever process it runs in."""
    (tmp_path / "freeze_probe.py").write_text(PROBE)
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_XDIST_") and k != "PYTEST_ADDOPTS"}
    for name in ("TEST_DATABASE_URL", "BAST_TEST_DATABASE_URL", "TEST_REDIS_URL"):
        env.pop(name, None)
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(tmp_path), env.get("PYTHONPATH")]))
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-s", "-p", "freeze_probe", "-p", "no:cacheprovider", "tests/test_test_selection.py::test_a_test_stays_in_its_shard"],
        cwd=ROOT, capture_output=True, text=True, timeout=120, check=False, env=env,
    )
    assert result.returncode == 0, result.stdout[-2000:] + result.stderr[-2000:]
    (line,) = [line for line in result.stdout.splitlines() if line.startswith("FROZEN ")]
    _, frozen, _, late, _, enabled = line.split()
    assert int(frozen) > 100_000, line  # Bast, SQLAlchemy and the rest: several hundred thousand objects
    assert late == "True", "frozen after the test modules load, not before"
    assert enabled == "True", "tests still collect what they make"
