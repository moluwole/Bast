"""The shape of .github/workflows/ci.yml: which jobs a pull request runs, and that required checks always report.

The repository is public on the free plan, so at most 20 jobs run at once. A ``plan`` job classifies the pull
request's changed files (scripts/ci_plan.py) and the other jobs read its outputs:

- A pull request runs each database on one Python (``PR_PYTHON``); push to main, the weekly schedule and a manual
  run take the whole ``PYTHONS`` matrix. A pull request that only touches docs runs typecheck, ``checks``,
  ``json-cost`` and the SQLite leg alone; one that also changes the benchmark's code adds the Postgres leg, where its parity tests run.
- Branch protection requires eight checks by name (``REQUIRED``). GitHub reports a job skipped by a job-level ``if``
  as passing under its ``name:``, while a skipped matrix leg loses its expanded name. So the Postgres legs are
  explicit jobs, and each SQLite leg, a matrix of parts, has a gate: a ``<job>-passed`` job that carries the required
  name, always runs, and fails unless every part passed or ``plan`` left the leg out. Workflow-level ``paths`` would
  leave required checks "Expected" forever.
- It fails open: each gated job runs on ``!cancelled()`` and compares the plan's outputs with ``!= 'false'``, so
  if ``plan`` fails (empty outputs) everything runs.

The ``if`` strings are evaluated by a small, strict evaluator here: an ``if`` it does not know fails the tests, so a
new condition has to be added to it, and to the proofs below, on purpose.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any, cast

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
CI = ROOT / ".github" / "workflows" / "ci.yml"
SCRIPT = ROOT / "scripts" / "ci_plan.py"

REQUIRED = (
    "test-sqlite (3.12)", "test-sqlite (3.13)", "test-sqlite (3.14)", "test-postgres (3.12)", "test-postgres (3.14)",
    "test-postgres (3.12, shard 2/2)", "test-postgres (3.14, shard 2/2)", "typecheck", "json-cost",
)
"""The checks main's branch protection requires: a name here that no job reports would hold up every pull request."""
EXPLICIT = {"sqlite": ("test-sqlite-312", "test-sqlite-313", "test-sqlite-314"), "postgres": ("test-postgres-312", "test-postgres-314")}
SECOND_HALVES = {"sqlite": (), "postgres": tuple(f"{key}-2" for key in EXPLICIT["postgres"])}
"""The second shard of a split leg: a job of its own, gated exactly as the first."""
GATES = {f"{leg}-passed": leg for leg in EXPLICIT["sqlite"]}
"""The job that carries each SQLite leg's required name, and the leg whose parts it answers for."""
MATRIX_JOBS = {"mysql": "test-mysql", "mariadb": "test-mariadb", "mssql": "test-mssql"}
FOLDED = ("checks", "integration")
GONE = ("lockfile", "audit", "architecture", "docs", "test-s3", "docker", "test-mail-py3123", "test-sqlite", "test-postgres")

