"""Remind a pull request's author about feature pages their code change did not touch.

CI (the ``docs`` job, pull requests only) pipes the changed file names in::

    git -c core.quotePath=false diff --name-only --no-renames "origin/${BASE_REF}...HEAD" \
        | uv run python scripts/docs_reminder.py

For every feature whose code changed while its documentation page did not, one GitHub
``::warning`` annotation is printed. The script never fails the build: it always exits 0.
Only the fixed page paths below are printed, so nothing from the diff reaches a workflow command.
"""

from __future__ import annotations

import sys
from typing import TextIO

_DB = "docs/features/database.md"
_AUTH = "docs/features/auth.md"
_ORGS = "docs/features/organizations.md"
_AUDIT = "docs/features/audit.md"
_JOBS = "docs/features/jobs.md"
_SCHEDULING = "docs/features/scheduling.md"
_MAIL = "docs/features/mail.md"
_STORAGE = "docs/features/storage.md"
_MCP = "docs/features/mcp.md"
_MCP_TOKENS = "docs/features/mcp-tokens.md"
_RATE_LIMITS = "docs/features/rate-limiting.md"
_SEARCH = "docs/features/search.md"
_OBSERVABILITY = "docs/deployment/observability.md"
_AI = "docs/features/ai.md"
_ERROR_REPORTS = "docs/deployment/error-reporting.md"

# A prefix ending in "/" is a directory and matches by startswith; any other prefix is a file
# and matches exactly. The longest matching prefix wins.
FEATURE_PAGES: dict[str, str] = {
    "src/bast/database/": _DB,
    "src/bast/models/": _DB,
    "src/bast/migrations/": _DB,
    "src/bast/modules/database.py": _DB,
    "src/bast/auth/": _AUTH,
    "src/bast/modules/auth.py": _AUTH,
    "src/bast/organizations/": _ORGS,
    "src/bast/modules/organizations.py": _ORGS,
    "src/bast/audit.py": _AUDIT,
    "src/bast/modules/audit.py": _AUDIT,
    "src/bast/jobs/": _JOBS,
    "src/bast/modules/jobs.py": _JOBS,
    "src/bast/jobs/cron.py": _SCHEDULING,
    "src/bast/jobs/schedule.py": _SCHEDULING,
    "src/bast/jobs/scheduler.py": _SCHEDULING,
    "src/bast/mail/": _MAIL,
    "src/bast/modules/mail.py": _MAIL,
    "src/bast/storage/": _STORAGE,
    "src/bast/uploads/": _STORAGE,
    "src/bast/modules/storage.py": _STORAGE,
    "src/bast/mcp/": _MCP,
    "src/bast/modules/mcp.py": _MCP,
    "src/bast/mcp/tokens.py": _MCP_TOKENS,
    "src/bast/rate_limits/": _RATE_LIMITS,
    "src/bast/modules/rate_limits.py": _RATE_LIMITS,
    "src/bast/search/": _SEARCH,
    "src/bast/modules/search.py": _SEARCH,
    "src/bast/events.py": "docs/features/events.md",
    "src/bast/middleware.py": "docs/features/middleware.md",
    "src/bast/ai/": _AI,
    "src/bast/modules/ai.py": _AI,
    "src/bast/observability/": _OBSERVABILITY,
    "src/bast/modules/observability.py": _OBSERVABILITY,
    "src/bast/error_reports/": _ERROR_REPORTS,
}


def _page_for(path: str) -> str | None:
    best: str | None = None
    for prefix in FEATURE_PAGES:
        matches = path.startswith(prefix) if prefix.endswith("/") else path == prefix
        if matches and (best is None or len(prefix) > len(best)):
            best = prefix
    return FEATURE_PAGES[best] if best is not None else None


def pages_to_check(changed: list[str]) -> list[str]:
    """Sorted, de-duplicated pages whose feature code changed while the page itself did not."""
    paths = {p.strip() for p in changed if p.strip()}
    pages = {page for p in paths if (page := _page_for(p)) is not None}
    return sorted(pages - paths)


def main(stdin: TextIO = sys.stdin, stdout: TextIO = sys.stdout) -> int:
    for page in pages_to_check(stdin.read().splitlines()):
        print(
            f"::warning title=Docs::{page} was not changed, but its feature's code was. "
            "Update it if behaviour a user can see changed.",
            file=stdout,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
