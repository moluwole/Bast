"""What `bast._json.loads` costs when a body holds a number that may overflow, against what the same body
costs without it (Shadow, review rounds 2 and 3; the owner asked for the forced slow path to be fixed).

Ratios of best-of-N CPU times in one process, so the load on the host mostly cancels out. The CPU does not: a body is
mostly parsing or Python steps, and the costliest ordinary one is mostly making small lists and collecting them, so
the same code gives another ratio on another CPU. The bounds in time are what is promised, or wider. What the exact
read does is counted here with no clock, the same on any CPU: its Python steps (`_steps`), and the decodes of the text
and the passes over it (`_text_work`), and the calls that do work for each item in C (`_item_work`). The call counts
of the other reads are pinned in `tests/test_json.py`.

What no count here catches, and only the bounds in time may: the same calls getting slower inside C (a slower release
of pydantic_core, or of Python's decoder), and more work in C that is none of those counted: `in`, a slice, a `sorted`
or `join` of the numbers, what validation makes of each value.
"""

import gc
import json
import platform
import re
import sys
import threading
import time
import timeit
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import nullcontext
from functools import partial
from pathlib import Path
from types import MethodDescriptorType, SimpleNamespace
from typing import Any, Final, cast

import pytest

from bast import _json

MiB = 1 << 20
CEILING = 1.75
"""What no 1 MiB body tested here may cost, but the worst the cap admits (`WORST_CEILING`), against the costliest
ordinary 1 MiB body (10-deep chunks, untriggered): the owner's target is about 1.5 times (the coordinator's ruling,
review round 4), measured 1.3-1.45 at the worst; the rest is room for a loaded host. Known to be over it, and not
tested yet: plain integers sent to a `list[Decimal]` (17tnw2bwk5z)."""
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
    run()  # once each, untimed: the first decode of a process may miss the collection every later one pays for
    against()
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


def _processor(cpuinfo: str) -> str:
    """The processor's name, from Linux's `/proc/cpuinfo`; elsewhere, what Python knows of it."""
    named = re.search(r"^model name\s*: (.+)$", cpuinfo, re.MULTILINE)
    return named[1] if named else platform.processor() or platform.machine() or "unknown"


_CPUINFO: Final = Path("/proc/cpuinfo")
PROCESSOR: Final = _processor(_CPUINFO.read_text() if _CPUINFO.exists() else "")
"""Named in the report and in each failure: how the ratios move depends on it (17tnw2bv5vq)."""
_measured: dict[str, tuple[float, float]] = {}
"""Each test's ratio (the last measured) and its bound, for the report at the end (`_summary`)."""


def _summary(measured: dict[str, tuple[float, float]], processor: str) -> str:
    """The processor and the five ratios closest to their bounds, the closest first."""
    closest = sorted(measured.items(), key=lambda item: item[1][0] / item[1][1], reverse=True)[:5]
    lines = [f"JSON cost on {processor}, Python {platform.python_version()}: the ratios closest to their bounds"]
    lines += [f"  {ratio / bound:.0%} {ratio:.2f} of {bound} {test}" for test, (ratio, bound) in closest]
    return "\n".join(lines)


@pytest.fixture(scope="module", autouse=True)
def _show_summary(request: pytest.FixtureRequest) -> Iterator[None]:
    """`_summary` shown once the file has run, passing or not: CI's log then says which processor it was given."""
    yield
    _print_summary(request.config.pluginmanager)


def _print_summary(plugins: Any) -> None:
    terminal: Any
    capture: Any
    terminal, capture = plugins.getplugin("terminalreporter"), plugins.getplugin("capturemanager")
    if _measured and terminal is not None and capture is not None:  # no terminal in a parallel run's worker
        with capture.global_and_fixture_disabled():
            terminal.write_line("")
            terminal.write_line(_summary(_measured, PROCESSOR))


_record: list[Callable[[str, object], None]] = []
"""The running test's `record_property`, set by `_report_ratios`."""
_running: list[str] = []
"""The running test's name, set by `_report_ratios`."""


@pytest.fixture(autouse=True)
def _report_ratios(request: pytest.FixtureRequest, record_property: Callable[[str, object], None]) -> Iterator[None]:
    """Each measured ratio is kept for the test's report (`record_property`: a JUnit XML property) and printed
    (shown with `-rP` or `-rA`, and in a failing test's captured output, which is what CI shows)."""
    _record.append(record_property)
    _running.append(request.node.name)
    try:
        yield
    finally:
        _record.pop()
        _running.pop()


def _report(ratios: list[float], bound: float) -> str:
    line = f"cost ratio {', '.join(f'{r:.2f}' for r in ratios)} (bound {bound}, {PROCESSOR})"
    print(line)
    if _running:
        _measured[_running[-1]] = (ratios[-1], bound)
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


