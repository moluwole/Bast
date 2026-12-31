"""How the suite is split for CI: `--shard K/N` runs one of N disjoint parts, and the `serial` tests run on
their own after the parallel ones (tests/support/selection.py, wired in tests/conftest.py).

A test is serial when it measures time or flakes when it shares the CPU: run beside other workers it fails
for reasons that are not bugs. CI runs `pytest -n auto -m "not serial"` and then `pytest -m serial`, so
these tests still run, on every database, just one at a time."""

import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

from tests.support.selection import SERIAL, is_serial, parse_shard, shard_of

ROOT = Path(__file__).resolve().parents[1]
CI = ROOT / ".github" / "workflows" / "ci.yml"
MATRIX_JOBS = {"test-sqlite-312": 3, "test-sqlite-313": 3, "test-sqlite-314": 3, "test-mysql": 4, "test-mariadb": 2, "test-mssql": 3}
"""Sharded by a matrix, each into this many parts: enough that a slow run stays well inside its time limits. The parts are
the same everywhere: a hash of the test id (tests/conftest.py's `--shard`). SQLite has a job per Python, each with a
`<job>-passed` job that carries the required name (tests/test_ci_workflow.py)."""
SPLIT_JOBS = ("test-postgres-312", "test-postgres-314")
"""The first of two shards, one job per Python, each under its required name; `<job>-2` is the second. Not a matrix: a
job skipped by its `if` keeps its name (tests/test_ci_workflow.py)."""
JSON_COST = "tests/test_json_cost.py"
"""Times the JSON codec and touches no database, so it runs once per Python, in the `json-cost` job, not in every
database job."""
PROOFS_ELSEWHERE = '"${proofs[@]/#/--deselect=}"'  # SQL Server's live proofs have a step of their own


@pytest.mark.parametrize(
    "nodeid",
    [
        "tests/ai/test_usage.py::test_redis_usage_totals",
        "tests/ai/test_usage_retry.py::test_a_full_queue_drops_the_oldest_and_says_how_many",
        "tests/test_json_cost.py::test_no_body_costs_much_more_than_the_costliest_ordinary_body",
        "tests/subscriptions/test_delivery.py::test_a_burst_of_updates_to_one_record_reaches_a_prompt_client",
    ],
)
def test_the_timing_sensitive_tests_are_serial(nodeid: str) -> None:
    assert is_serial(nodeid)


@pytest.mark.parametrize(
    "nodeid",
    [
        "tests/ai/test_totals.py::test_each_record_has_its_own_record_id",
        "tests/test_json_depth.py::test_x",
        "tests/subscriptions/test_schema.py::test_x",
        "tests/test_json_cost_helpers.py::test_x",  # a prefix of a serial file's name is not that file
    ],
)
def test_other_tests_are_not_serial(nodeid: str) -> None:
    assert not is_serial(nodeid)


def test_every_serial_entry_says_why() -> None:
    assert SERIAL, "no serial tests"
    for path, reason in SERIAL.items():
        assert path.startswith("tests/") and reason.strip(), path


def test_every_serial_file_exists() -> None:
    """A renamed or deleted file would leave its entry matching nothing, and its tests, under the new name, in the
    parallel run."""
    missing = [path for path in SERIAL if not (ROOT / path).is_file()]
    assert missing == [], "update tests/support/selection.py: these serial files do not exist"


@pytest.mark.parametrize("value, expected", [("1/2", (1, 2)), ("2/2", (2, 2)), ("3/3", (3, 3)), (" 1/1 ", (1, 1))])
def test_parse_shard(value: str, expected: tuple[int, int]) -> None:
    assert parse_shard(value) == expected


@pytest.mark.parametrize("value", ["0/2", "3/2", "1/0", "2", "a/b", "1/2/3", ""])
def test_parse_shard_refuses_what_is_not_k_of_n(value: str) -> None:
    with pytest.raises(pytest.UsageError, match="--shard"):
        parse_shard(value)


