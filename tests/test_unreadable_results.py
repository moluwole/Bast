"""A result whose annotation cannot be read is refused when the app starts (17tnw2bwxrd).

The type of a field of a `NamedTuple`, a `TypedDict` or a dataclass may name something that does not exist when the app runs,
such as a class imported only for type checking. Bast then cannot tell how to write the result, so the app does not start, on
any Python: in quotes, under `from __future__ import annotations`, and, from Python 3.14, with neither.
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


PARENTS = {
    "NamedTuple": "class Base(NamedTuple):\n    row: «Row»\n    rows: «list[Row]»\n",
    "TypedDict": "class Base(TypedDict):\n    row: «Row»\n    rows: «list[Row]»\n",
    "dataclass": "@dataclass\nclass Base:\n    row: «Row»\n    rows: «list[Row]»\n",
}
CHILDREN = {
    "a method": ("class Child(Base):\n    def Row(self): ...\n    def list(self): ...\nMade = Child\n", ["NamedTuple", "dataclass"]),
    "a property": ("class Child(Base):\n    @property\n    def Row(self): ...\nMade = Child\n", ["NamedTuple", "dataclass"]),
    "a constant": ("class Child(Base):\n    Row = 5\nMade = Child\n", ["NamedTuple", "dataclass"]),
    "a class in the child": ("class Child(Base):\n    class Row: ...\nMade = Child\n", ["NamedTuple", "dataclass"]),
    "the child itself": ("class Views:\n    class Row(Base): ...\nMade = Views.Row\n", list(PARENTS)),
}


@pytest.mark.parametrize("spelling", SPELLINGS)
@pytest.mark.parametrize("apart", [True, False], ids=["two modules", "one module"])
@pytest.mark.parametrize("kind,child", [(kind, child) for child, (_, kinds) in CHILDREN.items() for kind in kinds])
def test_a_childs_names_do_not_replace_the_types_of_its_parent(
    monkeypatch: pytest.MonkeyPatch, spelling: str, kind: str, child: str, apart: bool
) -> None:
    source = CHILDREN[child][0]
    if apart:
        base = run(monkeypatch, spelling, PARENTS[kind]).Base
        module = types.ModuleType("tests._unreadable_child")
        monkeypatch.setitem(sys.modules, module.__name__, module)
        module.__dict__["Base"] = base
        exec(source, module.__dict__)  # noqa: S102
    else:
        module = run(monkeypatch, spelling, PARENTS[kind] + source)
    row = {"label": "a", "token": "LEAK"}
    written = renderer_for(module.Made)(module.Made(row=row, rows=[row]))
    assert b"LEAK" not in written
    if kind != "TypedDict":  # Pydantic itself takes `Row` for the child there, and writes `{}`
        assert written.count(b'{"label":"a"}') == 2


@pytest.mark.parametrize("annotation", ['list["Row"]', 'List["Row"]', '"list[Row]"', "list[Row]"])
async def test_a_key_declared_again_has_the_type_that_its_own_module_names(
    monkeypatch: pytest.MonkeyPatch, annotation: str, settings: Settings, fresh_process: None
) -> None:
    """The parent and the child are in two modules, each with a `Row` of its own, and only the child's hides a key."""
    made: dict[str, types.ModuleType] = {}
    for name, base, token in [("parent", "TypedDict", "str"), ("child", "Base", "Annotated[str, Field(exclude=True)]")]:
        module = types.ModuleType(f"tests._unreadable_{name}")
        monkeypatch.setitem(sys.modules, module.__name__, module)
        if made:
            module.__dict__["Base"] = made["parent"].__dict__["Keyed"]
        source = f"""
from typing import Annotated, List, NamedTuple, TypedDict
from pydantic import Field

class Row(TypedDict):
    label: str
    token: {token}

class Keyed({base}):
    rows: {annotation}

class Result(NamedTuple):
    keyed: Keyed
"""
        exec(source, module.__dict__)  # noqa: S102
        made[name] = module
    result = made["child"].__dict__["Result"]
    action("ShowKeyed", result, result({"rows": [{"label": "a", "token": "LEAK"}]}))
    async with TestClient(Bast(features=[], settings=settings)) as client:
        for door in ("rest", "graphql"):
            answer = await client.call("show_keyed", {}, via=door)
            assert "'a'" in repr(answer) and "LEAK" not in repr(answer), door