PAST_A_FLOAT_BETWEEN_STRINGS: Final = b'"' + b"a" * 143 + b'",1e300,'
"""Nearly as many numbers that may be past a float's range as are looked at one by one, each after a string: the
quotes before each are counted from the number before it, and from the start of the text would be quadratic."""
KEPT: Final = [
    b"12345678901234567.89,",
    TRIGGER + b",",
    ROW,
    b'"\\ud83d\\ude00", 1.5,',
    b'{"minor": "1", "amount": 0.25},',
]
"""What fills a 1 MiB body whose numbers the exact read keeps, beside the shapes of `INSIDE`."""


@pytest.mark.parametrize(
    "unit",
    [
        CHUNK,
        *KEPT,
        pytest.param(PAST_A_FLOAT_BETWEEN_STRINGS, id="past-a-float-between-strings"),
        b"1.5,",
        b"1,",
        b"1e300,",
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


INSIDE: Final = [
    b"[[[[[[[[[[0.5]]]]]]]]]],",
    b"[0.5],",
    b'{"amount": 0.25},',
    b"0.5,",
    b"[[0.5, 1, 2]],",
    b"[1,1,1,1,1,1,1,1,0.5],",  # values the count does not see: within 1 MiB, still cheap
    b'{"a":1,"b":2,"c":3,"d":4,"e":0.5},',
]


def _inside_the_cap(unit: bytes) -> bytes:
    """A 1 MiB body of as many of `unit` as `_EXACT_MOST` admits, padded with a string."""
    per_unit = unit.count(b"[") + unit.count(b"{") + unit.count(b".")
    count = min(_json._EXACT_MOST // per_unit - 2, (MiB - 20) // len(unit))  # pyright: ignore[reportPrivateUsage]
    filler = MiB - count * len(unit)
    return b'{"x": [' + unit * count + b'"' + b"a" * max(filler - 20, 0) + b'"]}'


@pytest.mark.parametrize("unit", INSIDE)
def test_the_costliest_body_read_exactly_is_within_the_bound(unit: bytes) -> None:
    """The bodies just inside `_EXACT_MOST` that the standard library reads, padded to 1 MiB with a string: 0.4 to 0.8
    on the slowest CPU measured. The work each takes is counted below (`EXACT`), whatever the CPU."""
    body, nested = _inside_the_cap(unit), _body(MiB, CHUNK, b"1")
    _json.loads(body, exact_fractions=True)
    _assert_at_most(CEILING, lambda: _json.loads(body, exact_fractions=True), lambda: _json.loads(nested))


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
"""The one of `STRINGS` that holds as many containers as `_EXACT_MOST` admits, with a string in each."""


@pytest.mark.parametrize("unit", STRINGS)
def test_a_body_of_strings_past_the_raw_count_costs_no_more_than_the_bound(unit: bytes) -> None:
    """Strings that look like decimals past the count on the raw text are counted again outside the strings (fix round
    3): a body that then needs no exact read is what `loads` reads, and one within the cap is read by the standard
    library, beside every string it holds. Held to the whole ceiling, which is what is promised of any body: these cost
    up to 0.97 on some of CI's x86 runners, so half of it failed on their true cost, by the runner CI was given
    (17tnw2bwh40, 17tnw2bv5vq). The work itself is counted below (`EXACT`), whatever the CPU."""
    body, nested = _body(MiB, unit, b"1.5"), _body(MiB, CHUNK, b"1")
    _json.loads(body, exact_fractions=True)
    _assert_at_most(CEILING, lambda: _json.loads(body, exact_fractions=True), lambda: _json.loads(nested))


MOST_STEPS: Final = 1000
"""The most Python steps a 1 MiB body may take: 58 to 166 measured, and more than 35,000 for one step a value."""


TOOLS: Final = (4, 3, 5, 2, 1, 0)
"""`sys.monitoring`'s ids in the order `_watch` tries them: no debugger, coverage or profiler takes the first two by
convention, and any other that is free will do."""


def _watch(run: Callable[[], object], events: tuple[int, ...], saw: Callable[..., None]) -> None:
    """Runs `run` with `saw` called at each of `events` (`sys.monitoring`). Only this thread's, and with the garbage
    collector off, so that no other thread and no finalizer of what other tests left is counted."""
    monitoring = sys.monitoring
    tool = next(free for free in TOOLS if monitoring.get_tool(free) is None)
    ours, collecting = threading.get_ident(), gc.isenabled()

    def seen(*args: object) -> None:
        if threading.get_ident() == ours:
            saw(*args)

    monitoring.use_tool_id(tool, "bast-json-cost")
    gc.disable()
    try:
        for event in events:
            monitoring.register_callback(tool, event, seen)
        monitoring.set_events(tool, sum(events))
        run()
    finally:
        monitoring.set_events(tool, 0)
        for event in events:
            monitoring.register_callback(tool, event, None)
        monitoring.free_tool_id(tool)
        if collecting:
            gc.enable()


COUNTED: Final = tuple(getattr(sys.monitoring.events, name) for name in ("PY_START", "LINE", "CALL", "JUMP"))
"""What `_steps` counts."""


def _steps(run: Callable[[], object]) -> int:
    """How many steps `run` takes in Python: each function started (one that C calls back is seen only there), line,
    call and jump (a comprehension's loop is a jump for each item, with no call). Counted, not timed: the same on any
    CPU, however loaded."""
    steps = 0

    def count(*_: object) -> None:
        nonlocal steps
        steps += 1

    _watch(run, COUNTED, count)
    return steps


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
    """The count of steps would fail for a step in Python for each string, object or number: each is put back here."""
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


def _reads(model: type[Any], text: bytes) -> Callable[[], Any]:
    """What reads `text` for `model`, from the text to the input's length walk: end to end, short of the action. Run
    once here, so that what is imported or cached on a first read is not measured."""
    from bast.pipeline import _read_numbers  # pyright: ignore[reportPrivateUsage]

    def read() -> Any:
        validated: Any = model.model_validate(_json.exact_input(model, _json.loads(text, exact_fractions=True)))
        assert _read_numbers(validated) is None
        return validated

    read()
    return read


def _decimals(first: bytes, number: bytes) -> Callable[[], Any]:
    """Reads the worst body the cap admits for a `list[Decimal]`."""
    from decimal import Decimal

    from pydantic import create_model

    model = create_model("Decimals", values=(list[Decimal], ...), pad=(str, ...))
    return _reads(model, _at_the_cap(first, number)[0])


def _floats(first: bytes, number: bytes, target: str) -> Callable[[], Any]:
    """Reads the worst body the cap admits for a `list[float]` or a `list[Any]` beside a `Decimal`."""
    from decimal import Decimal

    from pydantic import create_model

    values: Any = list[float] if target == "float" else list[Any]
    model = create_model("Floats", values=(values, ...), pad=(str, ...), amount=(Decimal, Decimal(0)))
    read = _reads(model, _at_the_cap(first, number)[0])
    assert type(read().values[-1]) is float
    return read


WORST_CEILING: Final = 2.5
"""What the worst bodies the cap admits may cost against the costliest ordinary request when timed, in place of
`CEILING`: a backstop (the owner's decisions, 17tnw2bwk1d and 17tnw2bv5vq). The mixed ones cost up to about 2 times
that request on some CPUs, the others up to 1.67; the counts are what notice a slowdown."""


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
    validated as `Any`). About 0.4 to 0.6 on an arm64 host, and up to 1.67 on an AMD EPYC 7763: under the 1.75 promised
    of any body, but too near it to be timed against it on every CPU, so the bound here is the backstop
    `WORST_CEILING`, and the steps and the work on the text are counted below (17tnw2bv5vq). Against the costliest
    request of only the same size (half a MiB) it is about 1 on an arm64 host, reported here and not bounded."""
    from pydantic import create_model

    _, before_pad = _at_the_cap(first, number)
    nested = _body(MiB, CHUNK, b"1")
    half = _body(before_pad, CHUNK, b"1")
    ordinary = create_model("Ordinary", t=(Any, ...), x=(Any, ...))
    read = _decimals(first, number)
    same_size = _ratio(read, lambda: ordinary.model_validate(_json.loads(half)))
    print(f"against the costliest request of the same size: {same_size:.2f}")
    _assert_at_most(WORST_CEILING, read, lambda: ordinary.model_validate(_json.loads(nested)))


FLOATS: Final = pytest.mark.parametrize(
    ("first", "number"), [(b"2e-308", b"2e-308"), (b"1e300", b"2e-308")], ids=["slow", "after-1e300"]
)


@pytest.mark.parametrize("target", ["float", "Any"])
@FLOATS
def test_numbers_read_exactly_for_a_float_cost_no_more_than_the_bound(first: bytes, number: bytes, target: str) -> None:
    """The worst body for a float target beside a `Decimal` (so read exactly): a `list[float]`, or a `list[Any]`,
    fed as many `2e-308`s as the cap admits. Each is made a float once, all at once in Rust (`bast._json._Floats`),
    where `float()` takes up to half a microsecond for each (review round 5: 1.23 to 1.37 before). Measured about
    0.3 on an arm64 host, the standard library's decode most of it, which the exact read pays for any body (main's
    plain read of the same body, by pydantic_core alone, is about 0.05: it reads no number's text), and up to 0.82 on
    an AMD EPYC 7763. The steps are counted below, whatever the CPU."""
    from pydantic import create_model

    ordinary = create_model("Ordinary", t=(Any, ...), x=(Any, ...))
    nested = _body(MiB, CHUNK, b"1")
    _assert_at_most(CEILING, _floats(first, number, target), lambda: ordinary.model_validate(_json.loads(nested)))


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
    _assert_at_most(CEILING, _reads(model, worst), lambda: ordinary.model_validate(_json.loads(nested)))


MIXED_STEPS: Final = 2_900_000
"""The most Python steps the worst mixed body may take: 2,630,000 (`2e-308`) and 2,753,000 (`9e307`) measured, the same
on any CPU. Two more steps for each number (a line that makes a call) are over it with `9e307`; one is not."""
MIXED: Final = pytest.mark.parametrize("filler", [b"2e-308", b"9e307"], ids=["slow-parse", "9e307"])


def _mixed(filler: bytes) -> tuple[bytes, Callable[[], Any]]:
    """The worst mixed body, and what reads it from its text to the input's length walk. The budget for numbers
    validation sees (`bast._json._KEEP_MOST`) sits inside the cap, not beside it: a `list[Decimal | int]` of that many
    `2e-308`s, and a `list[Decimal]` of `filler` for the rest of the cap (review round 6, Vera M1). Each `9e307` is a
    candidate for the float-range check too."""
    from decimal import Decimal

    from pydantic import create_model

    most: int = _json._KEEP_MOST  # pyright: ignore[reportPrivateUsage]
    rest = _json._EXACT_MOST - 4 - most  # pyright: ignore[reportPrivateUsage]  # the object, two lists, `pad`'s none
    numbers = (
        b'{"values": [' + b",".join([b"2e-308"] * most) + b'], "other": [' + b",".join([filler] * rest) + b'], "pad": "'
    )
    worst = numbers + b"a" * (MiB - len(numbers) - 2) + b'"}'
    model = create_model("Mixed", values=(list[Decimal | int], ...), other=(list[Decimal], ...), pad=(str, ...))
    return worst, _reads(model, worst)


@MIXED
def test_the_worst_mixed_body_costs_a_bounded_multiple_of_the_costliest_ordinary_request(filler: bytes) -> None:
    """These bodies cost up to about 2 times an ordinary one on an AMD EPYC 7763, one of the CPUs CI is given (1.5 to
    2.0 measured there, 0.9 to 1.5 on the others): over `CEILING`, and accepted (the owner's decision, 17tnw2bwk1d).
    Reading them is mostly Python steps, and the ordinary request is mostly making small lists; that CPU is slower at
    the first and not at the second. So the ratio moves with the CPU as much as with the code, and this bound is only
    a backstop: the steps and the work on the text, counted below, are what notice most slowdowns. What none of them
    catches: the same calls taking longer in C (a slower release of pydantic_core or of Python's decoder), or more work
    in C after the decode (making each `Decimal`, validation), while the whole stays under `WORST_CEILING`; and one more
    Python step for each number."""
    from pydantic import create_model

    _, read = _mixed(filler)
    ordinary = create_model("Ordinary", t=(Any, ...), x=(Any, ...))
    nested = _body(MiB, CHUNK, b"1")
    _assert_at_most(WORST_CEILING, read, lambda: ordinary.model_validate(_json.loads(nested)))


@MIXED
def test_the_worst_mixed_body_takes_a_bounded_number_of_python_steps(filler: bytes) -> None:
    """Counted, so the same on any CPU: one more line that makes a call for each number, or twice the budget for
    numbers read in Python (`bast._json._KEEP_MOST`), fails here. One more step for each number does not, nor does a
    budget half as large again."""
    _, read = _mixed(filler)
    steps = _steps(read)
    assert 0 < steps <= MIXED_STEPS, f"{steps:,} Python steps, over {MIXED_STEPS:,}"


def _one_by_one(_: list[Any]) -> bool:
    return False


SLOW_STEPS: Final = pytest.mark.parametrize(
    ("place", "slow"),
    [("_holders_only", _one_by_one), ("json", SimpleNamespace(loads=_number_by_number))],
    ids=["settled-one-by-one", "decoded-through-python"],
)


@SLOW_STEPS
def test_the_mixed_step_count_sees_work_for_each_number(
    place: str, slow: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bound on steps would fail for numbers settled, or decoded, one by one in Python: each is put back here, with
    the filler that takes the fewer steps."""
    monkeypatch.setattr(_json, place, slow)
    _, read = _mixed(b"2e-308")
    assert _steps(read) > MIXED_STEPS


NUMBERS: Final = _json._EXACT_MOST - 3  # pyright: ignore[reportPrivateUsage]  # as many as `_at_the_cap` puts in a body
STEPS_A_NUMBER: Final = {"fraction": 14, "exponent": 19}
"""Python steps for each number of the worst body the cap admits, as measured; 18 for the other forms."""
FLOAT_STEPS_A_NUMBER: Final = 6


@pytest.mark.parametrize(("first", "number", "form"), [(*w, i) for w, i in zip(WORST, WORST_IDS, strict=True)])
def test_the_worst_body_the_cap_admits_takes_a_bounded_number_of_python_steps(
    first: bytes, number: bytes, form: str
) -> None:
    """Counted, so the same on any CPU: one more step for each number fails here."""
    steps, most = _steps(_decimals(first, number)), (STEPS_A_NUMBER.get(form, 18) + 1) * NUMBERS
    assert 0 < steps <= most, f"{steps:,} Python steps, over {most:,}"


@pytest.mark.parametrize("target", ["float", "Any"])
@FLOATS
def test_numbers_read_exactly_for_a_float_take_a_bounded_number_of_python_steps(
    first: bytes, number: bytes, target: str
) -> None:
    """Counted, so the same on any CPU: one more step for each number fails here."""
    steps, most = _steps(_floats(first, number, target)), (FLOAT_STEPS_A_NUMBER + 1) * NUMBERS
    assert 0 < steps <= most, f"{steps:,} Python steps, over {most:,}"


@SLOW_STEPS
def test_the_step_counts_at_the_cap_see_work_for_each_number(
    place: str, slow: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The two bounds above would fail for numbers settled, or decoded, one by one in Python: each is put back here."""
    monkeypatch.setattr(_json, place, slow)
    assert _steps(_decimals(b"0.5", b"0.5")) > (STEPS_A_NUMBER["fraction"] + 1) * NUMBERS
    assert _steps(_floats(b"2e-308", b"2e-308", "float")) > (FLOAT_STEPS_A_NUMBER + 1) * NUMBERS


_DECODER: Final[Any] = json.JSONDecoder()
_SCANNER: Final = cast("type[Any]", type(_DECODER.scan_once))


def _text_work(run: Callable[[], object], size: int) -> tuple[int, float]:
    """How many times `run` decodes JSON (each start of the standard library's scanner in C, and each call of
    pydantic_core's `from_json` or `validate_json`), and how many passes it makes over a text of `size`: the lengths of
    the `bytes` and `str` whose methods it calls from Python (`count`, `translate`, `split`...), added up. Counted, not
    timed: the same on any CPU. It does not see how long a call takes in C, nor a text given to a call beside its first
    argument (what `join` joins, what a pattern searches)."""
    decodes = read = 0

    def call(_code: object, _offset: int, called: object, first: object) -> None:
        nonlocal decodes, read
        if isinstance(called, _SCANNER) or getattr(called, "__name__", "") in ("from_json", "validate_json"):
            decodes += 1
            return
        # `text.count(x)` calls the type's method on `text`; `count = text.count; count(x)`, a method that holds it.
        text = first if isinstance(called, MethodDescriptorType) else getattr(called, "__self__", None)
        if isinstance(text, bytes | bytearray | str):
            read += len(text)

    _watch(run, (sys.monitoring.events.CALL,), call)
    return decodes, read / size


def _item_work(run: Callable[[], object]) -> Counter[str]:
    """The calls with which `run` does work for each item, or each match, in C, where no step is seen: each `map` and
    `filter`, by what it calls, and each method of a compiled pattern (`re.findall` and the like call one)."""
    made: Counter[str] = Counter()

    def call(_code: object, _offset: int, called: object, first: object) -> None:
        if called is map or called is filter:
            made[f"{cast(type, called).__name__} {getattr(first, '__name__', first)}"] += 1
        elif isinstance(first, re.Pattern) or isinstance(getattr(called, "__self__", None), re.Pattern):
            made[f"pattern {getattr(called, '__name__', called)}"] += 1

    _watch(run, (sys.monitoring.events.CALL,), call)
    return made


def _capped(first: bytes, number: bytes) -> bytes:
    return _at_the_cap(first, number)[0]


EXACT: Final[dict[str, Callable[[], bytes]]] = {
    **{f"string {unit.decode()}": partial(_body, MiB, unit, b"1.5") for unit in STRINGS},
    **{f"inside {unit.decode()}": partial(_inside_the_cap, unit) for unit in INSIDE},
    **{f"cap {i}": partial(_capped, *w) for w, i in zip(WORST, WORST_IDS, strict=True)},
    **{f"kept {unit.decode()}": partial(_body, MiB, unit, b"1") for unit in KEPT},
    "mixed slow-parse": lambda: _mixed(b"2e-308")[0],
    "mixed 9e307": lambda: _mixed(b"9e307")[0],
    "only strings": lambda: _body(MiB, b'"1.10",', b"1"),
}
"""The texts whose work is counted, by name: those of `STRINGS`, `INSIDE` and `KEPT`, the worst the cap admits, the
worst mixed ones, and one past the raw count whose decimals are all strings, which is what `loads` reads
(pydantic_core's decoder). `PAST_A_FLOAT_BETWEEN_STRINGS` is timed only: its numbers are looked at one by one, a count
of quotes each."""
DECODES: Final = {"mixed 9e307": 2, 'kept "\\ud83d\\ude00", 1.5,': 2}
"""The decodes of a text that takes more than one. Of the first, the numbers that may be past a float's range, too many
to check one by one, are read once more as a list of floats; an escaped surrogate pair sends the second to
both decoders."""
PASSES: Final = {
    'string "1.10",': 11.4,
    'string ["0.5"],': 13.9,
    'string {"a": "0.5"},': 14.1,
    'string "0.5", 0.5,': 13.2,
    'string "[[[[1.5",': 12.1,
    'string ["",""],': 10.5,
    'string {"":""},': 10.5,
    "inside [[[[[[[[[[0.5]]]]]]]]]],": 10.3,
    "inside [0.5],": 10.4,
    'inside {"amount": 0.25},': 10.5,
    "inside [[0.5, 1, 2]],": 10.6,
    "inside [1,1,1,1,1,1,1,1,0.5],": 11.0,
    'inside {"a":1,"b":2,"c":3,"d":4,"e":0.5},': 10.6,
    "cap near-limit-after-1e300": 18.0,
    "cap slow-parse-after-1e300": 18.0,
    "kept -10000000000000000000,": 17.0,
    f"kept {ROW.decode()}": 10.5,
    'kept {"minor": "1", "amount": 0.25},': 10.4,
    'kept "\\ud83d\\ude00", 1.5,': 8.0,
    "mixed 9e307": 17.3,
    "only strings": 7.9,
}
"""The passes over each text, as measured (the same on 3.12 and 3.14); 9 for the others."""
MORE_PASSES: Final = 1.5
"""What a text may take beyond its `PASSES`: one more scan, not two."""
STEPS: Final = {"kept -10000000000000000000,": 260_000}
"""The most Python steps of a text whose numbers are checked one by one: integers past 64 bits (238,431 measured, and
50,000 more for one more step each). `MOST_STEPS` for the others."""


ITEM_WORK: Final = Counter({"pattern match": 2, "map sub": 1, "map ge": 1})
"""The most of each such call (`_item_work`) that the read of a text makes."""
WHOLE_ITEM_WORK: Final = ITEM_WORK + Counter({"map type": 1, "map Decimal": 1})
"""The same for the whole read, which makes each `Decimal`."""


def _most_passes(name: str) -> float:
    return PASSES.get(name, 9.0) + MORE_PASSES


@pytest.mark.parametrize("name", EXACT)
def test_a_text_read_exactly_takes_a_bounded_number_of_python_steps(name: str) -> None:
    """Every string and value of the text is handled in C, but for integers past 64 bits (`STEPS`): Python takes the
    same few steps however many there are. It does not see the work in C: the test below counts that."""
    text = EXACT[name]()
    _json.loads(text, exact_fractions=True)  # what is imported or cached on a first read is not counted
    assert 0 < _steps(lambda: _json.loads(text, exact_fractions=True)) < STEPS.get(name, MOST_STEPS)


@pytest.mark.parametrize("name", EXACT)
def test_a_text_read_exactly_is_decoded_once_and_scanned_a_few_times(name: str) -> None:
    """The work in C, counted (`_text_work`, `_item_work`), so the same on any CPU: a second decode of the text, two
    more scans of it, or a `map` or pattern search beyond `ITEM_WORK` fail here. It took the place of the decode's
    time against the standard library's (17tnw2bv5vq): the scans are no part of that decode, so that ratio moved with
    the CPU too."""
    text = EXACT[name]()
    _json.loads(text, exact_fractions=True)  # what is imported or cached on a first read is not counted
    work = _item_work(lambda: _json.loads(text, exact_fractions=True))
    assert work <= ITEM_WORK, f"more work for each item in C: {work - ITEM_WORK}"
    decodes, passes = _text_work(lambda: _json.loads(text, exact_fractions=True), len(text))
    assert decodes == DECODES.get(name, 1), f"decoded {decodes} times, not {DECODES.get(name, 1)}"
    assert 1 <= passes <= _most_passes(name), f"{passes:.2f} passes over the text, over {_most_passes(name)}"


@pytest.mark.parametrize(("first", "number"), WORST, ids=WORST_IDS)
def test_numbers_read_for_a_decimal_are_decoded_once(first: bytes, number: bytes) -> None:
    """The whole read, from the text to the input's length walk, with each `Decimal` made once."""
    read = _decimals(first, number)
    assert _text_work(read, MiB)[0] == 1
    assert _item_work(read) <= WHOLE_ITEM_WORK


@pytest.mark.parametrize("target", ["float", "Any"])
@FLOATS
def test_numbers_read_exactly_for_a_float_are_made_floats_at_once(first: bytes, number: bytes, target: str) -> None:
    """The whole read: the text's decode, and one of its numbers as a list of floats, in Rust (`_json._Floats.made`).
    No decode there means a float made one by one, the slow path of review round 5 (Vera H1)."""
    read = _floats(first, number, target)
    assert _text_work(read, MiB)[0] == 2
    assert _item_work(read) <= WHOLE_ITEM_WORK


def _floats_one_by_one(numbers: Any) -> None:
    made = list(map(float, numbers.texts))
    for container, _ in numbers.places:
        container[:] = made


def _floats_twice(numbers: Any) -> None:
    _json._FLOATS.validate_json(b"[1.5]")  # pyright: ignore[reportPrivateUsage]
    _json._FLOATS.validate_json(b"[1.5]")  # pyright: ignore[reportPrivateUsage]
    _floats_one_by_one(numbers)


@pytest.mark.parametrize(("slow", "decodes"), [(_floats_one_by_one, 1), (_floats_twice, 3)])
def test_the_decodes_of_a_whole_read_see_floats_made_another_way(
    slow: object, decodes: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The count above would fail for floats made one by one in C (`map`), which takes no Python step for each, or made
    twice: each is put back here."""
    monkeypatch.setattr(_json._Floats, "made", slow)  # pyright: ignore[reportPrivateUsage]
    assert _text_work(_floats(b"2e-308", b"2e-308", "float"), MiB)[0] == decodes


def _decoded_twice(text: str, **options: Any) -> object:
    json.loads(text, **options)
    return json.loads(text, **options)


def _core_decoded_twice(text: bytes, **options: Any) -> object:
    from pydantic_core import from_json

    from_json(text, **options)
    return from_json(text, **options)


@pytest.mark.parametrize(
    ("name", "place", "slow"),
    [
        ("mixed slow-parse", "json", SimpleNamespace(loads=_decoded_twice)),
        ('string {"":""},', "json", SimpleNamespace(loads=_decoded_twice)),
        ("inside [0.5],", "json", SimpleNamespace(loads=_decoded_twice)),
        ("only strings", "from_json", _core_decoded_twice),
    ],
)
def test_the_work_on_the_text_sees_a_second_decode(
    name: str, place: str, slow: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The count above would fail for a text decoded twice, by either decoder: each is put back here."""
    text = EXACT[name]()
    decodes, _ = _text_work(lambda: _json.loads(text, exact_fractions=True), len(text))
    monkeypatch.setattr(_json, place, slow)
    twice, _ = _text_work(lambda: _json.loads(text, exact_fractions=True), len(text))
    assert (decodes, twice) == (1, 2)


def _checked_first(text: bytes) -> object:
    return list(map(float, re.findall(rb"[-\d.eE+]+", text)))


def _found_first(text: bytes) -> object:
    return re.compile(rb"\d+").sub(b"", text)


def _scanned_by_map(text: bytes) -> object:
    return sum(map(text.count, [b"0"] * 64))


def _filtered(text: bytes) -> object:
    return list(filter(b"5".__eq__, text.split(b",")))


_A_DIGIT: Final = re.compile(rb"\d").match


def _matched_by_a_kept_method(text: bytes) -> object:
    return [_A_DIGIT(text), _A_DIGIT(text, 1), _A_DIGIT(text, 2)]


@pytest.mark.parametrize(
    "more", [_checked_first, _found_first, _scanned_by_map, _filtered, _matched_by_a_kept_method]
)
def test_the_work_for_each_item_is_seen_when_it_is_done_in_c(
    more: Callable[[bytes], object], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bound on such calls would fail for a check of each number before the read, by `map` or by a pattern, and for
    scans made by `map`, none of which takes a Python step for each: each is put back here."""
    text = EXACT["inside [0.5],"]()
    numbers = _json._numbers  # pyright: ignore[reportPrivateUsage]

    def more_first(zeroed: bytes, fractions: int, past_64_bits: bool) -> int:
        more(text)
        return numbers(zeroed, fractions, past_64_bits)

    monkeypatch.setattr(_json, "_numbers", more_first)
    assert not _item_work(lambda: _json.loads(text, exact_fractions=True)) <= ITEM_WORK


def test_the_work_on_the_text_sees_a_method_however_it_is_called() -> None:
    text = b"0.5" * 10
    count = text.count
    assert _text_work(lambda: text.count(b"5"), len(text)) == (0, 1)
    assert _text_work(lambda: count(b"5"), len(text)) == (0, 1)


def test_the_work_on_the_text_sees_more_scans_of_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """The bound on passes would fail for two more scans of any text: `PASSES` is what each takes, and not more."""
    text = EXACT["inside [0.5],"]()
    numbers = _json._numbers  # pyright: ignore[reportPrivateUsage]

    def scanned_twice_more(zeroed: bytes, fractions: int, past_64_bits: bool) -> int:
        assert text.count(b"0") + text.count(b"5")
        return numbers(zeroed, fractions, past_64_bits)

    monkeypatch.setattr(_json, "_numbers", scanned_twice_more)
    assert _text_work(lambda: _json.loads(text, exact_fractions=True), len(text))[1] > _most_passes("inside [0.5],")


def test_the_processor_is_read_from_what_linux_says_of_it() -> None:
    assert _processor("processor\t: 0\nmodel name\t: AMD EPYC 7763 64-Core Processor\nflags: x\n") == (
        "AMD EPYC 7763 64-Core Processor"
    )
    assert _processor("") == (platform.processor() or platform.machine() or "unknown")


def test_the_summary_names_the_processor_and_the_ratios_closest_to_their_bounds() -> None:
    measured = {f"test_{i}": (i / 10, 1.0) for i in range(1, 8)} | {"test_far": (1.5, 10.0)}
    first, *rest = _summary(measured, "AMD EPYC 7763").splitlines()
    assert "AMD EPYC 7763" in first and platform.python_version() in first
    assert [line.split()[-1] for line in rest] == ["test_7", "test_6", "test_5", "test_4", "test_3"]
    assert rest[0].split()[:4] == ["70%", "0.70", "of", "1.0"]


def test_a_ratio_over_its_bound_fails_and_names_the_processor(monkeypatch: pytest.MonkeyPatch) -> None:
    ratios = iter([1.2, 1.1, 1.3])

    def ratio(_run: object, _against: object) -> float:
        return next(ratios)

    monkeypatch.setitem(globals(), "_ratio", ratio)
    monkeypatch.setitem(globals(), "PROCESSOR", "AMD EPYC 7763")
    monkeypatch.setitem(globals(), "_measured", {})
    with pytest.raises(pytest.fail.Exception, match=r"1\.20, 1\.10, 1\.30.*AMD EPYC 7763"):
        _assert_at_most(1.0, lambda: None, lambda: None)
    assert _measured == {"test_a_ratio_over_its_bound_fails_and_names_the_processor": (1.3, 1.0)}


def test_the_summary_is_printed_where_there_is_a_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(globals(), "_measured", {"test_one": (0.5, 1.0)})
    lines: list[str] = []
    plugins: dict[str, Any] = {
        "terminalreporter": SimpleNamespace(write_line=lines.append),
        "capturemanager": SimpleNamespace(global_and_fixture_disabled=nullcontext),
    }
    _print_summary(SimpleNamespace(getplugin=plugins.get))
    assert PROCESSOR in "".join(lines) and "test_one" in "".join(lines)
    lines.clear()
    plugins.clear()  # a parallel run's worker
    _print_summary(SimpleNamespace(getplugin=plugins.get))
    assert lines == []


def _fails() -> None:
    raise RuntimeError("the read failed")


@pytest.mark.parametrize("collecting", [True, False])
def test_counting_leaves_no_tool_behind_when_the_read_fails(collecting: bool) -> None:
    """The id is free again, with no callback on it, and the garbage collector is as it was."""
    monitoring, was = sys.monitoring, gc.isenabled()
    before = [monitoring.get_tool(tool) for tool in range(6)]
    (gc.enable if collecting else gc.disable)()
    counts: list[Callable[[Callable[[], object]], object]] = [_steps, partial(_text_work, size=1)]
    try:
        for count in counts:
            with pytest.raises(RuntimeError, match="the read failed"):
                count(_fails)
            assert [monitoring.get_tool(tool) for tool in range(6)] == before
            assert gc.isenabled() is collecting
            tool = next(free for free in TOOLS if before[free] is None)
            monitoring.use_tool_id(tool, "another")
            try:
                assert monitoring.get_events(tool) == 0
                assert [monitoring.register_callback(tool, event, None) for event in COUNTED] == [None] * len(COUNTED)
            finally:
                monitoring.free_tool_id(tool)
    finally:
        (gc.enable if was else gc.disable)()


def test_counting_beside_another_tool_takes_an_id_that_is_free() -> None:
    """A debugger, coverage or a profiler may hold any id: theirs is left alone."""
    monitoring = sys.monitoring
    held = [tool for tool in TOOLS if monitoring.get_tool(tool) is None][:-1]  # all but the last it tries
    for tool in held:
        monitoring.use_tool_id(tool, "another")
    try:
        assert _steps(lambda: len("a")) > 0
        assert all(monitoring.get_tool(tool) == "another" for tool in held)
    finally:
        for tool in held:
            monitoring.free_tool_id(tool)


def test_counting_sees_this_thread_only_with_the_collector_off() -> None:
    seen: list[str] = []

    def elsewhere() -> None:
        pass

    def here() -> None:
        assert not gc.isenabled()
        other = threading.Thread(target=elsewhere)
        other.start()
        other.join()

    def started(code: Any, _offset: int) -> None:
        seen.append(code.co_name)

    _watch(here, (sys.monitoring.events.PY_START,), started)
    assert "here" in seen and "elsewhere" not in seen
