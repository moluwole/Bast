"""TEMPORARY (17tnw2bwk1d): the processor and the raw times behind the JSON cost ratios. Removed before review."""

import gc
import json
import os
import platform
import re
import time
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from pydantic import create_model

from bast import _json
from bast.pipeline import _read_numbers

pytestmark = pytest.mark.serial
MiB = 1 << 20
CHUNK = b"[" * 10 + b"0" + b"]" * 10 + b","
DONE: list[int] = []


def cpu() -> str:
    path = Path("/proc/cpuinfo")
    text = path.read_text() if path.exists() else ""
    found = re.search(r"model name\s*: (.*)", text)
    clock = re.search(r"cpu MHz\s*: (.*)", text)
    caches = []
    for index in sorted(Path("/sys/devices/system/cpu/cpu0/cache").glob("index*")):
        caches.append(f"L{(index / 'level').read_text().strip()}={(index / 'size').read_text().strip()}")
    return f"{found[1] if found else platform.machine()} | {clock[1] if clock else '?'} MHz | {' '.join(caches)} | n={os.cpu_count()}"


def body(unit: bytes) -> bytes:
    head, tail = b'{"t": 1, "x": [', b"0]}"
    return head + unit * ((MiB - len(head) - len(tail)) // len(unit)) + tail


def mixed(filler: bytes, most: int) -> bytes:
    rest = _json._EXACT_MOST - 4 - most
    numbers = b'{"values": [' + b",".join([b"2e-308"] * most) + b'], "other": [' + b",".join([filler] * rest) + b'], "pad": "'
    return numbers + b"a" * (MiB - len(numbers) - 2) + b'"}'


def cases() -> dict[str, Callable[[], Any]]:
    mix = create_model("Mixed", values=(list[Decimal | int], ...), other=(list[Decimal], ...), pad=(str, ...))
    ordinary = create_model("Ordinary", t=(Any, ...), x=(Any, ...))
    decimals = create_model("Decimals", t=(Any, ...), x=(list[Decimal], ...))
    nested = body(CHUNK)
    ints, strings = body(b"1,"), body(b'"0.5",').replace(b"0]}", b'"0"]}')
    out: dict[str, Callable[[], Any]] = {
        "base": lambda: ordinary.model_validate(_json.loads(nested)),
        "base.decode": lambda: _json.loads(nested),
        "base.stdlib": lambda: json.loads(nested),
        "ord.int->Decimal": lambda: decimals.model_validate(_json.loads(ints)),
        "ord.str->Decimal": lambda: decimals.model_validate(_json.loads(strings)),
        "pyloop": lambda: [i for i in range(1_000_000) if i & 1],
    }
    for name, filler in (("9e307", b"9e307"), ("slow", b"2e-308")):
        text = mixed(filler, _json._KEEP_MOST)

        def whole(text: bytes = text) -> None:
            assert _read_numbers(mix.model_validate(_json.exact_input(mix, _json.loads(text, exact_fractions=True)))) is None

        def twice(text: bytes = text) -> None:
            _json.loads(text, exact_fractions=True)
            whole(text)

        def one_by_one(text: bytes = text) -> None:
            real = _json._holders_only
            _json._holders_only = lambda items: False
            try:
                whole(text)
            finally:
                _json._holders_only = real

        def floats_too(text: bytes = text) -> None:
            def through(number: str) -> _json.NumberText:
                float(number)
                return _json.NumberText(number)

            json.loads(text, parse_float=through)
            whole(text)

        def reference(text: bytes = text) -> None:
            value = json.loads(text.decode(), parse_float=_json.NumberText)
            mix.model_validate({"values": list(map(Decimal, value["values"])), "other": list(map(Decimal, value["other"])), "pad": value["pad"]})

        big = mixed(filler, 1 << 15)

        def kept_32768(text: bytes = big) -> None:
            real = _json._KEEP_MOST
            _json._KEEP_MOST = 1 << 15
            try:
                whole(text)
            finally:
                _json._KEEP_MOST = real

        out |= {
            name: whole,
            f"{name}.decode": lambda text=text: _json.loads(text, exact_fractions=True),
            f"{name}.stdlib": lambda text=text: json.loads(text.decode(), parse_float=_json.NumberText),
            f"{name}.settle": lambda text=text: _json.exact_input(mix, _json.loads(text, exact_fractions=True)),
            f"{name}.reference": reference,
            f"{name}+BAD.decoded-twice": twice,
            f"{name}+BAD.one-by-one": one_by_one,
            f"{name}+BAD.python-float": floats_too,
            f"{name}+BAD.keep-32768": kept_32768,
        }
    return out


def test_probe_reports(capfd: pytest.CaptureFixture[str]) -> None:
    probe(capfd)


@pytest.mark.parametrize("shard", range(8))
def test_probe_reports_in_each_shard(shard: int, capfd: pytest.CaptureFixture[str]) -> None:
    probe(capfd)


COUNT = 131068  # fixed, not from the caps: a raised cap must show


def yardstick() -> Callable[[], Any]:
    """The same kinds of work, a fixed amount: the standard library's decode, a Decimal each, validation, a Python loop."""
    model = create_model("Yard", x=(list[Decimal], ...))
    text = '{"x": [' + ",".join(["9e307"] * COUNT) + "]}"

    def run() -> None:
        value = json.loads(text, parse_float=_json.NumberText)
        validated: Any = model.model_validate({"x": list(map(Decimal, value["x"]))})
        long = 0
        for _ in range(4):
            for item in validated.x:
                if item is None:
                    long += 1
        assert not long

    return run


def probe(capfd: pytest.CaptureFixture[str]) -> None:
    if DONE:
        return
    DONE.append(1)
    from tests.test_json_cost import WORST, WORST_IDS, _at_the_cap, _ratio, _steps

    runs, yard, lines = cases(), yardstick(), []
    decimals = create_model("Decimals", values=(list[Decimal], ...), pad=(str, ...))
    ints = create_model("Ints", t=(Any, ...), x=(list[Decimal], ...))
    plain = body(b"1,")
    runs["ints-full-path"] = lambda: _read_numbers(
        ints.model_validate(_json.exact_input(ints, _json.loads(plain, exact_fractions=True)))
    )
    for (first, number), name in zip(WORST, WORST_IDS, strict=True):
        text, _ = _at_the_cap(first, number)
        runs[f"worst-{name}"] = lambda text=text: _read_numbers(
            decimals.model_validate(_json.exact_input(decimals, _json.loads(text, exact_fractions=True)))
        )
    for name, run in runs.items():
        if name.startswith("worst-") or name in ("9e307", "slow", "ints-full-path"):
            run()
            lines.append(f"PROBE old {name:32} x{_ratio(run, runs['base']):.2f}  steps {_steps(run):,}")
        if name.startswith(("9e307", "slow")) and (name in ("9e307", "slow") or "BAD" in name):
            lines.append(f"PROBE new {name:32} x{_ratio(run, yard):.2f}  steps {_steps(run):,}")
    with capfd.disabled():
        print(f"\nPROBE cpu {platform.python_version()} | {cpu()}")
        print("\n".join(lines))