@pytest.mark.parametrize("spelling", SPELLINGS)
@pytest.mark.parametrize("head", ["class Loc(NamedTuple):", "@dataclass\nclass Loc:"], ids=["NamedTuple", "dataclass"])
@pytest.mark.parametrize(
    "body", ["def Money(self): ...", "@property\n    def Money(self): ...", "Money = 5"], ids=["method", "property", "constant"]
)
@pytest.mark.parametrize("annotation", ["Money", "list[Money]"])
def test_a_member_is_not_taken_for_a_missing_type(
    monkeypatch: pytest.MonkeyPatch, spelling: str, head: str, body: str, annotation: str
) -> None:
    module = run(monkeypatch, spelling, f"{head}\n    row: Row\n    due: «{annotation}»\n    {body}\n")
    with pytest.raises(ConfigurationError, match="the annotations of Loc cannot be read"):
        renderer_for(module.Loc)


@pytest.mark.parametrize("spelling", SPELLINGS)
def test_a_default_is_not_taken_for_a_missing_type(monkeypatch: pytest.MonkeyPatch, spelling: str) -> None:
    module = run(monkeypatch, spelling, "@dataclass\nclass Loc:\n    row: Row\n    Money: «Money» = 5\n")
    with pytest.raises(ConfigurationError, match="the annotations of Loc cannot be read"):
        renderer_for(module.Loc)


NAMES = "from dataclasses import InitVar\nfrom typing import ClassVar\n"


@pytest.mark.parametrize("spelling", SPELLINGS)
@pytest.mark.parametrize(
    "source",
    [
        "@dataclass\nclass Bad:\n    row: Row\n    rate: «InitVar[Money]»\n",
        "@dataclass\nclass Bad:\n    row: Row\n    rate: InitVar[«Money»]\n",
        "@dataclass\nclass Top:\n    row: Row\n    rate: «InitVar[Money]»\n@dataclass\nclass Bad(Top):\n    label: str\n",
        "class Top(NamedTuple):\n    row: Row\nclass Bad(Top):\n    rate: «ClassVar[Money]»\n",
    ],
    ids=["InitVar", "quotes inside InitVar", "InitVar of a parent", "ClassVar of a named tuple"],
)
def test_an_annotation_that_pydantic_needs_is_refused(monkeypatch: pytest.MonkeyPatch, spelling: str, source: str) -> None:
    """None of them is part of the result, but Pydantic cannot build a class with one."""
    module = run(monkeypatch, spelling, NAMES + source)
    with pytest.raises(ConfigurationError, match="the annotations of Bad cannot be read .name 'Money' is not defined"):
        renderer_for(module.Bad)


@pytest.mark.parametrize("spelling", SPELLINGS)
@pytest.mark.parametrize("held", [False, True], ids=["returned directly", "in a named tuple"])
@pytest.mark.parametrize(
    "source",
    [
        "@dataclass\nclass Good:\n    row: Row\n    rates: «ClassVar[Money]»\n",
        "@dataclass\nclass Good:\n    row: Row\n    rates: ClassVar[«Money»]\n",
        "@dataclass\nclass Top:\n    rates: «ClassVar[Money]»\n@dataclass\nclass Good(Top):\n    row: Row\n",
        "class Mixin:\n    rates: «ClassVar[Money]»\n@dataclass\nclass Good(Mixin):\n    row: Row\n",
        "@dataclass\nclass Top:\n    row: Row\nclass Good(Top):\n    rates: «Money»\n",
    ],
    ids=["ClassVar", "quotes inside ClassVar", "ClassVar of a parent", "ClassVar of a mix-in", "child with no decorator"],
)
def test_an_annotation_of_a_dataclass_that_is_no_field_does_not_count(
    monkeypatch: pytest.MonkeyPatch, spelling: str, held: bool, source: str
) -> None:
    module = run(monkeypatch, spelling, NAMES + source + "class Holder(NamedTuple):\n    good: Good\n")
    good = module.Good(row={"label": "a", "token": "LEAK"})
    if held:
        assert renderer_for(module.Holder)(module.Holder(good)) == b'[{"row":{"label":"a"}}]'
    else:
        assert renderer_for(module.Good)(good) == b'{"row":{"label":"a"}}'