SUITES_IF = "${{ !cancelled() && needs.plan.outputs.suites != 'false' }}"
FULL_IF = "${{ !cancelled() && needs.plan.outputs.full != 'false' }}"
ALWAYS_IF = "${{ always() }}"
POSTGRES_IF = "${{ !cancelled() && needs.plan.outputs.postgres != 'false' }}"
MATRIX_RE = re.compile(r"""\$\{\{ fromJSON\(needs\.plan\.outputs\.(\w+) \|\| '(\[[^']*\])'\) \}\}""")


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("ci_plan", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ci_plan = _load()


def _workflow() -> dict[Any, Any]:
    return cast("dict[Any, Any]", yaml.safe_load(CI.read_text(encoding="utf-8")))


def _jobs() -> dict[str, dict[str, Any]]:
    return cast("dict[str, dict[str, Any]]", _workflow()["jobs"])


def _on() -> dict[str, Any]:
    workflow = _workflow()
    return cast("dict[str, Any]", workflow["on"] if "on" in workflow else workflow[True])  # YAML 1.1 reads `on` as True


def _name(key: str, job: dict[str, Any]) -> str:
    return str(job.get("name", key))


def _runs(job_if: str | None, outputs: dict[str, str]) -> bool:
    """Whether a job with this `if` runs, for the plan's `outputs` (all '' when `plan` failed). Strict on purpose."""
    if job_if is None or job_if == ALWAYS_IF:
        return True
    if job_if == SUITES_IF:
        return outputs.get("suites", "") != "false"
    if job_if == FULL_IF:
        return outputs.get("full", "") != "false"
    if job_if == POSTGRES_IF:
        return outputs.get("postgres", "") != "false"
    raise AssertionError(f"an `if` the tests do not know: {job_if!r}")


def _pythons(job: dict[str, Any], outputs: dict[str, str]) -> list[str]:
    """The Python versions a matrix job runs, evaluating `fromJSON(needs.plan.outputs.X || '[...]')`."""
    expression = job["strategy"]["matrix"]["python-version"]
    match = MATRIX_RE.fullmatch(expression)
    assert match, f"unexpected python-version matrix: {expression!r}"
    return cast("list[str]", json.loads(outputs.get(match.group(1)) or match.group(2)))


def _running(outputs: dict[str, str]) -> set[str]:
    return {key for key, job in _jobs().items() if _runs(job.get("if"), outputs)}


def test_triggers() -> None:
    on = _on()
    assert on["push"] == {"branches": ["main"]}
    assert "pull_request" in on
    assert on["schedule"] == [{"cron": "23 3 * * 0"}]
    assert "workflow_dispatch" in on


def test_no_workflow_level_path_filters() -> None:
    """Workflow-level `paths` would leave the required checks "Expected" on a pull request it filters out."""
    for event, config in _on().items():
        assert not (isinstance(config, dict) and {"paths", "paths-ignore"} & set(cast("dict[str, Any]", config))), event


def test_the_required_checks_are_explicit_jobs() -> None:
    """Each required name is one job's `name:` (or key), and none comes from a matrix: a skipped matrix leg is not expanded, so it would lose the name."""
    jobs = _jobs()
    for required in REQUIRED:
        matches = [key for key, job in jobs.items() if _name(key, job) == required]
        assert len(matches) == 1, (required, matches)
        assert "strategy" not in jobs[matches[0]], required


def test_the_old_jobs_are_gone() -> None:
    assert not set(GONE) & set(_jobs())


def test_typecheck_and_the_sqlite_pr_leg_wait_for_nothing() -> None:
    jobs = _jobs()
    sqlite = f"test-sqlite-{ci_plan.PR_PYTHON['sqlite'].replace('.', '')}"
    for key in ("typecheck", "json-cost", sqlite):
        assert "needs" not in jobs[key] and "if" not in jobs[key], key


def test_the_plan_job() -> None:
    job = _jobs()["plan"]
    assert job["runs-on"] == "ubuntu-latest" and job["timeout-minutes"] == 5
    checkout = job["steps"][0]
    assert checkout["uses"].startswith("actions/checkout@")
    assert checkout["with"] == {"fetch-depth": 2, "persist-credentials": False}
    (step,) = [step for step in job["steps"] if "ci_plan.py" in str(step.get("run", ""))]
    script = step["run"]
    assert "${{" not in script, "values reach the script through env, not expressions"
    assert "git -c core.quotePath=false diff --name-only --no-renames HEAD^1 HEAD" in script
    assert "CI_PLAN_DIFF_FAILED=1" in script
    assert "git cat-file -e HEAD^1:scripts/ci_plan.py" in script
    assert 'git show HEAD^1:scripts/ci_plan.py > "$RUNNER_TEMP/ci_plan.py"' in script
    assert re.search(r'python3 "\$script" < changed\.txt >> "\$GITHUB_OUTPUT"', script)
    keys = list(ci_plan.plan("push", None))
    assert job["outputs"] == {key: f"${{{{ steps.{step['id']}.outputs.{key} }}}}" for key in keys}


def test_every_job_that_reads_the_plan_fails_open() -> None:
    """`needs: plan` alone would skip the job when plan fails; `!cancelled()` and `!= 'false'` run it instead."""
    for key, job in _jobs().items():
        if key == "plan" or key in GATES:  # a gate has its own rule, proved below
            continue
        if "needs" in job:
            assert job["needs"] == "plan", key
            assert job["if"] in (SUITES_IF, FULL_IF, POSTGRES_IF), key
        else:
            assert "if" not in job, key


def test_a_failed_plan_runs_everything() -> None:
    outputs = {key: "" for key in ci_plan.plan("push", None)}
    assert _running(outputs) == set(_jobs())
    for key in MATRIX_JOBS.values():
        assert _pythons(_jobs()[key], outputs) == list(ci_plan.SERVER_PYTHONS), key


def test_a_docs_only_pull_request_reports_every_required_check() -> None:
    """Every required check either runs or is skipped by a job-level `if` (reported as passing); none waits."""
    outputs = ci_plan.plan("pull_request", ["docs/index.md", "README.md"])
    assert outputs["full"] == "false" and outputs["suites"] == "false"
    jobs = _jobs()
    running = _running(outputs)
    for required in REQUIRED:
        (key,) = [key for key, job in jobs.items() if _name(key, job) == required]
        job = jobs[key]
        assert "strategy" not in job, required
        assert job.get("if") in (None, ALWAYS_IF) or not _runs(job["if"], outputs), f"{required} is neither unconditional nor skipped by its `if`"
    sqlite = f"test-sqlite-{ci_plan.PR_PYTHON['sqlite'].replace('.', '')}"
    assert running == {"plan", "checks", "typecheck", "json-cost", sqlite, *GATES}


def test_a_bench_only_pull_request_adds_the_postgres_leg() -> None:
    """The ladder's parity tests run on Postgres and SQLite: a benchmark code change runs both PR legs, no more."""
    outputs = ci_plan.plan("pull_request", ["bench/ladder/models.py", "bench/RESULTS.md"])
    assert outputs["full"] == "false" and outputs["suites"] == "false" and outputs["postgres"] == "true"
    sqlite = f"test-sqlite-{ci_plan.PR_PYTHON['sqlite'].replace('.', '')}"
    postgres = f"test-postgres-{ci_plan.PR_PYTHON['postgres'].replace('.', '')}"
    assert _running(outputs) == {"plan", "checks", "typecheck", "json-cost", sqlite, postgres, f"{postgres}-2", *GATES}


def test_a_code_pull_request_runs_one_python_per_database() -> None:
    outputs = ci_plan.plan("pull_request", ["src/bast/app.py"])
    jobs = _jobs()
    running = _running(outputs)
    for database, keys in EXPLICIT.items():
        ran = [key for key in keys if key in running]
        assert [jobs[key]["env"]["PYTHON_VERSION"] for key in ran] == [ci_plan.PR_PYTHON[database]], database
        halves = [f"{key}-2" for key in ran if SECOND_HALVES[database]]
        assert [key for key in SECOND_HALVES[database] if key in running] == halves, database
    for database, key in MATRIX_JOBS.items():
        assert key in running
        assert _pythons(jobs[key], outputs) == [ci_plan.PR_PYTHON[database]], database
    assert {"plan", "checks", "typecheck", "json-cost", "integration"} <= running


@pytest.mark.parametrize("event", ["push", "schedule", "workflow_dispatch"])
def test_other_events_run_the_whole_matrix(event: str) -> None:
    outputs = ci_plan.plan(event, [])
    assert _running(outputs) == set(_jobs())
    for key in MATRIX_JOBS.values():
        assert _pythons(_jobs()[key], outputs) == list(ci_plan.SERVER_PYTHONS), key


@pytest.mark.parametrize("database", sorted(EXPLICIT))
def test_the_explicit_legs_match_pr_python(database: str) -> None:
    """SQLite has a leg for every Python, Postgres for the oldest and the newest. The PR leg (`PR_PYTHON`) is gated on
    `postgres` (SQLite's not at all); the others on `full`."""
    jobs = _jobs()
    legs = {jobs[key]["env"]["PYTHON_VERSION"]: jobs[key] for key in EXPLICIT[database]}
    assert sorted(legs) == sorted(ci_plan.PYTHONS if database == "sqlite" else ci_plan.SERVER_PYTHONS)
    for version, job in legs.items():
        part = ", shard ${{ matrix.shard }}/3" if database == "sqlite" else ""
        assert job["name"] == f"test-{database} ({version}{part})"
        assert job["timeout-minutes"] == 30
        uv = [step for step in job["steps"] if str(step.get("uses", "")).startswith("astral-sh/setup-uv@")]
        assert len(uv) == 1 and uv[0]["with"]["python-version"] == "${{ env.PYTHON_VERSION }}"
        if version == ci_plan.PR_PYTHON[database]:
            assert job.get("if") == (None if database == "sqlite" else POSTGRES_IF), version
        else:
            assert job["if"] == FULL_IF, version


# The gates' shell, run for real. `parts` is the result GitHub gives a matrix job: `success` only when every part
# passed; a part that failed, was cancelled or ran out of time makes it `failure` or `cancelled`.


def _gate_env(gate: str, parts: str, plan: str, outputs: dict[str, str]) -> dict[str, str]:
    """The gate's `env`, with its `needs` expressions replaced by these results; any other expression fails."""

    def value(match: re.Match[str]) -> str:
        expression = match.group(1)
        if expression == f"needs.{GATES[gate]}.result":
            return parts
        if expression == "needs.plan.result":
            return plan
        assert expression.startswith("needs.plan.outputs."), expression
        return outputs[expression.removeprefix("needs.plan.outputs.")]

    return {key: re.sub(r"\$\{\{ (.+?) \}\}", value, text) for key, text in _jobs()[gate]["env"].items()}


def _gate_passes(gate: str, parts: str, plan: str, outputs: dict[str, str]) -> bool:
    (step,) = _jobs()[gate]["steps"]
    env = {"PATH": os.environ["PATH"], **_gate_env(gate, parts, plan, outputs)}
    done = subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", step["run"]], env=env, capture_output=True, text=True, check=False)
    assert done.returncode in (0, 1), done.stderr
    assert ("::error" in done.stdout) is (done.returncode == 1), "a failed gate says why"
    assert ("not run" in done.stdout) is (done.returncode == 0 and parts == "skipped"), "a green gate says when no test ran"
    return done.returncode == 0


needs_bash = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
WAITS_FOR_PLAN = [gate for gate, leg in GATES.items() if leg != f"test-sqlite-{ci_plan.PR_PYTHON['sqlite'].replace('.', '')}"]
NO_OUTPUTS = {key: "" for key in ci_plan.plan("push", None)}
LIGHT = ci_plan.plan("pull_request", ["docs/index.md"])
FULL = ci_plan.plan("push", None)


@pytest.mark.parametrize("gate", GATES)
def test_each_gate_answers_for_its_leg_under_the_required_name(gate: str) -> None:
    """`always()`: a gate skipped by its `if` (as `!cancelled()` does in a cancelled run) would count as passing."""
    jobs = _jobs()
    job, leg = jobs[gate], jobs[GATES[gate]]
    assert job["name"] == leg["name"].split(",")[0] + ")"
    assert job["if"] == ALWAYS_IF and "strategy" not in job
    assert job["needs"] == (["plan", GATES[gate]] if "needs" in leg else GATES[gate])
    assert job["runs-on"] == "ubuntu-latest" and job["timeout-minutes"] == 5
    (step,) = job["steps"]
    assert set(step) == {"name", "shell", "run"} and step["shell"] == "bash", "an `if` could skip the step, and the gate would pass"
    assert "${{" not in step["run"], "values reach the script through env, not expressions"
    if "needs" in leg:  # the output the leg's own `if` reads, so the two cannot disagree
        assert leg["if"] == FULL_IF and job["env"]["WANTED"] == "${{ needs.plan.outputs.full }}"


@needs_bash
@pytest.mark.parametrize("gate", GATES)
@pytest.mark.parametrize("plan", ["success", "failure"])
def test_a_gate_passes_when_every_part_passed(gate: str, plan: str) -> None:
    assert _gate_passes(gate, "success", plan, FULL if plan == "success" else NO_OUTPUTS)


@needs_bash
@pytest.mark.parametrize("gate", GATES)
@pytest.mark.parametrize("parts", ["failure", "cancelled", "timed_out", ""])
def test_a_gate_fails_when_a_part_failed_was_cancelled_or_timed_out(gate: str, parts: str) -> None:
    for outputs in (FULL, LIGHT, NO_OUTPUTS):
        assert not _gate_passes(gate, parts, "success", outputs)


@needs_bash
@pytest.mark.parametrize("gate", WAITS_FOR_PLAN)
def test_a_gate_passes_for_parts_the_plan_left_out(gate: str) -> None:
    assert _gate_passes(gate, "skipped", "success", LIGHT)


@needs_bash
@pytest.mark.parametrize("gate", WAITS_FOR_PLAN)
@pytest.mark.parametrize(("plan", "outputs"), [
    ("failure", NO_OUTPUTS),
    ("failure", LIGHT),  # it wrote its outputs, then failed
    ("cancelled", NO_OUTPUTS),
    ("skipped", NO_OUTPUTS),
    ("success", NO_OUTPUTS),
    ("success", FULL),  # a cancelled run skips parts the plan wanted
    ("success", dict.fromkeys(LIGHT, "False")),
])
def test_a_gate_fails_for_skipped_parts_the_plan_did_not_leave_out(gate: str, plan: str, outputs: dict[str, str]) -> None:
    assert not _gate_passes(gate, "skipped", plan, outputs)


@needs_bash
def test_the_sqlite_leg_of_a_pull_request_may_never_be_skipped() -> None:
    (gate,) = set(GATES) - set(WAITS_FOR_PLAN)
    for outputs in (LIGHT, FULL, NO_OUTPUTS):
        assert not _gate_passes(gate, "skipped", "success", outputs)


MEMORY_DISK = "--tmpfs /var/lib/mysql:size=4g"


@pytest.mark.parametrize("database", ["mysql", "mariadb"])
def test_the_data_is_on_a_memory_disk_and_a_full_one_fails_the_job(database: str) -> None:
    """MySQL does not fail on a full disk: its binary log waits for room, so a test would hang. Each test step has a
    limit inside the job's, and the last step, which always runs, fails when the disk is nearly full."""
    job = _jobs()[MATRIX_JOBS[database]]
    assert MEMORY_DISK in job["services"][database]["options"]
    tests = [step for step in job["steps"] if "pytest" in str(step.get("run", ""))]
    assert len(tests) == 2 and sum(step["timeout-minutes"] for step in tests) < job["timeout-minutes"]
    room = job["steps"][-1]
    assert room["if"] == "${{ always() }}" and room["env"] == {"SERVER": f"${{{{ job.services.{database}.id }}}}"}
    assert "${{" not in room["run"]


def _room_step(tmp_path: Path, docker: str) -> subprocess.CompletedProcess[str]:
    """The memory disk step's script, run as GitHub runs a step with no `shell`, with `docker` standing in for the real one."""
    fake = tmp_path / "docker"
    fake.write_text(f"#!/bin/sh\n{docker}\n")
    fake.chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}", "SERVER": "abc"}
    script = _jobs()["test-mysql"]["steps"][-1]["run"]
    assert script == _jobs()["test-mariadb"]["steps"][-1]["run"]
    return subprocess.run(["bash", "-e", "-c", script], env=env, capture_output=True, text=True, check=False)


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
@pytest.mark.parametrize(("docker", "passes"), [
    ("echo 'Use%'; echo ' 12%'", True),
    ("echo 'Use%'; echo ' 80%'", False),
    ("echo 'Use%'; echo '100%'", False),
    ("exit 1", False),  # the server is gone: MariaDB stops when its disk is full
    ("echo nothing", False),
])
def test_the_memory_disk_step_fails_on_a_full_disk_or_a_dead_server(tmp_path: Path, docker: str, passes: bool) -> None:
    result = _room_step(tmp_path, docker)
    assert (result.returncode == 0) is passes, result.stdout + result.stderr
    assert ("::error" in result.stdout) is not passes


