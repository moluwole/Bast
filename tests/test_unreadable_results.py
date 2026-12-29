"""A result whose annotation cannot be read is refused when the app starts (17tnw2bwxrd).

The type of a `NamedTuple`'s field may name something that does not exist when the app runs, such as a class imported only for
type checking. Bast then cannot tell how to write the result, so the app does not start, on any Python: in quotes, under
`from __future__ import annotations`, and, from Python 3.14, with neither.
"""

import sys
import types
from typing import Any

import pytest

from bast import Bast
from bast.errors import ConfigurationError
from bast.serialization import renderer_for
from bast.settings import Settings
from bast.testing import TestClient
from tests.test_graphql_outputs import action

HEADER = """
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, NamedTuple, NewType, TypedDict

from pydantic import BaseModel, Field

from bast import Page

if TYPE_CHECKING:
    from decimal import Decimal as Money


class Row(TypedDict):
    label: str
    token: Annotated[str, Field(exclude=True)]
"""

PAIR = """
class Pair(NamedTuple):
    row: Row
    price: «Money»
"""

SPELLINGS = [
    "quoted",
    "future",
    pytest.param(
        "bare", marks=pytest.mark.skipif(sys.version_info < (3, 14), reason="a NameError before Python 3.14")
    ),
]


def run(monkeypatch: pytest.MonkeyPatch, spelling: str, source: str) -> Any:
    """`source`, whose names that Python may not find are written «Name», run as a module of its own in `spelling`."""
    quote = '"' if spelling == "quoted" else ""
    text = (HEADER + source).replace("«", quote).replace("»", quote)
    if spelling == "future":
        text = "from __future__ import annotations\n" + text
    module = types.ModuleType("tests._unreadable")
    monkeypatch.setitem(sys.modules, module.__name__, module)
    exec(compile(text, module.__name__, "exec", dont_inherit=True), module.__dict__)  # noqa: S102
    return module


@pytest.mark.parametrize("spelling", SPELLINGS)
def test_the_app_does_not_start(
    monkeypatch: pytest.MonkeyPatch, spelling: str, settings: Settings, fresh_process: None
) -> None:
    pair = run(monkeypatch, spelling, PAIR).Pair
    action("ShowPair", pair)
    with pytest.raises(ConfigurationError) as raised:
        Bast(features=[], settings=settings)
    assert str(raised.value) == (
        "Action ShowPair (show_pair): its return type Pair cannot be rendered as JSON: the annotations of Pair cannot be read "
        "(name 'Money' is not defined). Import what they name normally, not under TYPE_CHECKING, or define it at module level"
    )


@pytest.mark.parametrize("spelling", SPELLINGS)
@pytest.mark.parametrize(
    "result",
    [
        "list[Pair]",
        "Pair | None",
        "dict[str, tuple[Pair, ...]]",
        "Sequence[Pair]",
        "Annotated[Pair, 'a note']",
        "Page[Pair]",
        "Outer",
        "Alias",
        "Other",
        "Filled[int]",
        "Card",
        "Held",
        "Child",
    ],
)
def test_it_is_refused_wherever_it_is_in_the_result(monkeypatch: pytest.MonkeyPatch, spelling: str, result: str) -> None:
    module = run(
        monkeypatch,
        spelling,
        PAIR
        + """
class Outer(NamedTuple):
    pair: Pair
type Alias = list[Pair]
Other = NewType("Other", Pair)
class Filled[X](NamedTuple):
    item: X
    price: «Money»
@dataclass
class Card:
    pair: Pair
class Held(TypedDict):
    pair: Pair
class Child(Pair):
    pass
""",
    )
    with pytest.raises(ConfigurationError, match="cannot be read .name 'Money' is not defined"):
        renderer_for(eval(result, module.__dict__))  # noqa: S307


@pytest.mark.parametrize("spelling", SPELLINGS)
async def test_a_tuple_that_can_be_read_starts_and_hides_its_key(
    monkeypatch: pytest.MonkeyPatch, spelling: str, settings: Settings, fresh_process: None
) -> None:
    """An ordinary one, one that holds itself, and one that names a class further down, on every door."""
    module = run(
        monkeypatch,
        spelling,
        """
class Plain(NamedTuple):
    row: Row
    price: int
class Chain(NamedTuple):
    row: Row
    next: «Chain | None» = None
class Early(NamedTuple):
    late: «Late»
class Late(NamedTuple):
    row: Row
""",
    )
    row = {"label": "a", "token": "LEAK"}
    action("ShowPlain", module.Plain, module.Plain(row, 1))
    action("ShowChain", module.Chain, module.Chain(row, module.Chain(row)))
    action("ShowEarly", module.Early, module.Early(module.Late(row)))
    async with TestClient(Bast(features=[], settings=settings)) as client:
        for door in ("rest", "graphql"):
            for name in ("show_plain", "show_chain", "show_early"):
                answer = await client.call(name, {}, via=door)
                assert "'a'" in repr(answer) and "LEAK" not in repr(answer), (door, name)


@pytest.mark.parametrize("spelling", SPELLINGS)
def test_a_class_made_in_a_function_starts(monkeypatch: pytest.MonkeyPatch, spelling: str) -> None:
    module = run(
        monkeypatch,
        spelling,
        """
def made():
    class Local(NamedTuple):
        row: Row
        next: «Local | None» = None
    return Local
""",
    )
    local = module.made()
    row = {"label": "a", "token": "LEAK"}
    assert renderer_for(local)(local(row, local(row))) == b'[{"label":"a"},[{"label":"a"},null]]'
