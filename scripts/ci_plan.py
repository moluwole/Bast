"""Decide which database suites a pull request runs, from the files it changes.

The ``plan`` job in .github/workflows/ci.yml runs::

    python3 "$script" < changed.txt >> "$GITHUB_OUTPUT"

after writing the pull request's changed files (``git -c core.quotePath=false diff --name-only --no-renames
HEAD^1 HEAD``) to changed.txt; for other events changed.txt is empty. On a pull request ``$script`` is the base
branch's copy of this file when it has one, so an edit to this file alone cannot relax its own pull request's
plan; a change to ci.yml itself can, so workflow changes need a reviewer's eye (CODEOWNERS covers .github/). A
change here takes effect for pull requests once it is merged, and tests/test_ci_plan.py proves it before then. The
other jobs read its outputs, so a pull request that only touches docs or benchmarks does not start the database
suites. It uses the standard library alone, because it runs on the runner's bare ``python3`` before any
dependency is installed.

Outputs, one ``key=value`` line each:

- ``full``: ``true`` for every event but ``pull_request``, or when the diff is unknown. Then SQLite runs on every
  Python and the other databases on the oldest and the newest.
- ``suites``: ``true`` when the database suites run. On a pull request that is any non-light path, or an
  empty diff.
- ``postgres``: ``true`` when the pull request's Postgres leg runs: whenever ``suites`` is, and also when a
  benchmark file other than Markdown changes, because the ladder's parity tests (tests/bench) run on Postgres
  and SQLite and bench/ladder/models.py has Postgres-only columns.
- ``mysql``, ``mariadb``, ``mssql``: compact JSON lists of Python versions for those matrices. The oldest and
  the newest when ``full``, else only the one that pull requests run (``PR_PYTHON``).

The rule is to fail open. An unknown diff (``CI_PLAN_DIFF_FAILED=1``) or an event other than a pull request
runs everything. An empty diff runs the database suites, on the pull request's Pythons.
"""

from __future__ import annotations

import json
import os
import sys

PYTHONS = ("3.12", "3.13", "3.14")
"""Every supported Python: SQLite runs on all of them."""

SERVER_PYTHONS = (PYTHONS[0], PYTHONS[-1])
"""The oldest and the newest: what every other database runs on, because a third leg of each would cost far more time."""

# The one Python each database runs on in a pull request, spread so that the oldest and the newest get coverage.
PR_PYTHON = {"sqlite": "3.14", "postgres": "3.12", "mysql": "3.12", "mariadb": "3.14", "mssql": "3.12"}

# Paths that cannot change what a database suite tests: docs, benchmarks, the docs site config, and Markdown
# anywhere but src/ and tests/, where a .md file can be package data or a fixture a test reads, so it is code.
LIGHT_PREFIXES = ("docs/", "bench/", "overrides/")
LIGHT_FILES = ("mkdocs.yml",)
CODE_PREFIXES = ("src/", "tests/")


def is_light(path: str) -> bool:
    """True when a change to ``path`` cannot affect the database suites."""
    if path.startswith(LIGHT_PREFIXES) or path in LIGHT_FILES:
        return True
    return path.endswith(".md") and not path.startswith(CODE_PREFIXES)


def is_bench_code(path: str) -> bool:
    """True for a benchmark file that the ladder's parity tests can see: anything under bench/ but Markdown."""
    return path.startswith("bench/") and not path.endswith(".md")


def _versions(full: bool, database: str) -> str:
    return json.dumps(list(SERVER_PYTHONS) if full else [PR_PYTHON[database]], separators=(",", ":"))


def plan(event: str, paths: list[str] | None) -> dict[str, str]:
    """The workflow outputs for ``event`` and the changed ``paths`` (None when the diff is unknown)."""
    full = event != "pull_request" or paths is None
    suites = full or not paths or any(not is_light(path) for path in paths)
    postgres = suites or any(is_bench_code(path) for path in paths or ())
    return {
        "full": str(full).lower(),
        "suites": str(suites).lower(),
        "postgres": str(postgres).lower(),
        "mysql": _versions(full, "mysql"),
        "mariadb": _versions(full, "mariadb"),
        "mssql": _versions(full, "mssql"),
    }


def main() -> None:
    event = os.environ.get("GITHUB_EVENT_NAME", "")
    paths = None if os.environ.get("CI_PLAN_DIFF_FAILED") == "1" else [line.strip() for line in sys.stdin if line.strip()]
    for key, value in plan(event, paths).items():
        print(f"{key}={value}")


if __name__ == "__main__":
    main()