MAY_FAIL = {
    ("checks", "Remind about feature pages a PR's code changes did not touch (warns, never fails)"),
    ("test-mssql", "Load the cached SQL Server image"),
    ("test-mssql", "Export the built SQL Server image for the cache"),
    ("test-mssql", "Save the SQL Server image to the cache"),
}


def test_only_the_reminder_and_the_image_cache_may_fail_quietly() -> None:
    """`continue-on-error` on a job, a test step or the memory disk step would turn a failure green."""
    jobs = _jobs()
    assert [key for key, job in jobs.items() if "continue-on-error" in job] == []
    quiet = {(key, step.get("name")) for key, job in jobs.items() for step in job["steps"] if "continue-on-error" in step}
    assert quiet == MAY_FAIL


@pytest.mark.parametrize("database", sorted(MATRIX_JOBS))
def test_the_matrix_fallbacks_are_the_oldest_and_the_newest_python(database: str) -> None:
    job = _jobs()[MATRIX_JOBS[database]]
    match = MATRIX_RE.fullmatch(job["strategy"]["matrix"]["python-version"])
    assert match and match.group(1) == database
    assert json.loads(match.group(2)) == list(ci_plan.SERVER_PYTHONS)
    assert job["if"] == SUITES_IF


@pytest.mark.parametrize("key", FOLDED)
def test_each_folded_step_runs_after_an_earlier_failure(key: str) -> None:
    """Folding small jobs must not hide a signal: every step after the first that runs a command still runs."""
    commands = [step for step in _jobs()[key]["steps"] if "run" in step]
    assert len(commands) > 1
    for step in commands[1:]:
        assert "!cancelled()" in str(step.get("if", "")), step


