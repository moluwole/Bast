"""Tests for scripts/ci_plan.py, which decides which suites a pull request runs.

The script is loaded by path (``scripts`` is not a package) and also driven as a subprocess, the way the
``plan`` job in CI runs it.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "ci_plan.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("ci_plan", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ci_plan = _load()
OLDEST_AND_NEWEST = '["3.12","3.14"]'


@pytest.mark.parametrize(
    "path",
    ["docs/index.md", "docs/a/b/c.png", "docs/café notes.md", "bench/ladder/x.py", "bench/RESULTS.md", "README.md", "a/b/NOTE.md", "mkdocs.yml", "overrides/main.html"],
)
def test_light_paths(path: str) -> None:
    assert ci_plan.is_light(path) is True


@pytest.mark.parametrize(
    "path",
    ["src/bast/app.py", "tests/test_x.py", "examples/a.py", ".github/workflows/ci.yml", "pyproject.toml", "LICENSE", "scripts/ci_plan.py", "docsx/a.py", "mkdocs.yml.bak", "x/mkdocs.yml"],
)
def test_heavy_paths(path: str) -> None:
    assert ci_plan.is_light(path) is False


@pytest.mark.parametrize("path", ["src/bast/templates/email.md", "src/README.md", "tests/fixtures/page.md", "tests/NOTES.md"])
def test_markdown_under_src_or_tests_is_code(path: str) -> None:
    """A Markdown file shipped as package data, or read by a test, can change what the suites test."""
    assert ci_plan.is_light(path) is False
    assert ci_plan.plan("pull_request", [path])["suites"] == "true"


def test_a_unicode_docs_path_alone_is_light() -> None:
    result = ci_plan.plan("pull_request", ["docs/café notes.md"])
    assert result["suites"] == "false"
    assert result["postgres"] == "false"


def test_light_only_pr_skips_suites() -> None:
    result = ci_plan.plan("pull_request", ["docs/a.md", "bench/b.py", "README.md", "mkdocs.yml", "overrides/x.html"])
    assert result["full"] == "false"
    assert result["suites"] == "false"


@pytest.mark.parametrize("path", ["src/a.py", "tests/a.py", "examples/a.py", ".github/a.yml", "pyproject.toml", "LICENSE", "scripts/a.py"])
def test_heavy_pr_runs_suites(path: str) -> None:
    result = ci_plan.plan("pull_request", [path])
    assert result["full"] == "false"
    assert result["suites"] == "true"


# The benchmark ladder's parity tests (tests/bench) run on Postgres and SQLite, and bench/ladder/models.py has
# Postgres-only columns: a change to the benchmark's code runs the Postgres PR leg, though not the other databases.
def test_a_bench_code_pr_runs_postgres_alone() -> None:
    result = ci_plan.plan("pull_request", ["bench/ladder/models.py"])
    assert result["full"] == "false"
    assert result["suites"] == "false"
    assert result["postgres"] == "true"


def test_bench_markdown_does_not_run_postgres() -> None:
    result = ci_plan.plan("pull_request", ["bench/RESULTS.md"])
    assert result["suites"] == "false"
    assert result["postgres"] == "false"


def test_docs_and_bench_code_run_postgres() -> None:
    result = ci_plan.plan("pull_request", ["docs/a.md", "README.md", "bench/ladder/models.py"])
    assert result["suites"] == "false"
    assert result["postgres"] == "true"


def test_docs_only_pr_skips_postgres() -> None:
    assert ci_plan.plan("pull_request", ["docs/a.md", "README.md"])["postgres"] == "false"


@pytest.mark.parametrize("paths", [["src/a.py"], [], None])
def test_postgres_runs_whenever_the_suites_do(paths: list[str] | None) -> None:
    result = ci_plan.plan("pull_request", paths)
    assert result["suites"] == "true"
    assert result["postgres"] == "true"


def test_mixed_pr_runs_suites() -> None:
    assert ci_plan.plan("pull_request", ["docs/a.md", "src/a.py"])["suites"] == "true"


def test_empty_pr_runs_suites() -> None:
    assert ci_plan.plan("pull_request", [])["suites"] == "true"


def test_unknown_diff_is_full() -> None:
    result = ci_plan.plan("pull_request", None)
    assert result["full"] == "true"
    assert result["suites"] == "true"
    assert result["mysql"] == OLDEST_AND_NEWEST


@pytest.mark.parametrize("event", ["push", "schedule", "workflow_dispatch"])
def test_other_events_are_full(event: str) -> None:
    result = ci_plan.plan(event, ["docs/a.md"])
    assert result["full"] == "true"
    assert result["suites"] == "true"
    assert result["postgres"] == "true"
    for key in ("mysql", "mariadb", "mssql"):
        assert result[key] == OLDEST_AND_NEWEST


def test_pr_lists_are_single_pr_python() -> None:
    result = ci_plan.plan("pull_request", ["src/a.py"])
    for key in ("mysql", "mariadb", "mssql"):
        assert result[key] == json.dumps([ci_plan.PR_PYTHON[key]], separators=(",", ":"))
    assert result["mysql"] == '["3.12"]'
    assert result["mariadb"] == '["3.14"]'


def test_pr_python_covers_the_oldest_and_the_newest() -> None:
    assert set(ci_plan.PR_PYTHON.values()) == set(ci_plan.SERVER_PYTHONS) == {"3.12", "3.14"}
    assert ci_plan.PYTHONS == ("3.12", "3.13", "3.14")


def _run(event: str, stdin: str, *, diff_failed: bool = False) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in ("GITHUB_EVENT_NAME", "CI_PLAN_DIFF_FAILED")}
    env["GITHUB_EVENT_NAME"] = event
    if diff_failed:
        env["CI_PLAN_DIFF_FAILED"] = "1"
    done = subprocess.run([sys.executable, "scripts/ci_plan.py"], input=stdin, capture_output=True, text=True, cwd=ROOT, env=env, check=True)
    lines = done.stdout.splitlines()
    assert [line.split("=", 1)[0] for line in lines] == ["full", "suites", "postgres", "mysql", "mariadb", "mssql"]
    return dict(line.split("=", 1) for line in lines)


def test_cli_docs_only_pr() -> None:
    out = _run("pull_request", "docs/a.md\n\n  README.md  \n")
    assert out == {"full": "false", "suites": "false", "postgres": "false", "mysql": '["3.12"]', "mariadb": '["3.14"]', "mssql": '["3.12"]'}


def test_cli_bench_only_pr() -> None:
    out = _run("pull_request", "bench/ladder/models.py\nbench/RESULTS.md\n")
    assert (out["suites"], out["postgres"]) == ("false", "true")


def test_cli_code_pr() -> None:
    assert _run("pull_request", "docs/a.md\nsrc/a.py\n")["suites"] == "true"


def test_cli_empty_stdin_runs_suites() -> None:
    out = _run("pull_request", "\n")
    assert out["suites"] == "true"
    assert out["full"] == "false"


def test_cli_diff_failed_is_full() -> None:
    out = _run("pull_request", "docs/a.md\n", diff_failed=True)
    assert out["full"] == "true"
    assert out["mysql"] == OLDEST_AND_NEWEST


def test_cli_push_is_full() -> None:
    out = _run("push", "docs/a.md\n")
    assert out["full"] == "true"
    assert out["mssql"] == OLDEST_AND_NEWEST


def test_cli_missing_event_is_full() -> None:
    env = {k: v for k, v in os.environ.items() if k not in ("GITHUB_EVENT_NAME", "CI_PLAN_DIFF_FAILED")}
    done = subprocess.run([sys.executable, "scripts/ci_plan.py"], input="docs/a.md\n", capture_output=True, text=True, cwd=ROOT, env=env, check=True)
    assert "full=true" in done.stdout.splitlines()
