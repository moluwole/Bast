"""The CI workflows point `TEST_REDIS_URL` at an address, not at a host name the runner must look up.

asyncio resolves a host name through `getaddrinfo` on the default thread pool before it connects, and
the Redis stores count that lookup against their connect timeout (0.5 s for the rate-limit store). A
test that opens 20 connections at once queues 20 lookups on that pool, which on a busy runner can take
longer than the timeout (ticket 17tnw2bq75d). A numeric host skips the lookup entirely. A job running
in a container may use one of its own service names instead, which Docker's DNS answers."""

import ipaddress
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"


def _redis_urls(node: object) -> Iterator[str]:
    """Every `TEST_REDIS_URL` value anywhere under `node` (a job's or a step's env)."""
    if isinstance(node, dict):
        for key, value in cast("dict[object, object]", node).items():
            if key == "TEST_REDIS_URL":
                yield str(value)
            else:
                yield from _redis_urls(value)
    elif isinstance(node, list):
        for item in cast("list[object]", node):
            yield from _redis_urls(item)


def _cases() -> list[Any]:
    cases: list[Any] = []
    for path in sorted([*WORKFLOWS.glob("*.yml"), *WORKFLOWS.glob("*.yaml")]):
        workflow = cast("dict[str, Any]", yaml.safe_load(path.read_text()))
        for url in _redis_urls(workflow.get("env")):
            cases.append(pytest.param(url, frozenset[str](), id=f"{path.name}:env"))
        jobs = cast("dict[str, dict[str, Any]]", workflow.get("jobs") or {})
        for name, job in jobs.items():
            # Service names resolve only from a job that runs in a container itself.
            services = frozenset[str](job.get("services") or {}) if job.get("container") else frozenset[str]()
            for url in _redis_urls({key: value for key, value in job.items() if key != "services"}):
                cases.append(pytest.param(url, services, id=f"{path.name}:{name}"))
    return cases


def needs_no_lookup(url: str, services: frozenset[str]) -> bool:
    """True when connecting to `url` resolves nothing through the runner's resolver."""
    host = urlsplit(url).hostname
    if host is None:
        return False
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return host in services
    return True


@pytest.mark.parametrize(
    ("url", "services", "expected"),
    [
        ("redis://127.0.0.1:6379/0", frozenset[str](), True),
        ("redis://[::1]:6379/0", frozenset[str](), True),
        ("redis://redis:6379/0", frozenset({"redis"}), True),
        ("redis://localhost:6379/0", frozenset[str](), False),
        ("redis://LOCALHOST:6379/0", frozenset[str](), False),
        ("redis://localhost.:6379/0", frozenset[str](), False),
        ("redis://redis:6379/0", frozenset[str](), False),  # a service name, but the job is not in a container
        ('"redis://127.0.0.1:6379/0"', frozenset[str](), False),  # quoted text, not a URL
    ],
)
def test_needs_no_lookup(url: str, services: frozenset[str], expected: bool) -> None:
    assert needs_no_lookup(url, services) is expected


def test_the_workflows_set_a_redis_url() -> None:
    assert _cases(), "no TEST_REDIS_URL found in .github/workflows"


@pytest.mark.parametrize(("url", "services"), _cases())
def test_the_redis_url_needs_no_lookup(url: str, services: frozenset[str]) -> None:
    assert needs_no_lookup(url, services), f"use redis://127.0.0.1:6379/0, not {url}"