def test_checks_keeps_every_signal() -> None:
    job = _jobs()["checks"]
    assert "needs" not in job and job["timeout-minutes"] == 20
    assert job["steps"][0]["with"] == {"fetch-depth": 0, "persist-credentials": False}
    runs = [" ".join(str(step.get("run", "")).split()) for step in job["steps"]]
    for expected in ("uv lock --check", "uv sync --locked --extra dev", "uv run pytest tests/architecture", "uv run zensical build --strict", "scripts/check_upgrade_copy.py", "uv run pytest docs", "pip-audit --strict --require-hashes", "scripts/docs_reminder.py"):
        assert sum(expected in run for run in runs) == 1, expected
    (reminder,) = [step for step in job["steps"] if "docs_reminder.py" in str(step.get("run", ""))]
    assert reminder["if"] == "${{ !cancelled() && github.event_name == 'pull_request' }}"


def test_integration_runs_each_section_on_its_python() -> None:
    job = _jobs()["integration"]
    assert job["timeout-minutes"] == 30 and "redis" in job["services"]
    runs = " ".join(str(step.get("run", "")) for step in job["steps"])
    assert re.findall(r"uv sync --locked --extra dev --python (\S+)", runs) == ["3.12", "3.13", "3.12.3"]
    assert "uv run pytest -v -m s3 --junitxml=s3.xml" in runs
    assert "uv run pytest -m docker -v -rs" in runs
    assert "uv run pytest -v tests/test_address.py tests/mail tests/auth tests/jobs/test_mail_send.py" in runs