@pytest.mark.parametrize("spelling", SPELLINGS)
def test_the_app_starts_with_a_class_var_whose_type_cannot_be_found(
    monkeypatch: pytest.MonkeyPatch, spelling: str, settings: Settings, fresh_process: None
) -> None:
    source = NAMES + "@dataclass\nclass Good:\n    row: Row\n    rates: «ClassVar[Money]»\n"
    action("ShowGood", run(monkeypatch, spelling, source).Good)
    Bast(features=[], settings=settings)


@pytest.mark.parametrize("spelling", SPELLINGS)
def test_what_a_class_body_may_name_is_still_read(monkeypatch: pytest.MonkeyPatch, spelling: str) -> None:
    source = """
import datetime
from collections.abc import Callable
from dataclasses import InitVar
from typing import ClassVar, Literal

class Pair(NamedTuple):
    row: «Row»
    when: «datetime.date | None»
    size: «tuple[int, ...]»

class Named(Pair):
    type Ids = list[int]
    Code = NewType("Code", str)
    ids: «ClassVar[Ids]»
    code: «ClassVar[Code]»
    call: «ClassVar[Callable[[int], str] | None]»

@dataclass
class Data:
    import datetime as moments
    type Ids = list[int]
    Code = NewType("Code", str)
    row: «Row»
    when: «moments.date | None»
    ids: «Ids»
    code: «Code»
    mode: «Literal['a', 'b']»
    call: «ClassVar[Callable[[int], str] | None]»
    seed: «InitVar[int]» = 0
    other: InitVar[«Row | None»] = None
"""
    module = run(monkeypatch, spelling, source)
    row = {"label": "a", "token": "LEAK"}
    assert renderer_for(module.Named)(module.Named(row, None, (1, 2))) == b'[{"label":"a"},null,[1,2]]'
    assert renderer_for(module.Data)(module.Data(row, None, [1], "c", "a")) == (
        b'{"row":{"label":"a"},"when":null,"ids":[1],"code":"c","mode":"a"}'
    )


