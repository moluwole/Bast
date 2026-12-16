"""What `bast._json.loads` costs when a body holds a number that may overflow, against what the same body
costs without it (Shadow, review rounds 2 and 3; the owner asked for the forced slow path to be fixed).

Ratios of best-of-N CPU times in one process, so the load on the host mostly cancels out. The bounds are loose:
these tests catch a return to work for each value of the body, not a few percent. The exact call counts are pinned in
`tests/test_json.py`.
"""

import time
import timeit
from collections.abc import Callable

import pytest

from bast import _json

MiB = 1 << 20
TRIGGER = b"-10000000000000000000"  # a 64-bit overflow: read as a float
CHUNK = b"[" * 10 + b"0" + b"]" * 10 + b","  # Shadow's shape: many small, nested containers


def _body(size: int, unit: bytes, first: bytes) -> bytes:
    head, tail = b'{"t": ' + first + b', "x": [', b"0]}"
    return head + unit * ((size - len(head) - len(tail)) // len(unit)) + tail


def _ratio(run: Callable[[], object], against: Callable[[], object]) -> float:
    """Best of 9 of `run` over best of 9 of `against`, in this process's CPU time (CI runs the suite on every CPU, so
    time spent waiting for one is not counted), the two timed in turn so that what load is left falls on both."""
    ours: list[float] = []
    theirs: list[float] = []
    for _ in range(9):
        ours.append(timeit.timeit(run, number=1, timer=time.process_time))
        theirs.append(timeit.timeit(against, number=1, timer=time.process_time))
    return min(ours) / min(theirs)


@pytest.mark.parametrize("unit", [CHUNK, b"[0],", b"1,", b'"a",'])
def test_a_body_with_a_number_that_may_overflow_costs_about_what_it_costs_without(unit: bytes) -> None:
    triggered, untriggered = _body(MiB, unit, TRIGGER), _body(MiB, unit, b"1")
    assert _json.loads(triggered)["t"] == -1e19
    assert _ratio(lambda: _json.loads(triggered), lambda: _json.loads(untriggered)) <= 2


def test_a_large_body_with_a_number_that_may_overflow_costs_about_what_it_costs_without() -> None:
    """At 4 MiB too: a second value alive while the first is (Shadow, round 3, M1) grows with the body faster
    than the body does, and shows here. Against the same body untriggered, not a smaller one: two sizes differ in
    how they sit in the caches, which a loaded host makes worse."""
    triggered, untriggered = _body(4 * MiB, CHUNK, TRIGGER), _body(4 * MiB, CHUNK, b"1")
    assert _ratio(lambda: _json.loads(triggered), lambda: _json.loads(untriggered)) <= 2


@pytest.mark.parametrize(
    "unit",
    [b"1e300,", b"100000000000000000000,", b"10000000000000000000,", b"100000000000000000000,[0],[0],[0],[0],"],
)
def test_a_body_full_of_numbers_that_may_overflow_costs_no_more_than_a_nested_one(unit: bytes) -> None:
    """Every number looked at: the cost is linear, and no more than about what the costliest ordinary body of the
    same size (many small, nested containers) costs to decode: about 0.8-1.2 times on an idle host."""
    flood, nested = _body(MiB, unit, b"1"), _body(MiB, CHUNK, b"1")
    _json.loads(flood)
    assert _ratio(lambda: _json.loads(flood), lambda: _json.loads(nested)) <= 3


def _spread(count: int, number: bytes) -> bytes:
    """1 MiB of 10-deep chunks with `count` copies of `number` spread evenly among them."""
    chunks = (MiB - count * len(number)) // len(CHUNK)
    pieces, done = [b"["], 0
    for i in range(count):
        upto = (i + 1) * chunks // count
        pieces += (CHUNK * (upto - done), number)
        done = upto
    pieces += (CHUNK * (chunks - done), b"0]")
    return b"".join(pieces)


@pytest.mark.parametrize("count", [300, 8000, 16000, 30000])
@pytest.mark.parametrize("number", [TRIGGER + b",", b"1e300,", b'"\\ud83d\\ude00", ' + TRIGGER + b","])
def test_many_numbers_that_may_overflow_among_nested_values_cost_about_what_none_do(count: int, number: bytes) -> None:
    """Past what `_careful` looks at one by one too (review round 4, Shadow L2): about 0.9-1.5 times on an idle host."""
    triggered, untriggered = _spread(count, number), _spread(1, b"1,")
    assert len(_json.loads(triggered)) > count
    assert _ratio(lambda: _json.loads(triggered), lambda: _json.loads(untriggered)) <= 2
