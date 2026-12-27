"""TEMPORARY (17tnw2bwk1d): the mixed-body checks, run with each slowdown planted. Removed before review."""

import json
import platform
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from bast import _json

pytestmark = pytest.mark.serial
BOUND = {(True, b'2e-308'): (2.0,), (True, b'9e307'): (2.9,)}


def guards() -> list[Any]:
    from tests import test_json_cost as cost  # late: that file imports this one

    return [getattr(cost, name) for name in dir(cost) if name.startswith("test_the_worst_mixed_body")]



def plant(name: str, patch: pytest.MonkeyPatch) -> None:
    if name == "decoded-twice":
        real = _json._exact

        def twice(data: Any) -> Any:
            real(data)
            return real(data)

        patch.setattr(_json, "_exact", twice)
    elif name == "one-by-one":
        patch.setattr(_json, "_holders_only", lambda items: False)
    elif name == "python-float":

        def loads(text: str, **options: Any) -> Any:
            def through(number: str) -> _json.NumberText:
                float(number)
                return _json.NumberText(number)

            return json.loads(text, **{**options, "parse_float": through})

        patch.setattr(_json, "json", SimpleNamespace(**{**vars(json), "loads": loads}))
    elif name == "keep-32768":
        patch.setattr(_json, "_KEEP_MOST", 1 << 15)


DONE: list[int] = []


def planted(name: str, filler: bytes, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
    info = Path("/proc/cpuinfo")
    model = re.search(r"model name\s*: (.*)", info.read_text()) if info.exists() else None
    plant(name, monkeypatch)
    caught, said = [], []
    for guard in guards():
        capfd.readouterr()
        try:
            guard(filler, *BOUND.get((guard.__name__.endswith('plain_decode'), filler), ()))
        except (AssertionError, pytest.fail.Exception) as error:
            caught.append(guard.__name__.removeprefix("test_the_worst_mixed_body_")[:12])
            if "Python steps" in str(error):
                said.append(str(error).split("\n")[0])
        said += capfd.readouterr().out.split("\n")
    with capfd.disabled():
        print(
            f"\nPROOF {platform.python_version()} | {model[1] if model else platform.machine()} | {name} | "
            f"{filler.decode()} | caught by {caught} | {' ; '.join(filter(None, said))}"
        )
    assert bool(caught) == (name != "none")


@pytest.mark.parametrize("shard", range(8))
def test_planted_in_each_shard(shard: int, capfd: pytest.CaptureFixture[str]) -> None:
    if DONE:
        return
    DONE.append(1)
    wrong = []
    for name in ("none", "decoded-twice", "one-by-one", "python-float", "keep-32768"):
        for filler in (b"2e-308", b"9e307"):
            with pytest.MonkeyPatch.context() as patch:
                try:
                    planted(name, filler, patch, capfd)
                except AssertionError:
                    wrong.append((name, filler))
    assert not wrong
