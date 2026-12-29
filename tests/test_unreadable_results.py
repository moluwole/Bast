"""A result whose annotation cannot be read is refused when the app starts (17tnw2bwxrd).

The type of a field of a `NamedTuple`, a `TypedDict` or a dataclass may name something that does not exist when the app runs, such as a class imported only for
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


KINDS = {
    "TypedDict": "class Bad(TypedDict):\n    price: «Money»\n    token: Annotated[str, Field(exclude=True)]\n",
    "dataclass": "@dataclass\nclass Bad:\n    price: «Money»\n    token: Annotated[str, Field(exclude=True)]\n",
    "generic TypedDict": "class Of[X](TypedDict):\n    price: «Money»\n    item: X\ntype Bad = Of[int]\n",
    "generic dataclass": "@dataclass\nclass Of[X]:\n    price: «Money»\n    item: X\ntype Bad = Of[int]\n",
    "child of a TypedDict": "class Top(TypedDict):\n    price: «Money»\nclass Bad(Top):\n    label: str\n",
    "child of a dataclass": "@dataclass\nclass Top:\n    price: «Money»\n@dataclass\nclass Bad(Top):\n    label: str\n",
}


@pytest.mark.parametrize("spelling", SPELLINGS)
@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("result", ["Bad", "list[Bad]", "Bad | None", "Page[Bad]", "Holder", "Holders", "Renamed", "Deep"])
def test_a_typed_dict_or_a_dataclass_is_refused_too(
    monkeypatch: pytest.MonkeyPatch, spelling: str, kind: str, result: str
) -> None:
    module = run(
        monkeypatch,
        spelling,
        KINDS[kind]
        + """
class Holder(NamedTuple):
    bad: Bad
class Holders(NamedTuple):
    bad: list[Bad]
Renamed = NewType("Renamed", Bad)
class Middle(TypedDict):
    bad: Bad
class Deep(NamedTuple):
    middle: Middle
""",
    )
    with pytest.raises(ConfigurationError, match="the annotations of (Bad|Of|Top) cannot be read .name 'Money' is not defined"):
        renderer_for(eval(result, module.__dict__))  # noqa: S307


@pytest.mark.parametrize("spelling", SPELLINGS)
@pytest.mark.parametrize("kind", ["TypedDict", "dataclass"])
def test_the_app_does_not_start_with_one(
    monkeypatch: pytest.MonkeyPatch, spelling: str, kind: str, settings: Settings, fresh_process: None
) -> None:
    action("ShowBad", run(monkeypatch, spelling, KINDS[kind]).Bad)
    with pytest.raises(ConfigurationError, match=r"^Action ShowBad \(show_bad\): its return type Bad cannot .*of Bad cannot be read"):
        Bast(features=[], settings=settings)


@pytest.mark.parametrize("spelling", SPELLINGS)
@pytest.mark.parametrize("where", ["module", "function"])
@pytest.mark.parametrize("held", [False, True], ids=["returned directly", "in a named tuple"])
@pytest.mark.parametrize("kind", ["class Node(TypedDict):", "@dataclass\nclass Node:"], ids=["TypedDict", "dataclass"])
def test_one_that_holds_itself_starts_and_hides_its_key(
    monkeypatch: pytest.MonkeyPatch, spelling: str, where: str, held: bool, kind: str
) -> None:
    source = f"""{kind}
    label: str
    token: Annotated[str, Field(exclude=True)]
    next: «Node | None»
"""
    if where == "function":  # the module never holds the class under its own name
        body = "".join(f"    {line}\n" for line in source.splitlines())
        source = f"def made():\n{body}    return Node\nMade = made()\n"
    else:
        source += "Made = Node\n"
    module = run(monkeypatch, spelling, source + "class Holder(NamedTuple):\n    node: Made\n")
    node = module.Made(label="a", token="LEAK", next=module.Made(label="b", token="LEAK", next=None))
    written = b'{"label":"a","next":{"label":"b","next":null}}'
    if held:
        assert renderer_for(module.Holder)(module.Holder(node)) == b"[" + written + b"]"
    else:
        assert renderer_for(module.Made)(node) == written


@pytest.mark.parametrize("where", ["module", "function"])
def test_a_field_is_not_taken_for_the_type_it_is_named_after(monkeypatch: pytest.MonkeyPatch, where: str) -> None:
    source = "class Loc(NamedTuple):\n    row: Row\n    next: «Loc | None»\n    Money: «Money»\n"
    if where == "function":
        body = "".join(f"    {line}\n" for line in source.splitlines())
        source = f"def made():\n{body}    return Loc\nMade = made()\n"
    else:
        source += "Made = Loc\n"
    module = run(monkeypatch, "quoted", source)
    with pytest.raises(ConfigurationError, match=r"annotations of .*Loc cannot be read .name 'Money' is not defined"):
        renderer_for(module.Made)
