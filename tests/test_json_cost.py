"""What `bast._json.loads` costs when a body holds a number that may overflow, against what the same body
costs without it (Shadow, review rounds 2 and 3; the owner asked for the forced slow path to be fixed).

Ratios of best-of-N CPU times in one process, so the load on the host mostly cancels out. The bounds are loose:
these tests catch a return to work for each value of the body, not a few percent. The exact call counts are pinned in
`tests/test_json.py`, and the exact read's Python steps are counted here, with no clock (`_steps`).
"""

import gc
import json
import sys
import threading
import time
import timeit
from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any, Final

import pytest

from bast import _json

MiB = 1 << 20
CEILING = 1.75
"""What no 1 MiB body tested here may cost, but the worst mixed one (`MIXED_CEILING`), against the costliest ordinary
1 MiB body (10-deep chunks, untriggered): the owner's target is about 1.5 times (the coordinator's ruling, review
round 4), measured 1.3-1.45 at the worst; the rest is room for a loaded host. Known to be over it, and not tested yet:
plain integers sent to a `list[Decimal]` (17tnw2bwk5z)."""
TRIGGER = b"-10000000000000000000"  # a 64-bit overflow: read as a float
CHUNK = b"[" * 10 + b"0" + b"]" * 10 + b","  # Shadow's shape: many small, nested containers