FIRST = """
from typing import TYPE_CHECKING, Annotated, NamedTuple, TypedDict
from pydantic import Field

if TYPE_CHECKING:
    from elsewhere import Missing

class Row(TypedDict):
    label: str
    token: Annotated[str, Field(exclude=True)]

class Plain(TypedDict):
    label: str

class HasRow(TypedDict):
    row: "Row"

class HasRows(TypedDict):
    rows: list["Row"]

class HasMissing(TypedDict):
    row: "Missing"
"""
SECOND = """
from typing import TYPE_CHECKING, Annotated, NamedTuple, NewType, TypedDict
from pydantic import Field
from tests._unreadable_first import HasMissing, HasRow, HasRows, Plain

if TYPE_CHECKING:
    from tests._unreadable_first import Row

Hidden = Annotated[str, Field(exclude=True)]

class Local(TypedDict):
    row: "Row"
"""
LEAKY = {"label": "a", "token": "LEAK"}
SELF = {**LEAKY, "next": {**LEAKY, "next": None}}
MADE_IN_TWO_MODULES: dict[str, tuple[str, Any, str | None]] = {
    # The source of `Made`, a value of it, and what is written; None: the app does not start.
    "a parent's name, nested": ("class V:\n    class Row(HasRow): ...\nMade = V.Row", {"row": LEAKY}, '{"row":{}}'),
    "a parent's name in a list": ("class V:\n    class Row(HasRows): ...\nMade = V.Row", {"rows": [LEAKY]}, None),
    "a parent's missing name": (
        "class V:\n    class Missing(HasMissing): ...\nMade = V.Missing",
        {"row": LEAKY},
        None,
    ),
    "a parent of the same module": ("class V:\n    class Row(Local): ...\nMade = V.Row", {"row": LEAKY}, None),
    "a parent of the same module, in a function": (
        "def made():\n    class Row(Local): ...\n    return Row\nMade = made()",
        {"row": LEAKY},
        None,
    ),
    "a parent of another function": (
        "def first():\n    class Base(TypedDict):\n        row: 'Row'\n    return Base\nBase = first()\n"
        "def made():\n    class Row(Base): ...\n    return Row\nMade = made()",
        {"row": LEAKY},
        None,
    ),
    "nested in the function of its parent": (
        "def made():\n    class Base(TypedDict):\n        row: 'Row'\n    class V:\n        class Row(Base): ...\n"
        "    return V.Row\nMade = made()",
        {"row": LEAKY},
        None,
    ),
    "names itself, in a function": (
        "def made():\n    class Node(Plain):\n        token: Hidden\n        next: 'Node | None'\n    return Node\nMade = made()",
        SELF,
        '{"label":"a","next":{"label":"a","next":null}}',
    ),
    "names itself, nested": (
        "class V:\n    class Node(Plain):\n        token: Hidden\n        next: 'Node | None'\nMade = V.Node",
        SELF,
        '{"label":"a","next":{"label":"a","next":null}}',
    ),
    "names itself beside a parent's name": (
        "def made():\n    class Node(HasRow):\n        next: 'Node | None'\n    return Node\nMade = made()",
        {"row": LEAKY, "next": None},
        '{"row":{"label":"a"},"next":null}',
    ),
    "a parent that names its child": (
        "def made():\n    class Top(TypedDict):\n        token: Hidden\n        kid: 'Kid | None'\n    class Kid(Top):\n"
        "        label: str\n    return Kid\nMade = made()",
        {**LEAKY, "kid": {**LEAKY, "kid": None}},
        '{"label":"a","kid":{"label":"a","kid":null}}',
    ),
}


@pytest.mark.parametrize("held", ["Made", "Held", "Renamed"])
@pytest.mark.parametrize("case", MADE_IN_TWO_MODULES)
async def test_only_a_key_of_its_own_may_name_a_typed_dict(
    monkeypatch: pytest.MonkeyPatch, case: str, held: str, settings: Settings, fresh_process: None
) -> None:
    """A TypedDict that its module does not hold may name itself. A key it inherits means a name where its parent is."""
    source, value, written = MADE_IN_TWO_MODULES[case]
    tail = "\nclass Held(NamedTuple):\n    made: Made\nRenamed = NewType('Renamed', Made)\n"
    for name, text in [("first", FIRST), ("second", SECOND + source + tail)]:
        module = types.ModuleType(f"tests._unreadable_{name}")
        monkeypatch.setitem(sys.modules, module.__name__, module)
        exec(text, module.__dict__)  # noqa: S102
    made = sys.modules["tests._unreadable_second"].__dict__
    result = made["Held"](value) if held == "Held" else value
    action("ShowMade", made[held], result)
    if written is None:
        with pytest.raises(ConfigurationError, match="cannot be read .name '(Row|Missing)' is not defined"):
            Bast(features=[], settings=settings)
        return
    assert renderer_for(made[held])(result) == (f"[{written}]" if held == "Held" else written).encode()
    if case == "a parent's name, nested" and held == "Made":  # both classes are results then
        with pytest.raises(ConfigurationError, match="GraphQL type name clash: Row"):
            Bast(features=[], settings=settings)
        return
    async with TestClient(Bast(features=[], settings=settings)) as client:
        for door in ("rest", "graphql"):
            answer = await client.call("show_made", {}, via=door)
            assert answer.status == 200 and "LEAK" not in repr(answer), door