CACHE_SHA = "55cc8345863c7cc4c66a329aec7e433d2d1c52a9"  # actions/cache v6.1.0
MSSQL_KEY = "mssql-fts-v1-${{ runner.os }}-${{ hashFiles('scripts/docker/mssql-fts/**') }}"
MSSQL_TAR = "${{ runner.temp }}/mssql-fts.tar"


def _mssql_steps() -> list[dict[str, Any]]:
    return cast("list[dict[str, Any]]", _jobs()["test-mssql"]["steps"])


def _uses(prefix: str) -> list[dict[str, Any]]:
    return [step for step in _mssql_steps() if str(step.get("uses", "")).startswith(prefix)]


def _one_run(needle: str) -> dict[str, Any]:
    """The one test-mssql step whose `run` contains `needle`."""
    (step,) = [step for step in _mssql_steps() if needle in str(step.get("run", ""))]
    return step


def test_the_mssql_image_cache_uses_the_pinned_actions() -> None:
    (restore,) = _uses("actions/cache/restore@")
    (save,) = _uses("actions/cache/save@")
    assert not _uses("actions/cache@"), "restore and save are separate, so a pull request never writes"
    assert restore["uses"] == f"actions/cache/restore@{CACHE_SHA}"
    assert save["uses"] == f"actions/cache/save@{CACHE_SHA}"


