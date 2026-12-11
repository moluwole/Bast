"""The CI workflows point `TEST_REDIS_URL` at an address, not at `localhost`.

asyncio resolves a host name through `getaddrinfo` on the default thread pool before it connects, and
the Redis stores count that lookup against their connect timeout (0.5 s for the rate-limit store). A
test that opens 20 connections at once queues 20 lookups on that pool, which on a busy runner can take
longer than the timeout (ticket 17tnw2bq75d). A numeric host skips the lookup entirely; a job running
in a container keeps its service name, which Docker's own DNS answers."""

import re
from pathlib import Path
from urllib.parse import urlsplit

import pytest

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"
URL = re.compile(r"^\s*TEST_REDIS_URL:\s*(\S+)\s*$", re.MULTILINE)


def _urls() -> list[tuple[str, str]]:
    return [(path.name, url) for path in sorted(WORKFLOWS.glob("*.yml")) for url in URL.findall(path.read_text())]


def test_the_workflows_set_a_redis_url() -> None:
    assert _urls(), "no TEST_REDIS_URL found: the pattern below no longer matches the workflows"


@pytest.mark.parametrize(("workflow", "url"), _urls())
def test_the_redis_url_needs_no_localhost_lookup(workflow: str, url: str) -> None:
    assert urlsplit(url).hostname != "localhost", f"{workflow}: use redis://127.0.0.1:6379/0, not {url}"
