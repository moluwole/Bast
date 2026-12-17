"""The shape of .github/workflows/ci.yml: which jobs a pull request runs, and that required checks always report.

The repository is public on the free plan, so at most 20 jobs run at once. A ``plan`` job classifies the pull
request's changed files (scripts/ci_plan.py) and the other jobs read its outputs:

- A pull request runs each database on one Python (``PR_PYTHON``); push to main, the weekly schedule and a manual
  run take the whole ``PYTHONS`` matrix. A pull request that only touches docs or benchmarks runs typecheck,
  ``checks`` and the SQLite leg alone.
- Branch protection requires five checks by name. The SQLite and Postgres legs are explicit jobs, not a matrix,
  because GitHub reports a job skipped by a job-level ``if`` as passing under its ``name:``, while a skipped
  matrix leg loses its expanded name. Workflow-level ``paths`` would leave required checks "Expected" forever.
- It fails open: each gated job runs on ``!cancelled()`` and compares the plan's outputs with ``!= 'false'``, so
  if ``plan`` fails (empty outputs) everything runs.

The ``if`` strings are evaluated by a small, strict evaluator here: an ``if`` it does not know fails the tests, so a
new condition has to be added to it, and to the proofs below, on purpose.
"""

from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path
from types import ModuleType
from typing import Any, cast

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
CI = ROOT / ".github" / "workflows" / "ci.yml"
SCRIPT = ROOT / "scripts" / "ci_plan.py"

REQUIRED = ("test-sqlite (3.12)", "test-sqlite (3.13)", "test-postgres (3.12)", "test-postgres (3.13)", "typecheck")
EXPLICIT = {"sqlite": ("test-sqlite-312", "test-sqlite-313"), "postgres": ("test-postgres-312", "test-postgres-313")}
MATRIX_JOBS = {"mysql": "test-mysql", "mariadb": "test-mariadb", "mssql": "test-mssql"}
FOLDED = ("checks", "integration")
GONE = ("lockfile", "audit", "architecture", "docs", "test-s3", "docker", "test-mail-py3123", "test-sqlite", "test-postgres")

SUITES_IF = "${{ !cancelled() && needs.plan.outputs.suites != 'false' }}"
FULL_IF = "${{ !cancelled() && needs.plan.outputs.full != 'false' }}"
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
    if job_if is None:
        return True
    if job_if == SUITES_IF:
        return outputs.get("suites", "") != "false"
    if job_if == FULL_IF:
        return outputs.get("full", "") != "false"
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
    for key in ("typecheck", f"test-sqlite-{ci_plan.PR_PYTHON['sqlite'].replace('.', '')}"):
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
    assert "git diff --name-only --no-renames HEAD^1 HEAD" in script
    assert "CI_PLAN_DIFF_FAILED=1" in script
    assert re.search(r'python3 scripts/ci_plan\.py.*>> "\$GITHUB_OUTPUT"', script)
    keys = list(ci_plan.plan("push", None))
    assert job["outputs"] == {key: f"${{{{ steps.{step['id']}.outputs.{key} }}}}" for key in keys}


def test_every_job_that_reads_the_plan_fails_open() -> None:
    """`needs: plan` alone would skip the job when plan fails; `!cancelled()` and `!= 'false'` run it instead."""
    for key, job in _jobs().items():
        if key == "plan":
            continue
        if "needs" in job:
            assert job["needs"] == "plan", key
            assert job["if"] in (SUITES_IF, FULL_IF), key
        else:
            assert "if" not in job, key


def test_a_failed_plan_runs_everything() -> None:
    outputs = {key: "" for key in ci_plan.plan("push", None)}
    assert _running(outputs) == set(_jobs())
    for key in MATRIX_JOBS.values():
        assert _pythons(_jobs()[key], outputs) == list(ci_plan.PYTHONS), key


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
        assert job.get("if") is None or not _runs(job["if"], outputs), f"{required} is neither unconditional nor skipped by its `if`"
    assert running == {"plan", "checks", "typecheck", f"test-sqlite-{ci_plan.PR_PYTHON['sqlite'].replace('.', '')}"}


def test_a_code_pull_request_runs_one_python_per_database() -> None:
    outputs = ci_plan.plan("pull_request", ["src/bast/app.py"])
    jobs = _jobs()
    running = _running(outputs)
    for database, keys in EXPLICIT.items():
        ran = [key for key in keys if key in running]
        assert [jobs[key]["env"]["PYTHON_VERSION"] for key in ran] == [ci_plan.PR_PYTHON[database]], database
    for database, key in MATRIX_JOBS.items():
        assert key in running
        assert _pythons(jobs[key], outputs) == [ci_plan.PR_PYTHON[database]], database
    assert {"plan", "checks", "typecheck", "integration"} <= running


@pytest.mark.parametrize("event", ["push", "schedule", "workflow_dispatch"])
def test_other_events_run_the_whole_matrix(event: str) -> None:
    outputs = ci_plan.plan(event, [])
    assert _running(outputs) == set(_jobs())
    for key in MATRIX_JOBS.values():
        assert _pythons(_jobs()[key], outputs) == list(ci_plan.PYTHONS), key


@pytest.mark.parametrize("database", sorted(EXPLICIT))
def test_the_explicit_legs_match_pr_python(database: str) -> None:
    """One leg per Python. The PR leg (`PR_PYTHON`) is gated on `suites` (SQLite's not at all); the other on `full`."""
    jobs = _jobs()
    legs = {jobs[key]["env"]["PYTHON_VERSION"]: jobs[key] for key in EXPLICIT[database]}
    assert sorted(legs) == sorted(ci_plan.PYTHONS)
    for version, job in legs.items():
        assert job["name"] == f"test-{database} ({version})"
        uv = [step for step in job["steps"] if str(step.get("uses", "")).startswith("astral-sh/setup-uv@")]
        assert len(uv) == 1 and uv[0]["with"]["python-version"] == "${{ env.PYTHON_VERSION }}"
        if version == ci_plan.PR_PYTHON[database]:
            assert job.get("if") == (None if database == "sqlite" else SUITES_IF), version
        else:
            assert job["if"] == FULL_IF, version


@pytest.mark.parametrize("database", sorted(MATRIX_JOBS))
def test_the_matrix_fallbacks_are_every_python(database: str) -> None:
    job = _jobs()[MATRIX_JOBS[database]]
    match = MATRIX_RE.fullmatch(job["strategy"]["matrix"]["python-version"])
    assert match and match.group(1) == database
    assert json.loads(match.group(2)) == list(ci_plan.PYTHONS)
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
MSSQL_KEY = "mssql-fts-${{ runner.os }}-${{ hashFiles('scripts/docker/mssql-fts/**') }}"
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


def test_the_mssql_image_is_saved_only_off_pull_requests_after_a_build() -> None:
    steps = _mssql_steps()
    build = _one_run("docker build -t bast-mssql-fts scripts/docker/mssql-fts")
    assert "id" in build
    built = f"steps.{build['id']}.outcome == 'success'"
    gate = f"${{{{ github.event_name != 'pull_request' && {built} }}}}"
    export = _one_run('docker save bast-mssql-fts -o "$IMAGE_TAR"')
    (save,) = _uses("actions/cache/save@")
    assert export["if"] == gate and save["if"] == gate
    assert export["env"] == {"IMAGE_TAR": MSSQL_TAR} and "${{" not in export["run"]
    assert save["continue-on-error"] is True, "shards racing to save the same key must not fail the job"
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