def test_the_mssql_image_cache_key_hashes_the_dockerfile_dir() -> None:
    (restore,) = _uses("actions/cache/restore@")
    (save,) = _uses("actions/cache/save@")
    assert restore["with"] == {"key": MSSQL_KEY, "path": MSSQL_TAR}
    assert save["with"] == {"key": MSSQL_KEY, "path": MSSQL_TAR}
    assert "id" in restore


def test_the_mssql_image_loads_on_a_hit_and_builds_on_a_miss_or_a_failed_load() -> None:
    steps = _mssql_steps()
    (restore,) = _uses("actions/cache/restore@")
    load = _one_run('docker load -i "$IMAGE_TAR"')
    build = _one_run("docker build -t bast-mssql-fts scripts/docker/mssql-fts")
    hit = f"steps.{restore['id']}.outputs.cache-hit"
    assert load["if"] == f"${{{{ {hit} == 'true' }}}}"
    assert load["continue-on-error"] is True and "id" in load
    assert load["env"] == {"IMAGE_TAR": MSSQL_TAR} and "${{" not in load["run"]
    assert build["if"] == f"${{{{ {hit} != 'true' || steps.{load['id']}.outcome == 'failure' }}}}"
    assert build["timeout-minutes"] == 25 and "timeout 720 docker build" in build["run"]
    start = _one_run("docker run -d --name mssql")
    assert steps.index(restore) < steps.index(load) < steps.index(build) < steps.index(start)


def test_the_mssql_image_is_saved_by_one_main_leg_after_a_build() -> None:
    """One writer per run, and only main: shard 1 on 3.12, never a pull request, only after its own build."""
    steps = _mssql_steps()
    build = _one_run("docker build -t bast-mssql-fts scripts/docker/mssql-fts")
    assert "id" in build
    built = f"steps.{build['id']}.outcome == 'success'"
    gate = (
        "${{ github.ref == 'refs/heads/main' && github.event_name != 'pull_request' && matrix.shard == 1"
        f" && matrix.python-version == '3.12' && {built} }}}}"
    )
    export = _one_run('docker save bast-mssql-fts -o "$IMAGE_TAR"')
    (save,) = _uses("actions/cache/save@")
    assert export["if"] == gate and save["if"] == gate
    assert export["env"] == {"IMAGE_TAR": MSSQL_TAR} and "${{" not in export["run"]
    assert export["continue-on-error"] is True, "a failed export must not fail the tests"
    assert save["continue-on-error"] is True, "a failed save must not fail the tests"
    assert "3.12" in ci_plan.PYTHONS and 1 in _jobs()["test-mssql"]["strategy"]["matrix"]["shard"]
    assert steps.index(build) < steps.index(export) < steps.index(save)


def test_typecheck_has_a_timeout() -> None:
    assert _jobs()["typecheck"]["timeout-minutes"] == 10


