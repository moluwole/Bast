"""The docker tests skip only when a registry refuses an image pull for its rate limit (not marked `docker`:
this runs in the normal suite)."""

import pytest

from .conftest import PULL_LIMIT_PATTERNS, pull_rate_limited

BUILD_429 = (
    "ERROR: failed to solve: python:3.13-slim@sha256:168d: failed to resolve source metadata for "
    "docker.io/library/python:3.13-slim@sha256:168d: unexpected status from HEAD request to "
    "https://registry-1.docker.io/v2/library/python/manifests/sha256:168d: 429 Too Many Requests"
)
COMPOSE_TOOMANY = (
    " db Error Head \"https://registry-1.docker.io/v2/library/postgres/manifests/sha256:97fb\": toomanyrequests: "
    "You have reached your unauthenticated pull rate limit. https://www.docker.com/increase-rate-limit"
)
UV_429 = (
    "  × Failed to fetch: `https://pypi.org/simple/sqlalchemy/`\n"
    "  ╰─▶ HTTP status client error (429 Too Many Requests) for url (https://pypi.org/simple/sqlalchemy/)"
)


@pytest.mark.parametrize("output", [BUILD_429, COMPOSE_TOOMANY, f"#5 building\n{COMPOSE_TOOMANY}\nexit 1"])
def test_an_image_pull_refused_for_the_rate_limit(output: str) -> None:
    assert pull_rate_limited(output)


@pytest.mark.parametrize("output", [UV_429, "429 Too Many Requests", "error: tests failed", ""])
def test_other_failures_are_not_the_pull_limit(output: str) -> None:
    assert not pull_rate_limited(output)


def test_the_ci_guard_matches_the_skip_reason() -> None:
    """The CI job fails on any skip whose reason the guard does not match: it must match ours."""
    import re
    from pathlib import Path

    from .conftest import PULL_LIMIT_SKIP

    workflow = (Path(__file__).resolve().parents[2] / ".github" / "workflows" / "ci.yml").read_text()
    guard = re.search(r'grep -v -E "([^"]+)"', workflow)
    assert guard, "the docker job has no grep -v -E guard"
    assert re.search(guard.group(1), PULL_LIMIT_SKIP)
    assert set(guard.group(1).split("|")) == set(PULL_LIMIT_PATTERNS)
