"""Which tests run where in CI: the `serial` tests, and the shard (`--shard K/N`) each test belongs to.

tests/conftest.py marks every test under a `SERIAL` path `serial` and, given `--shard K/N`, deselects the
tests of every other shard. CI runs each shard as `pytest -n auto -m "not serial" --shard K/N` and then
`pytest -m serial --shard K/N`, so a serial test runs on its own, with the CPU to itself."""

import zlib
from typing import Final

import pytest

SERIAL: Final[dict[str, str]] = {
    "tests/ai/test_usage.py": "the Redis usage store's timeouts and totals flake under load (ticket 17tnw2bu27m)",
    "tests/ai/test_usage_retry.py": "the usage store's retry queue waits on timers that a busy CPU stretches (17tnw2bu27m)",
    "tests/test_json_cost.py": "measures how long the JSON codec takes, so it must not share a CPU with other workers",
    "tests/subscriptions/test_delivery.py": "WebSocket delivery within a few seconds: late under load, not wrong",
    "tests/subscriptions/test_recheck_order.py": "WebSocket re-checks held up and released on a timer",
}
"""Test files (paths from the repository root) that run serially, each with the reason. Add a file here, or mark a
single test `@pytest.mark.serial`, only when it measures time or waits on a deadline; anything else belongs in
the parallel run."""


AWAITED: Final = frozenset({"tests/test_json_cost.py"})
"""`SERIAL` files not in the repository yet: the pull request that adds them (#180 for the JSON cost gates) is open.
Remove a path from here once it lands (tests/test_test_selection.py checks every other `SERIAL` file exists)."""


def is_serial(nodeid: str) -> bool:
    """Whether the test `nodeid` (`path::name[params]`) is in a `SERIAL` file."""
    return nodeid.split("::", 1)[0] in SERIAL


def parse_shard(value: str) -> tuple[int, int]:
    """`K/N` as (K, N), with 1 <= K <= N; a pytest.UsageError otherwise."""
    index, _, count = value.strip().partition("/")
    if index.isdigit() and count.isdigit() and 1 <= int(index) <= int(count):
        return int(index), int(count)
    raise pytest.UsageError(f"--shard takes K/N with 1 <= K <= N, such as 1/2; not {value!r}")


def shard_of(nodeid: str, count: int) -> int:
    """The shard, 1 to `count`, that the test `nodeid` belongs to: a hash of the id alone, so it is the same
    in every process (each xdist worker collects for itself) whatever else is collected or selected."""
    return zlib.crc32(nodeid.encode()) % count + 1
