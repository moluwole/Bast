"""TEMPORARY (17tnw2bv5vq), removed before review: runs the JSON cost file in every test job on uv's own 3.12 and 3.14,
unmodified and with each slowdown planted in the product, and prints what it measured with the processor."""

import os
import re
import subprocess
from pathlib import Path
from xml.etree import ElementTree

import pytest

PLANT = '''
import json, os
from types import SimpleNamespace
from bast import _json
plant = os.environ["PLANT"]
if plant == "decoded-twice":
    core = _json.from_json
    _json.json = SimpleNamespace(loads=lambda t, **k: (json.loads(t, **k), json.loads(t, **k))[1])
    _json.from_json = lambda t, **k: (core(t, **k), core(t, **k))[1]
if plant == "settled-one-by-one":
    _json._holders_only = lambda _: False
if plant == "decoded-through-python":
    _json.json = SimpleNamespace(loads=lambda t, **k: json.loads(t, parse_float=lambda n: _json.NumberText(n)))
'''
PLANTS = ("decoded-twice", "settled-one-by-one", "decoded-through-python")
COUNTED = "bounded_number_of or no_python_step or decoded_once"
ROOT = Path(__file__).resolve().parents[1]
ONLY = os.environ.get("PROBE_ONLY", "")  # to try the probe itself on a few tests
_done: list[bool] = []


def _run(python: str, tmp_path: Path, *args: str, plant: str = "") -> str:
    (tmp_path / "zz_plant.py").write_text(PLANT)
    env = {**os.environ, "PYTHONPATH": str(tmp_path), "PLANT": plant, "UV_PYTHON_PREFERENCE": "only-managed"}
    command = ["uv", "run", "--isolated", "--locked", "--extra", "dev", "--python", python, "pytest", "-p",
               "no:cacheprovider", "tests/test_json_cost.py", *(["-p", "zz_plant"] if plant else []), *args]
    done = subprocess.run(command, capture_output=True, text=True, env=env, check=False, timeout=700,
                          cwd=ROOT)  # the suite runs each test in another folder
    return done.stdout + ("" if done.returncode in (0, 1) else done.stderr[-1500:])


def planted(python: str, tmp_path: Path) -> list[str]:
    lines: list[str] = []
    for plant in PLANTS:
        out = _run(python, tmp_path, "-k", COUNTED, plant=plant)
        why = re.findall(r"^E +(?:AssertionError: |assert )?(.*(?:decoded \d|Python steps|passes over|< 1000).*)$", out, re.M)
        assert why and " failed" in out, out[-1500:]
        kinds = sorted({re.sub(r"[\d.,]+", "#", w) for w in why})
        lines.append(f"{python} planted {plant}: {out.strip().splitlines()[-1].strip('= ')}; because: {kinds}")
    return lines


def measured(python: str, tmp_path: Path) -> list[str]:
    report = tmp_path / f"{python}.xml"
    out = _run(python, tmp_path, f"--junitxml={report}", "-o", "junit_family=xunit1", *(["-k", ONLY] if ONLY else []))
    lines = [f"{python} {line}" for line in out.splitlines() if re.match(r"JSON cost on|=+ .*(passed|failed)", line)]
    for case in ElementTree.parse(report).iter("testcase"):
        found = {p.get("name"): p.get("value") for p in case.iter("property")}
        if "cost_ratios" in found:
            lines.append(f"{python} ratio {found['cost_ratios']} of {found['cost_bound']} {case.get('name')}")
    assert ONLY or sum(" ratio " in line for line in lines) > 90, out[-1500:]
    return lines


@pytest.mark.serial
@pytest.mark.parametrize("copy", range(24))  # so that every shard gets one; only the first in a job runs
def test_probe(copy: int, tmp_path: Path, capfd: pytest.CaptureFixture[str]) -> None:
    if _done:
        return
    _done.append(True)
    for python in ("3.14", "3.12"):
        lines = [*measured(python, tmp_path), *planted(python, tmp_path)]
        with capfd.disabled():  # shown in a passing job too
            print("\n" + "\n".join(f"PROBE {line}" for line in lines))