def test_integration_clears_the_s3_settings_after_the_s3_section() -> None:
    steps = cast("list[dict[str, Any]]", _jobs()["integration"]["steps"])
    (logs,) = [i for i, step in enumerate(steps) if step.get("name") == "S3: SeaweedFS logs"]
    docker = min(i for i, step in enumerate(steps) if str(step.get("name", "")).startswith("Docker:"))
    (clear,) = [i for i, step in enumerate(steps) if "TEST_S3_URL=" in str(step.get("run", ""))]
    assert logs < clear < docker
    step = steps[clear]
    assert step["if"] == "${{ !cancelled() }}"
    assert "scripts/test-s3 stop" in step["run"]
    assert 'echo "TEST_S3_URL=" >> "$GITHUB_ENV"' in step["run"]


# The plan step's shell, run for real: the YAML checks above cannot see a wrong git flag, a quoting slip or
# the base copy of the script being skipped. Each case builds a base commit on `main`, a pull request commit on
# `pr` and a `--no-ff` merge of the two, checks out the merge (as actions/checkout does for a pull request) and
# runs the step's `run:` script under bash the way GitHub does (`bash -eo pipefail`).

# A plan script that says "skip everything" whatever changed: when it is the one that runs, suites=false shows it.
FORCED_SKIP = 'print("full=false\\nsuites=false\\npostgres=false\\nmysql=[]\\nmariadb=[]\\nmssql=[]")\n'
needs_shell = pytest.mark.skipif(shutil.which("git") is None or shutil.which("bash") is None, reason="needs git and bash")


def _plan_script() -> str:
    (step,) = [step for step in _jobs()["plan"]["steps"] if "ci_plan.py" in str(step.get("run", ""))]
    return str(step["run"])


def _git_env(home: Path) -> dict[str, str]:
    """A git with no user or system config (no signing hooks, no aliases), and the test's Python first on PATH."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "GITHUB_", "CI_PLAN_"))}
    env.update(HOME=str(home), GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, PATH=f"{Path(sys.executable).parent}{os.pathsep}{env.get('PATH', '')}")
    return env


def _git(repo: Path, env: dict[str, str], *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, env=env, check=True, capture_output=True)


def _write(repo: Path, files: dict[str, str | None]) -> None:
    for name, text in files.items():
        path = repo / name
        if text is None:
            path.unlink()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")


def _merge_repo(tmp_path: Path, pr: dict[str, str | None], *, base_has_script: bool = True, renames: tuple[tuple[str, str], ...] = ()) -> tuple[Path, dict[str, str]]:
    """A repo checked out at the merge of a `pr` branch (these file changes, then these `git mv`s) into `main`."""
    repo, home = tmp_path / "repo", tmp_path / "home"
    repo.mkdir()
    home.mkdir()
    env = _git_env(home)
    _git(repo, env, "init", "-q", "-b", "main")
    _git(repo, env, "config", "user.name", "CI plan test")
    _git(repo, env, "config", "user.email", "ci-plan@example.invalid")
    base: dict[str, str | None] = {"src/bast/a.py": "A = 1\n", "docs/index.md": "# Docs\n", "README.md": "# Bast\n"}
    if base_has_script:
        base["scripts/ci_plan.py"] = SCRIPT.read_text(encoding="utf-8")
    _write(repo, base)
    _git(repo, env, "add", "-A")
    _git(repo, env, "commit", "-q", "-m", "base")
    _git(repo, env, "checkout", "-q", "-b", "pr")
    _write(repo, pr)
    for old, new in renames:
        (repo / new).parent.mkdir(parents=True, exist_ok=True)
        _git(repo, env, "mv", old, new)
    _git(repo, env, "add", "-A")
    _git(repo, env, "commit", "-q", "-m", "pull request")
    _git(repo, env, "checkout", "-q", "main")
    # An unrelated commit on main, so the merge is a real two-parent commit whose first parent is main's tip.
    _write(repo, {"docs/other.md": "# Other\n"})
    _git(repo, env, "add", "-A")
    _git(repo, env, "commit", "-q", "-m", "main moves on")
    _git(repo, env, "merge", "-q", "--no-ff", "-m", "merge", "pr")
    _git(repo, env, "checkout", "-q", "--detach", "HEAD")
    return repo, env


def _run_plan_step(repo: Path, env: dict[str, str], event: str = "pull_request") -> dict[str, str]:
    return _run_plan_step_logged(repo, env, event)[0]


def _run_plan_step_logged(repo: Path, env: dict[str, str], event: str = "pull_request") -> tuple[dict[str, str], str]:
    """The step's outputs, and what it printed to the job log."""
    runner_temp = repo.parent / "runner-temp"
    runner_temp.mkdir(exist_ok=True)
    output = repo.parent / "github-output"
    output.write_text("", encoding="utf-8")
    env = {**env, "GITHUB_OUTPUT": str(output), "RUNNER_TEMP": str(runner_temp), "GITHUB_EVENT_NAME": event}
    done = subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", _plan_script()], cwd=repo, env=env, check=True, capture_output=True, text=True)
    return dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines() if line), done.stdout