def test_every_test_is_in_exactly_one_shard_and_the_shards_are_near_even() -> None:
    ids = [f"tests/test_m{m}.py::test_{t}[{p}]" for m in range(40) for t in range(25) for p in ("a", "b")]
    for count in (1, 2, 3, 4):
        shards = [shard_of(nodeid, count) for nodeid in ids]
        assert set(shards) == set(range(1, count + 1))
        sizes = [shards.count(k) for k in range(1, count + 1)]
        assert max(sizes) - min(sizes) < len(ids) * 0.05, sizes  # within 5% of the whole


def test_a_test_stays_in_its_shard() -> None:
    """The shard is a function of the test's id alone: what else is collected never moves a test."""
    nodeid = "tests/test_rest.py::test_list[sqlite]"
    assert shard_of(nodeid, 3) == shard_of(nodeid, 3)
    assert shard_of(nodeid, 1) == 1


def _collected(*args: str) -> set[str]:
    # Not as an xdist worker: the child would rewrite the database and Redis URLs once more, for itself.
    env = {key: value for key, value in os.environ.items() if not key.startswith("PYTEST_XDIST_")}
    for name in ("TEST_DATABASE_URL", "BAST_TEST_DATABASE_URL", "TEST_REDIS_URL"):
        env.pop(name, None)  # collecting needs no database or Redis
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider", *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
        env=env,
    )
    assert result.returncode == 0, result.stdout[-2000:] + result.stderr[-2000:]
    return {line for line in result.stdout.splitlines() if "::" in line}


def test_the_shards_of_a_real_collection_are_disjoint_and_cover_it() -> None:
    paths = ("tests/ai", "tests/docs")
    whole = _collected(*paths)
    first, second = _collected(*paths, "--shard", "1/2"), _collected(*paths, "--shard", "2/2")
    assert first and second
    assert first.isdisjoint(second)
    assert first | second == whole


def test_the_serial_mark_selects_the_serial_tests() -> None:
    serial = _collected("tests/ai", "-m", "serial")
    parallel = _collected("tests/ai", "-m", "not serial")
    assert serial and parallel and serial.isdisjoint(parallel)
    assert all(nodeid.startswith("tests/ai/test_usage") for nodeid in serial)
    assert not any(nodeid.startswith(("tests/ai/test_usage.py", "tests/ai/test_usage_retry.py")) for nodeid in parallel)


def _ci_jobs() -> dict[str, Any]:
    return cast("dict[str, Any]", yaml.safe_load(CI.read_text())["jobs"])


def _pytest_runs(job: dict[str, Any]) -> list[str]:
    return [step["run"] for step in job["steps"] if "pytest" in str(step.get("run", ""))]


@pytest.mark.parametrize("name", MATRIX_JOBS)
def test_each_matrix_job_runs_its_shard_in_parallel_then_its_serial_tests(name: str) -> None:
    job = _ci_jobs()[name]
    count = MATRIX_JOBS[name]
    assert job["strategy"]["matrix"]["shard"] == list(range(1, count + 1)), "shards are numbered 1..N"
    assert set(job["strategy"]["matrix"]) <= {"python-version", "shard"}, "an `exclude` would drop a part"
    assert f"shard ${{{{ matrix.shard }}}}/{count}" in job["name"]
    assert job["strategy"]["fail-fast"] is False, "a failing shard must not cancel the others"
    runs = [" ".join(run.split()) for run in _pytest_runs(job)]
    shard = f"--shard ${{{{ matrix.shard }}}}/{count}"
    parallel = [run for run in runs if "-n auto" in run]
    serial = [run for run in runs if re.search(r"-m serial\b", run)]
    assert len(parallel) == 1 and '-m "not serial"' in parallel[0] and shard in parallel[0], runs
    assert len(serial) == 1 and "-n " not in serial[0] and shard in serial[0], runs
    assert all(shard in run for run in runs), "every pytest step of a shard runs only its shard"
    commands = [run[run.index("uv run pytest"):].replace(PROOFS_ELSEWHERE, "").strip() for run in (*parallel, *serial)]
    assert commands == [
        f'uv run pytest -n auto -m "not serial" {shard}',
        f"uv run pytest -m serial {shard} --ignore={JSON_COST}",
    ], "the whole shard, but for the JSON cost tests"
    _assert_serial_step_runs_after_a_failure(job)


