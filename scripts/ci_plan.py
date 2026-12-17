"""Decide which database suites a pull request runs, from the files it changes.

The ``plan`` job in .github/workflows/ci.yml runs::

    python3 scripts/ci_plan.py < changed.txt >> "$GITHUB_OUTPUT"

after writing the pull request's changed files (``git diff --name-only --no-renames HEAD^1 HEAD``) to
changed.txt; for other events changed.txt is empty. The other jobs read its outputs, so a pull request
that only touches docs or benchmarks does not start the database suites. It uses the standard library alone, because it runs on the runner's bare
``python3`` before any dependency is installed.

Outputs, one ``key=value`` line each:

- ``full``: ``true`` for every event but ``pull_request``, or when the diff is unknown. Then every Python
  version runs.
- ``suites``: ``true`` when the database suites run. On a pull request that is any non-light path, or an
  empty diff.
- ``mysql``, ``mariadb``, ``mssql``: compact JSON lists of Python versions for those matrices. Both
  versions when ``full``, else only the one that pull requests run (``PR_PYTHON``).

The rule is to fail open: whenever the diff is unknown (``CI_PLAN_DIFF_FAILED=1``), empty, or the event is
not a pull request, run everything.
"""

from __future__ import annotations

import json
import os
import sys

PYTHONS = ("3.12", "3.13")

# The one Python each database runs on in a pull request, spread so that both versions get coverage.
PR_PYTHON = {"sqlite": "3.13", "postgres": "3.12", "mysql": "3.12", "mariadb": "3.13", "mssql": "3.12"}

# Paths that cannot change what a database suite tests: docs, benchmarks, Markdown anywhere, the docs site config.
LIGHT_PREFIXES = ("docs/", "bench/", "overrides/")
LIGHT_FILES = ("mkdocs.yml",)


def is_light(path: str) -> bool:
    """True when a change to ``path`` cannot affect the database suites."""
    return path.startswith(LIGHT_PREFIXES) or path in LIGHT_FILES or path.endswith(".md")


def _versions(full: bool, database: str) -> str:
    return json.dumps(list(PYTHONS) if full else [PR_PYTHON[database]], separators=(",", ":"))


def plan(event: str, paths: list[str] | None) -> dict[str, str]:
    """The workflow outputs for ``event`` and the changed ``paths`` (None when the diff is unknown)."""
    full = event != "pull_request" or paths is None
    suites = full or not paths or any(not is_light(path) for path in paths)
    return {
        "full": str(full).lower(),
        "suites": str(suites).lower(),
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