@needs_shell
def test_the_plan_step_skips_the_suites_for_a_docs_only_pull_request(tmp_path: Path) -> None:
    repo, env = _merge_repo(tmp_path, {"docs/index.md": "# Docs, edited\n", "README.md": "# Bast, edited\n"})
    out = _run_plan_step(repo, env)
    assert (out["full"], out["suites"], out["postgres"]) == ("false", "false", "false")


@needs_shell
def test_the_plan_step_reads_a_unicode_path_as_light(tmp_path: Path) -> None:
    """Without core.quotePath=false git prints `"docs/caf\\303\\251 notes.md"`, quoted, which is not under docs/."""
    repo, env = _merge_repo(tmp_path, {"docs/café notes.md": "# Notes\n"})
    out = _run_plan_step(repo, env)
    assert (out["full"], out["suites"]) == ("false", "false")


@needs_shell
def test_the_plan_step_logs_file_names_inert(tmp_path: Path) -> None:
    """GitHub reads a log line starting `::` as a workflow command, so a file named `::warning::x` is printed indented."""
    repo, env = _merge_repo(tmp_path, {"::warning::x": "x\n"})
    out, log = _run_plan_step_logged(repo, env)
    assert out["suites"] == "true"
    lines = log.splitlines()
    assert "  ::warning::x" in lines
    assert not [line for line in lines if line.startswith("::")], log


@needs_shell
def test_the_plan_step_runs_the_suites_for_a_code_change(tmp_path: Path) -> None:
    repo, env = _merge_repo(tmp_path, {"src/bast/a.py": "A = 2\n"})
    out = _run_plan_step(repo, env)
    assert (out["full"], out["suites"]) == ("false", "true")


@needs_shell
def test_the_plan_step_runs_postgres_for_a_bench_change(tmp_path: Path) -> None:
    repo, env = _merge_repo(tmp_path, {"bench/ladder/models.py": "X = 1\n"})
    out = _run_plan_step(repo, env)
    assert (out["suites"], out["postgres"]) == ("false", "true")


@needs_shell
def test_the_plan_step_sees_a_rename_out_of_src(tmp_path: Path) -> None:
    """`--no-renames` lists both sides of a move, so moving code into docs/ still counts the src/ side."""
    repo, env = _merge_repo(tmp_path, {}, renames=(("src/bast/a.py", "docs/a.py"),))
    assert _run_plan_step(repo, env)["suites"] == "true"


@needs_shell
def test_the_plan_step_sees_a_deleted_src_file(tmp_path: Path) -> None:
    repo, env = _merge_repo(tmp_path, {"src/bast/a.py": None})
    assert _run_plan_step(repo, env)["suites"] == "true"


@needs_shell
def test_the_plan_step_fails_open_without_the_base_commit(tmp_path: Path) -> None:
    """A clone too shallow to hold HEAD^1 cannot diff: CI_PLAN_DIFF_FAILED makes the plan run everything."""
    repo, env = _merge_repo(tmp_path, {"docs/index.md": "# Docs, edited\n"})
    shallow = tmp_path / "shallow"
    _git(tmp_path, env, "clone", "-q", "--depth", "1", "--branch", "main", repo.resolve().as_uri(), str(shallow))
    out = _run_plan_step(shallow, env)
    assert (out["full"], out["suites"], out["postgres"]) == ("true", "true", "true")


@needs_shell
def test_the_plan_step_runs_the_base_branchs_script(tmp_path: Path) -> None:
    """A pull request that rewrites ci_plan.py to skip its suites is still planned by main's copy."""
    repo, env = _merge_repo(tmp_path, {"scripts/ci_plan.py": FORCED_SKIP, "src/bast/a.py": "A = 2\n"})
    out = _run_plan_step(repo, env)
    assert (out["full"], out["suites"]) == ("false", "true")


@needs_shell
def test_the_plan_step_runs_the_pull_requests_script_when_the_base_has_none(tmp_path: Path) -> None:
    """Before ci_plan.py is on main (the pull request that adds it), the checkout's copy is the only one."""
    repo, env = _merge_repo(tmp_path, {"scripts/ci_plan.py": FORCED_SKIP, "src/bast/a.py": "A = 2\n"}, base_has_script=False)
    assert _run_plan_step(repo, env)["suites"] == "false"


@needs_shell
def test_the_plan_step_runs_everything_on_a_push(tmp_path: Path) -> None:
    repo, env = _merge_repo(tmp_path, {"docs/index.md": "# Docs, edited\n"})
    out = _run_plan_step(repo, env, event="push")
    assert (out["full"], out["suites"], out["postgres"]) == ("true", "true", "true")