@pytest.mark.parametrize("name", SPLIT_JOBS)
def test_each_split_job_and_its_second_half_run_the_two_shards(name: str) -> None:
    """Branch protection requires `test-postgres (3.12)` and `test-postgres (3.14)` by name: the first shard
    carries the name, the second says it is one. The two are the same job but for the shard."""
    jobs = _ci_jobs()
    first, second = jobs[name], jobs[f"{name}-2"]
    database, version = name.rsplit("-", 1)
    python = f"{version[0]}.{version[1:]}"
    assert first["name"] == f"{database} ({python})"
    assert second["name"] == f"{database} ({python}, shard 2/2)"
    assert [job["env"]["SHARD"] for job in (first, second)] == ["1/2", "2/2"]
    for job in (first, second):
        assert "strategy" not in job
        runs = [" ".join(run.split()) for run in _pytest_runs(job)]
        assert runs == [
            'uv run pytest -n auto -m "not serial" --shard "$SHARD"',
            f'uv run pytest -m serial --shard "$SHARD" --ignore={JSON_COST}',
        ], runs
        _assert_serial_step_runs_after_a_failure(job)

    def but_for_the_shard(job: dict[str, Any]) -> dict[str, Any]:
        rest = {key: value for key, value in job.items() if key != "name"}
        return {**rest, "env": {key: value for key, value in job["env"].items() if key != "SHARD"}}

    assert but_for_the_shard(first) == but_for_the_shard(second)


def test_the_json_cost_tests_run_once_per_python_and_in_no_database_job() -> None:
    """Ignored only where a step would run it (the serial steps), and run whole, one test at a time, on every Python.
    No `if` and no `needs`: every pull request runs it."""
    jobs = _ci_jobs()
    for name, job in jobs.items():
        for run in _pytest_runs(job):
            if re.search(r"-m serial\b", run):
                assert f"--ignore={JSON_COST}" in run, name
    job = jobs["json-cost"]
    assert "if" not in job and "needs" not in job and "strategy" not in job
    runs = [" ".join(str(step["run"]).split()) for step in job["steps"] if "run" in step]
    assert runs == [
        "uv sync --locked --extra dev --python 3.12",
        f"uv run pytest {JSON_COST}",
        "uv sync --locked --extra dev --python 3.13",
        f"uv run pytest {JSON_COST}",
        "uv sync --locked --extra dev --python 3.14",
        f"uv run pytest {JSON_COST}",
    ]
    assert is_serial(f"{JSON_COST}::test_x"), "still serial, so no parallel step runs it"


def _assert_serial_step_runs_after_a_failure(job: dict[str, Any]) -> None:
    (parallel_step,) = [step for step in job["steps"] if "-n auto" in str(step.get("run", ""))]
    assert "if" not in parallel_step, "a skipped step would leave its tests out of a green job"
    (serial_step,) = [step for step in job["steps"] if re.search(r"-m serial\b", str(step.get("run", "")))]
    assert serial_step["if"] == "${{ !cancelled() }}", "the serial tests run after a parallel failure too"


def test_every_database_job_is_in_ci() -> None:
    jobs = _ci_jobs()
    halves = {f"{name}-2" for name in SPLIT_JOBS}
    gates = {f"{name}-passed" for name in MATRIX_JOBS if name.startswith("test-sqlite-")}
    assert {name for name in jobs if name.startswith("test-")} == {*MATRIX_JOBS, *SPLIT_JOBS, *halves, *gates}


def test_the_sql_server_proofs_run_once_each_and_on_their_own() -> None:
    """The live proofs step runs `SQL_SERVER_PROOFS` one at a time and fails on a skip; the shard's parallel and
    serial steps deselect the same list, so no proof runs twice or beside other workers."""
    job = _ci_jobs()["test-mssql"]
    assert job["env"]["SQL_SERVER_PROOFS"].split()
    runs = [" ".join(run.split()) for run in _pytest_runs(job)]
    proofs = [run for run in runs if "grep -q SKIPPED" in run]
    assert len(proofs) == 1 and '"${proofs[@]}"' in proofs[0] and "-n " not in proofs[0], runs
    others = [run for run in runs if run not in proofs]
    assert len(others) == 2 and all('"${proofs[@]/#/--deselect=}"' in run for run in others), runs
    assert all('read -ra proofs <<< "$SQL_SERVER_PROOFS"' in run for run in runs), runs