def _body(size: int, unit: bytes, first: bytes) -> bytes:
    head, tail = b'{"t": ' + first + b', "x": [', b"0]}"
    return head + unit * ((size - len(head) - len(tail)) // len(unit)) + tail


def _ratio(run: Callable[[], object], against: Callable[[], object]) -> float:
    """Best of 9 of `run` over best of 9 of `against`, in this process's CPU time (CI runs the suite on every CPU, so
    time spent waiting for one is not counted), the two timed in turn so that what load is left falls on both, with the
    garbage collector on as a server runs (`timeit` turns it off: review round 5, Shadow L3). What the process holds
    already is frozen first, so that the collector walks what the decode makes and not what other tests left."""
    ours: list[float] = []
    theirs: list[float] = []
    enabled = gc.isenabled()
    gc.collect()
    gc.freeze()
    try:
        for _ in range(9):
            ours.append(timeit.Timer(run, "gc.enable()", timer=time.process_time).timeit(number=1))
            theirs.append(timeit.Timer(against, "gc.enable()", timer=time.process_time).timeit(number=1))
    finally:
        gc.unfreeze()
        if not enabled:
            gc.disable()
    return min(ours) / min(theirs)


_record: list[Callable[[str, object], None]] = []
"""The running test's `record_property`, set by `_report_ratios`."""


@pytest.fixture(autouse=True)
def _report_ratios(record_property: Callable[[str, object], None]) -> Iterator[None]:
    """Each measured ratio is kept for the test's report (`record_property`: a JUnit XML property) and printed
    (shown with `-rP` or `-rA`, and in a failing test's captured output, which is what CI shows)."""
    _record.append(record_property)
    try:
        yield
    finally:
        _record.pop()


def _report(ratios: list[float], bound: float) -> str:
    line = f"cost ratio {', '.join(f'{r:.2f}' for r in ratios)} (bound {bound})"
    print(line)
    if _record:
        _record[-1]("cost_ratios", ", ".join(f"{r:.3f}" for r in ratios))
        _record[-1]("cost_bound", bound)
    return line


def _assert_at_most(bound: float, run: Callable[[], object], against: Callable[[], object]) -> None:
    """`run` costs at most `bound` times `against`: measured up to three times, failing only when every one of them is
    over (review: a busy CI runner put one best-of-9 at 1.7536 against 1.75). A real regression is over each time;
    the bound itself is not loosened. The ratios measured are reported either way (`_report`), and named in the
    failure."""
    ratios: list[float] = []
    for _ in range(3):
        ratios.append(_ratio(run, against))
        if ratios[-1] <= bound:
            _report(ratios, bound)
            return
    pytest.fail(f"{_report(ratios, bound)}: costs {', '.join(f'{r:.2f}' for r in ratios)} times, each over {bound}")


@pytest.mark.parametrize("unit", [CHUNK, b"[0],", b"1,", b'"a",'])
def test_a_body_with_a_number_that_may_overflow_costs_about_what_it_costs_without(unit: bytes) -> None:
    triggered, untriggered = _body(MiB, unit, TRIGGER), _body(MiB, unit, b"1")
    assert _json.loads(triggered)["t"] == -1e19
    _assert_at_most(2, lambda: _json.loads(triggered), lambda: _json.loads(untriggered))


def test_a_large_body_with_a_number_that_may_overflow_costs_about_what_it_costs_without() -> None:
    """At 4 MiB too: a second value alive while the first is (Shadow, round 3, M1) grows with the body faster
    than the body does, and shows here. Against the same body untriggered, not a smaller one: two sizes differ in
    how they sit in the caches, which a loaded host makes worse."""
    triggered, untriggered = _body(4 * MiB, CHUNK, TRIGGER), _body(4 * MiB, CHUNK, b"1")
    _assert_at_most(2, lambda: _json.loads(triggered), lambda: _json.loads(untriggered))


@pytest.mark.parametrize(
    "unit",
    [b"1e300,", b"100000000000000000000,", b"10000000000000000000,", b"100000000000000000000,[0],[0],[0],[0],"],
)
def test_a_body_full_of_numbers_that_may_overflow_costs_no_more_than_a_nested_one(unit: bytes) -> None:
    """Every number looked at: the cost is linear, and no more than about what the costliest ordinary body of the
    same size (many small, nested containers) costs to decode: about 0.8-1.2 times on an idle host."""
    flood, nested = _body(MiB, unit, b"1"), _body(MiB, CHUNK, b"1")
    _json.loads(flood)
    _assert_at_most(CEILING, lambda: _json.loads(flood), lambda: _json.loads(nested))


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
    _assert_at_most(2, lambda: _json.loads(triggered), lambda: _json.loads(untriggered))


@pytest.mark.parametrize("count", [1, 8000, 10000, 13000, 22000])
@pytest.mark.parametrize("number", [TRIGGER + b",", b"100000000000000000000,", b"1e300,"])
def test_no_body_costs_much_more_than_the_costliest_ordinary_body(count: int, number: bytes) -> None:
    """The target, in absolute terms: whatever numbers a client puts among nested values, either side of where
    `_careful` hands over to `_many` (one for each 128 bytes), the body costs about what an ordinary nested one does."""
    triggered, nested = _spread(count, number), _body(MiB, CHUNK, b"1")
    _assert_at_most(CEILING, lambda: _json.loads(triggered), lambda: _json.loads(nested))


ROW = b'{"id": 1, "name": "n1", "v": 0.5, "ok": true},'


@pytest.mark.parametrize(("unit", "count"), [(b"1,", 300), (ROW, 300), (ROW, 2000), (b'"abc1",', 300)])
def test_hundreds_of_numbers_that_may_overflow_cost_about_what_none_do(unit: bytes, count: int) -> None:
    """Just past `_FEW` (review round 4, Vera: the cliff at 257) in bodies that are cheap to decode: about 1.1-1.9
    times on a loaded host, 2.5 allowing for one (review round 5, Quinn M2); the old codecs cost 2-6 times."""
    triggered = b"[" + (unit * (MiB // len(unit) // count) + TRIGGER + b",") * count + b"0]"
    untriggered = triggered.replace(TRIGGER, b"-1")
    _assert_at_most(2.5, lambda: _json.loads(triggered), lambda: _json.loads(untriggered))


@pytest.mark.parametrize("count", [8000, 8300, 20000])
@pytest.mark.parametrize("unit", [b"1,", b"[0],", ROW])
def test_no_flat_body_costs_much_more_than_the_costliest_ordinary_body(unit: bytes, count: int) -> None:
    """Either side of the hand-over in bodies of many small values (review round 5, Quinn M1: the standard library
    reads each integer through Python past it), and a flood of 64-bit ids (Vera)."""
    triggered = b"[" + (unit * (MiB // len(unit) // count) + TRIGGER + b",") * count + b"0]"
    nested = _body(MiB, CHUNK, b"1")
    _assert_at_most(CEILING, lambda: _json.loads(triggered), lambda: _json.loads(nested))


def test_a_flood_of_64_bit_ids_costs_no_more_than_the_costliest_ordinary_body() -> None:
    ids = b"[" + b",".join(str(18446744073709551615 - 7919 * i).encode() for i in range(50000)) + b"]"
    nested = _body(MiB, CHUNK, b"1")
    _assert_at_most(CEILING, lambda: _json.loads(ids), lambda: _json.loads(nested))


@pytest.mark.parametrize(
    "unit",
    [
        CHUNK,
        b"1.5,",
        b"12345678901234567.89,",
        b"1,",
        TRIGGER + b",",
        b"1e300,",
        ROW,
        b'"\\ud83d\\ude00", 1.5,',
        b'{"minor": "1", "amount": 0.25},',
        b"[[[[[[[[[[0.5]]]]]]]]]],",  # the costliest shape, full of fractions: past `_EXACT_MOST`, refused
        b"[0.5],",
        b'{"a": 0.5},',
        b"[[[[[[[[[[1]]]]]]]]]],",  # no fraction: pydantic_core alone
    ],
)
def test_no_body_read_exactly_costs_much_more_than_the_costliest_ordinary_body(unit: bytes) -> None:
    """The exact path (`exact_fractions`, for an action whose input holds a `Decimal`: decision D1) within the same
    bound: the standard library's decoder, a `JsonNumber` for each number with a fraction, and the checks `loads`
    makes only where the text may need them."""
    body, nested = _body(MiB, unit, b"1"), _body(MiB, CHUNK, b"1")

    def read() -> object:
        try:
            return _json.loads(body, exact_fractions=True)
        except _json.JSONTooCostly:
            return None

    _assert_at_most(CEILING, read, lambda: _json.loads(nested))


@pytest.mark.parametrize(
    "unit",
    [
        b"[[[[[[[[[[0.5]]]]]]]]]],",
        b"[0.5],",
        b'{"amount": 0.25},',
        b"0.5,",
        b"[[0.5, 1, 2]],",
        b"[1,1,1,1,1,1,1,1,0.5],",  # values the count does not see: within 1 MiB, still cheap
        b'{"a":1,"b":2,"c":3,"d":4,"e":0.5},',
    ],
)
def test_the_costliest_body_read_exactly_is_well_within_the_bound(unit: bytes) -> None:
    """The bodies just inside `_EXACT_MOST` that the standard library reads, padded to 1 MiB with a string: at most
    about half the ceiling here, so that a CPU where the standard library is twice as slow (CI's x86 runners: #180)
    stays under it."""
    per_unit = unit.count(b"[") + unit.count(b"{") + unit.count(b".")
    count = min(_json._EXACT_MOST // per_unit - 2, (MiB - 20) // len(unit))  # pyright: ignore[reportPrivateUsage]
    filler = MiB - count * len(unit)
    body = b'{"x": [' + unit * count + b'"' + b"a" * max(filler - 20, 0) + b'"]}'
    nested = _body(MiB, CHUNK, b"1")
    _json.loads(body, exact_fractions=True)
    _assert_at_most(CEILING / 2, lambda: _json.loads(body, exact_fractions=True), lambda: _json.loads(nested))


STRINGS: Final = [
    b'"1.10",',
    b'["0.5"],',
    b'{"a": "0.5"},',
    b'"0.5", 0.5,',
    b'"[[[[1.5",',
    b'["",""],',
    b'{"":""},',
    b'"a",0.5,',
]
"""What fills a 1 MiB body of strings past the count on the raw text."""
AT_THE_CAP: Final = b'["0.5"],'
"""The one of `STRINGS` that holds as many containers as `_EXACT_MOST` admits, with a string in each: the costliest."""


@pytest.mark.parametrize("unit", STRINGS)
def test_a_body_of_strings_past_the_raw_count_costs_well_within_the_bound(unit: bytes) -> None:
    """Strings that look like decimals past the count on the raw text are counted again outside the strings (fix round
    3): a body that then needs no exact read is what `loads` reads, and one within the cap is read by the standard
    library, beside every string it holds; at most about half the ceiling here, as the bodies read within the cap.

    `AT_THE_CAP` alone is held to the whole ceiling, which is what is promised of any body. Half of it is room for a
    CPU where the standard library is slower, and some of CI's x86 runners are that CPU: there this body, the costliest
    of its kind, costs 0.88 to 0.96 (0.71 to 0.82 on others, about 0.64 on an arm64 host), so half the ceiling failed
    on its true cost, by the runner CI was given (17tnw2bwh40). Work for each value is caught by the test below,
    whatever the CPU. What neither catches: more work in C that keeps the body under its bound here, such
    as decoding it twice."""
    body, nested = _body(MiB, unit, b"1.5"), _body(MiB, CHUNK, b"1")
    _json.loads(body, exact_fractions=True)
    bound = CEILING if unit == AT_THE_CAP else CEILING / 2
    _assert_at_most(bound, lambda: _json.loads(body, exact_fractions=True), lambda: _json.loads(nested))


MOST_STEPS: Final = 1000
"""The most Python steps a 1 MiB body may take: 99 to 132 measured, and more than 100,000 for one step a value."""


def _steps(run: Callable[[], object]) -> int:
    """How many steps `run` takes in Python: each function started (one that C calls back is seen only there), line,
    call and jump (a comprehension's loop is a jump for each item, with no call). Counted, not timed: the same on any
    CPU, however loaded. Only this thread's, and with the garbage collector off, so that no other thread and no
    finalizer of what other tests left is counted."""
    monitoring = sys.monitoring
    events = monitoring.events
    counted = (events.PY_START, events.LINE, events.CALL, events.JUMP)
    tool, steps = 4, 0  # an id no debugger, coverage or profiler takes by convention
    ours, collecting = threading.get_ident(), gc.isenabled()

    def count(*_: object) -> None:
        nonlocal steps
        steps += threading.get_ident() == ours

    monitoring.use_tool_id(tool, "bast-json-cost")
    gc.disable()
    try:
        for event in counted:
            monitoring.register_callback(tool, event, count)
        monitoring.set_events(tool, sum(counted))
        run()
    finally:
        monitoring.set_events(tool, 0)
        for event in counted:
            monitoring.register_callback(tool, event, None)
        monitoring.free_tool_id(tool)
        if collecting:
            gc.enable()
    return steps


@pytest.mark.parametrize("unit", STRINGS)
def test_a_body_of_strings_past_the_raw_count_takes_no_python_step_for_each_value(unit: bytes) -> None:
    """Every string and value of the body is handled in C: Python takes the same few steps however many there are. It
    does not see how long the work in C takes: that is the test above."""
    body = _body(MiB, unit, b"1.5")
    _json.loads(body, exact_fractions=True)  # what is imported or cached on a first read is not counted
    assert 0 < _steps(lambda: _json.loads(body, exact_fractions=True)) < MOST_STEPS


def _strings_cut_one_by_one(text: bytes) -> bytes:
    return b" ".join([part for at, part in enumerate(text.split(b'"')) if at % 2 == 0])


def _object_by_object(text: str, **_: object) -> object:
    def same(made: dict[str, object]) -> dict[str, object]:
        return made

    return json.loads(text, object_hook=same)


def _number_by_number(text: str, **_: object) -> object:
    def kept(number: str) -> _json.NumberText:
        return _json.NumberText(number)

    return json.loads(text, parse_float=kept)


@pytest.mark.parametrize(
    ("unit", "place", "slow"),
    [
        (AT_THE_CAP, "_outside_strings", _strings_cut_one_by_one),
        (b'{"a": "0.5"},', "json", SimpleNamespace(loads=_object_by_object)),
        (b'"a",0.5,', "json", SimpleNamespace(loads=_number_by_number)),
    ],
    ids=["strings", "objects", "numbers"],
)
def test_the_step_count_sees_work_for_each_value(
    unit: bytes, place: str, slow: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The count above would fail for a step in Python for each string, object or number: each is put back here."""
    body = _body(MiB, unit, b"1.5")
    monkeypatch.setattr(_json, place, slow)
    assert _steps(lambda: _json.loads(body, exact_fractions=True)) > 100 * MOST_STEPS


WORST: Final = [
    (b"0.5", b"0.5"),
    (b"1e3", b"1e3"),
    (b"5e-7", b"5e-7"),
    (b"1e-995", b"1e-995"),
    (b"1e300", b"1e-995"),
    (b"2e-308", b"2e-308"),
    (b"9e-309", b"9e-309"),
    (b"1e300", b"2e-308"),
]
WORST_IDS: Final = [
    "fraction",
    "exponent",
    "small-exponent",
    "near-limit",
    "near-limit-after-1e300",
    "slow-parse",
    "slow-parse-subnormal",
    "slow-parse-after-1e300",
]


def _at_the_cap(first: bytes, number: bytes, count: int | None = None) -> tuple[bytes, int]:
    """A 1 MiB body of as many numbers as the cap admits (`first`, then `number`), or `count` of them, in a list
    under `values`, padded with a string; and the length of the part before the string."""
    if count is None:
        count = _json._EXACT_MOST - 3  # pyright: ignore[reportPrivateUsage]  # the object, the list, and `pad`'s none
    numbers = b'{"values": [' + b",".join([first] + [number] * (count - 1)) + b'], "pad": "'
    return numbers + b"a" * (MiB - len(numbers) - 2) + b'"}', len(numbers)


@pytest.mark.parametrize(("first", "number"), WORST, ids=WORST_IDS)
def test_the_worst_body_the_cap_admits_costs_no_more_than_the_costliest_ordinary_request(
    first: bytes, number: bytes
) -> None:
    """End to end for the input, short of the action: a `list[Decimal]` input of as many numbers as the cap admits
    (a fraction, or an exponent form, whose `str` keeps its exponent; `1e-995` is 997 characters written out,
    each counted from its `str` and `adjusted()`; a `1e300` first is looked at before the read; `2e-308` and
    `9e-309` take `float()` up to half a microsecond each, dtoa's slow path, which no `Decimal` now pays: review
    round 5), padded with a string to 1 MiB, decoded exactly (each number kept as its text), settled for the input
    (`bast._json.exact_input`: each made a `Decimal` from its text), validated and walked for their length
    (`bast.pipeline._read_numbers`), against the costliest ordinary 1 MiB request (10-deep chunks, decoded and
    validated as `Any`). Measured about 0.4 to 0.6 on an arm64 host for every case, the decode about a third of it
    (the standard library's, which is about twice as slow on CI's x86 runners, #180), the walk a fifth: CEILING
    leaves room for that CPU and a loaded host. Against the costliest request of only the same size (half a MiB) it
    is about 1, reported here and not bounded."""
    from decimal import Decimal

    from pydantic import create_model

    from bast.pipeline import _read_numbers  # pyright: ignore[reportPrivateUsage]

    worst, before_pad = _at_the_cap(first, number)
    nested = _body(MiB, CHUNK, b"1")
    half = _body(before_pad, CHUNK, b"1")
    decimals = create_model("Decimals", values=(list[Decimal], ...), pad=(str, ...))
    ordinary = create_model("Ordinary", t=(Any, ...), x=(Any, ...))

    def read() -> None:
        validated = decimals.model_validate(_json.exact_input(decimals, _json.loads(worst, exact_fractions=True)))
        assert _read_numbers(validated) is None

    read()
    same_size = _ratio(read, lambda: ordinary.model_validate(_json.loads(half)))
    print(f"against the costliest request of the same size: {same_size:.2f}")
    _assert_at_most(CEILING, read, lambda: ordinary.model_validate(_json.loads(nested)))


@pytest.mark.parametrize("target", ["float", "Any"])
@pytest.mark.parametrize(
    ("first", "number"), [(b"2e-308", b"2e-308"), (b"1e300", b"2e-308")], ids=["slow", "after-1e300"]
)
def test_numbers_read_exactly_for_a_float_cost_well_within_the_bound(first: bytes, number: bytes, target: str) -> None:
    """The worst body for a float target beside a `Decimal` (so read exactly): a `list[float]`, or a `list[Any]`,
    fed as many `2e-308`s as the cap admits. Each is made a float once, all at once in Rust (`bast._json._Floats`),
    where `float()` takes up to half a microsecond for each (review round 5: 1.23 to 1.37 before). Measured about
    0.3 on an arm64 host, the standard library's decode most of it, which the exact read pays for any body (main's
    plain read of the same body, by pydantic_core alone, is about 0.05: it reads no number's text); bounded at half
    the ceiling, as every body read exactly is (`test_the_costliest_body_read_exactly_is_well_within_the_bound`),
    so that a CPU where the standard library is twice as slow stays under it."""
    from decimal import Decimal

    from pydantic import create_model

    from bast.pipeline import _read_numbers  # pyright: ignore[reportPrivateUsage]

    worst, _ = _at_the_cap(first, number)
    values: Any = list[float] if target == "float" else list[Any]
    model = create_model("Floats", values=(values, ...), pad=(str, ...), amount=(Decimal, Decimal(0)))
    ordinary = create_model("Ordinary", t=(Any, ...), x=(Any, ...))
    nested = _body(MiB, CHUNK, b"1")

    def read() -> None:
        validated: Any = model.model_validate(_json.exact_input(model, _json.loads(worst, exact_fractions=True)))
        assert _read_numbers(validated) is None
        assert type(validated.values[-1]) is float

    read()
    _assert_at_most(CEILING / 2, read, lambda: ordinary.model_validate(_json.loads(nested)))


def _same(value: object) -> object:
    return value


KEPT_SHAPES: Final = ["Decimal | int", "Decimal | str", "float | Decimal", "Decimal, before-validator"]


@pytest.mark.parametrize("shape", KEPT_SHAPES)
@pytest.mark.parametrize("number", [b"0.5", b"2e-308"], ids=["fraction", "slow-parse"])
def test_the_worst_body_for_a_union_or_a_validator_costs_no_more_than_the_costliest_ordinary_request(
    shape: str, number: bytes
) -> None:
    """A `list` of a union holding a `Decimal`, or of a `Decimal` with a validator before it: validation may see
    each number itself, so each is a `JsonNumber` (its float made from its text, one Python call each, and
    `float()` takes up to half a microsecond for `2e-308`) and Pydantic decides as it did (review round 6, Vera
    H1: 2.06 to 2.85 at the cap). Such numbers are counted against their own budget (`bast._json._KEEP_MOST`):
    the worst body holds that many, and one more is refused (tests/test_exact_input.py). Measured about 0.1 to 0.2 on an
    arm64 host, against CEILING."""
    from decimal import Decimal
    from typing import Annotated

    from pydantic import BeforeValidator, create_model

    from bast.pipeline import _read_numbers  # pyright: ignore[reportPrivateUsage]

    types: dict[str, Any] = {
        "Decimal | int": Decimal | int,
        "Decimal | str": Decimal | str,
        "float | Decimal": float | Decimal,
        "Decimal, before-validator": Annotated[Decimal, BeforeValidator(_same)],
    }
    most: int = getattr(_json, "_KEEP_MOST", _json._EXACT_MOST - 3)  # pyright: ignore[reportPrivateUsage]
    worst, _ = _at_the_cap(number, number, most)
    listed: Any = list.__class_getitem__(types[shape])
    model = create_model("Kept", values=(listed, ...), pad=(str, ...))
    ordinary = create_model("Ordinary", t=(Any, ...), x=(Any, ...))
    nested = _body(MiB, CHUNK, b"1")

    def read() -> None:
        validated: Any = model.model_validate(_json.exact_input(model, _json.loads(worst, exact_fractions=True)))
        assert _read_numbers(validated) is None

    read()
    _assert_at_most(CEILING, read, lambda: ordinary.model_validate(_json.loads(nested)))


MIXED_CEILING: Final = 2.5
"""What the worst mixed body may cost against the costliest ordinary request, in place of `CEILING` (the owner's
decision, 17tnw2bwk1d): it costs up to about 2 times that request on some CPUs."""
MIXED_STEPS: Final = 2_900_000
"""The most Python steps the worst mixed body may take: 2,630,000 (`2e-308`) and 2,753,000 (`9e307`) measured, the same
on any CPU. Two more steps for each number (a line that makes a call) are over it with `9e307`; one is not."""
MIXED: Final = pytest.mark.parametrize("filler", [b"2e-308", b"9e307"], ids=["slow-parse", "9e307"])


def _mixed(filler: bytes) -> tuple[bytes, Callable[[], None]]:
    """The worst mixed body, and what reads it from its text to the input's length walk. The budget for numbers
    validation sees (`bast._json._KEEP_MOST`) sits inside the cap, not beside it: a `list[Decimal | int]` of that many
    `2e-308`s, and a `list[Decimal]` of `filler` for the rest of the cap (review round 6, Vera M1). Each `9e307` is a
    candidate for the float-range check too."""
    from decimal import Decimal

    from pydantic import create_model

    from bast.pipeline import _read_numbers  # pyright: ignore[reportPrivateUsage]

    most: int = _json._KEEP_MOST  # pyright: ignore[reportPrivateUsage]
    rest = _json._EXACT_MOST - 4 - most  # pyright: ignore[reportPrivateUsage]  # the object, two lists, `pad`'s none
    numbers = (
        b'{"values": [' + b",".join([b"2e-308"] * most) + b'], "other": [' + b",".join([filler] * rest) + b'], "pad": "'
    )
    worst = numbers + b"a" * (MiB - len(numbers) - 2) + b'"}'
    model = create_model("Mixed", values=(list[Decimal | int], ...), other=(list[Decimal], ...), pad=(str, ...))

    def read() -> None:
        validated: Any = model.model_validate(_json.exact_input(model, _json.loads(worst, exact_fractions=True)))
        assert _read_numbers(validated) is None

    read()  # what is imported or cached on a first read is not measured
    return worst, read


@MIXED
def test_the_worst_mixed_body_costs_a_bounded_multiple_of_the_costliest_ordinary_request(filler: bytes) -> None:
    """These bodies cost up to about 2 times an ordinary one on an AMD EPYC 7763, one of the CPUs CI is given (1.5 to
    2.0 measured there, 0.9 to 1.5 on the others): over `CEILING`, and accepted (the owner's decision, 17tnw2bwk1d).
    Reading them is mostly Python steps, and the ordinary request is mostly making small lists; that CPU is slower at
    the first and not at the second. So the ratio moves with the CPU as much as with the code, and this bound is only
    a backstop: the two tests below are what notice most slowdowns. What none of the three catches: more work in C,
    after the decode (making each `Decimal`, validation) while the whole stays under `MIXED_CEILING`, or in the decode
    while it stays under its own bound (up to about half as much again); and one more Python step for each number."""
    from pydantic import create_model

    _, read = _mixed(filler)
    ordinary = create_model("Ordinary", t=(Any, ...), x=(Any, ...))
    nested = _body(MiB, CHUNK, b"1")
    _assert_at_most(MIXED_CEILING, read, lambda: ordinary.model_validate(_json.loads(nested)))


@MIXED
def test_the_worst_mixed_body_takes_a_bounded_number_of_python_steps(filler: bytes) -> None:
    """Counted, so the same on any CPU: one more line that makes a call for each number, or twice the budget for
    numbers read in Python (`bast._json._KEEP_MOST`), fails here. One more step for each number does not, nor does a
    budget half as large again."""
    _, read = _mixed(filler)
    steps = _steps(read)
    assert 0 < steps <= MIXED_STEPS, f"{steps:,} Python steps, over {MIXED_STEPS:,}"


@pytest.mark.parametrize(("filler", "bound"), [(b"2e-308", 2.0), (b"9e307", 2.9)], ids=["slow-parse", "9e307"])
def test_the_worst_mixed_body_is_decoded_in_about_the_time_of_a_plain_decode(filler: bytes, bound: float) -> None:
    """Against the standard library's decode of the same text, which is the same kind of work, so the CPU mostly
    cancels out: 1.3 to 1.6 times with `2e-308`, and 1.8 to 2.3 with `9e307`, whose range is checked before the read.
    A body read exactly twice, which no Python step shows, costs twice that and fails here. The standard library's part
    alone done twice adds about 1, which `2e-308` is sure to catch and `9e307` may not."""
    worst, _ = _mixed(filler)
    _assert_at_most(
        bound,
        lambda: _json.loads(worst, exact_fractions=True),
        lambda: json.loads(worst.decode(), parse_float=_json.NumberText),
    )


def _one_by_one(_: list[Any]) -> bool:
    return False


@pytest.mark.parametrize(
    ("place", "slow"),
    [("_holders_only", _one_by_one), ("json", SimpleNamespace(loads=_number_by_number))],
    ids=["settled-one-by-one", "decoded-through-python"],
)
def test_the_mixed_step_count_sees_work_for_each_number(
    place: str, slow: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bound on steps would fail for numbers settled, or decoded, one by one in Python: each is put back here, with
    the filler that takes the fewer steps."""
    monkeypatch.setattr(_json, place, slow)
    _, read = _mixed(b"2e-308")
    assert _steps(read) > MIXED_STEPS
