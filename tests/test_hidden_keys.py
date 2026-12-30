"""A key marked `exclude=True` in a result class reaches no client, in whatever form the return annotation names the
class (17tnw2bwghf). The app is tests/apps/hidden_keys.py: every hidden value there is `LEAK`."""

import collections
import enum
import json
import typing
from collections.abc import AsyncIterator, Callable, Collection, Iterable, Mapping, MutableMapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    ClassVar,
    Generic,
    Literal,
    LiteralString,
    NamedTuple,
    Never,
    NewType,
    NoReturn,
    TypedDict,
    TypeVar,
    TypeVarTuple,
    cast,
)
from uuid import UUID

import pytest
import typing_extensions
from annotated_types import Ge
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    Json,
    JsonValue,
    PlainSerializer,
    RootModel,
    SecretStr,
    SerializeAsAny,
    field_serializer,
)

from bast import OffsetPage, Page, Settings
from bast._context import context, system
from bast.actions import registry
from bast.errors import ConfigurationError
from bast.hooks import get_hooks
from bast.output_types import contains_object_output
from bast.pipeline import run_action
from bast.serialization import JsonRenderer, ResultMismatch, dumps, renderer_for, template_renderer_of
from bast.testing import ALL_DOORS, TestClient, Via
from tests.support.mcp import mcp_client
from tests.support.shop_models import Customer
from tests.testing.conftest import built_app

if TYPE_CHECKING:
    from decimal import Decimal as OnlyWhileTyping

APPS = Path(__file__).parent / "apps"
EVERY_DOOR = pytest.mark.parametrize("via", ALL_DOORS)
SYSTEM = system("test")
FORMS = (
    "plain", "generic", "generic_open", "generic_new", "generic_later", "generic_child", "generic_in_generic", "listed",
    "keyed", "paired", "every_item", "mapping", "optional", "union", "annotated", "alias", "alias_plain", "alias_generic",
    "alias_list", "alias_inside", "alias_later", "new_type", "data", "shape", "named_tuple",
    "named_tuple_generic", "paged", "paged_optional", "paged_lists", "numbered", "listed_pages",
)
EVERY_FORM = pytest.mark.parametrize("form", FORMS)
NONES: dict[str, Any] = {
    "none_optional": None,
    "none_alias": None,
    "none_alias_plain": None,
    "none_alias_later": None,
    "none_json": None,
    "none_literal": None,
    "none_alias_in_union": None,
    "none_listed": [None],
    "none_listed_later": [None],
    "none_listed_json": [None],
    "none_keyed": {"a": None},
    "none_keyed_json": {"a": None},
}


@pytest.fixture
async def client(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[TestClient]:
    configured = settings.model_copy(update={"cache_store": "memory"})
    async with built_app("tests.apps.hidden_keys", ("database", "mcp", "realtime", "cache"), tmp_path, configured) as built:
        async with TestClient(built) as c:
            yield c


async def _template(name: str) -> Any:
    spec = registry[name]
    render = template_renderer_of(spec)
    return await run_action(spec, {}, actor=SYSTEM, organization_id=None, via="internal", render=render)


def _shows_only_the_value(answer: Any) -> None:
    text = repr(answer)
    assert "LEAK" not in text and "token" not in text
    assert "1" in text


# --- every form, on every door ----------------------------------------------------------------------


def test_every_form_is_tested(fresh_process: None) -> None:
    from tests.apps import hidden_keys

    assert (tuple(hidden_keys.FORMS), tuple(hidden_keys.NONES)) == (FORMS, tuple(NONES))


@EVERY_DOOR
@EVERY_FORM
async def test_a_hidden_key_reaches_no_door(client: TestClient, form: str, via: Via) -> None:
    _shows_only_the_value((await client.call(form, {}, via=via)).ok())


@EVERY_DOOR
@EVERY_FORM
async def test_nor_from_the_cache(client: TestClient, form: str, via: Via) -> None:
    for _ in range(2):
        _shows_only_the_value((await client.call(f"cached_{form}", {}, via=via)).ok())


@pytest.mark.parametrize("via", ["rest", "tool", "websocket"])
async def test_an_answer_cached_before_the_upgrade_is_never_sent(client: TestClient, via: Via) -> None:
    """An older Bast kept the finished body under a key ending `:json`, hidden keys and all."""
    await client.call("cached_generic", {}, via=via)
    runtime = get_hooks().cache
    assert runtime is not None
    entries: Any = cast(Any, runtime.store(None)[1])._entries
    [(key, (body, expires))] = [item for item in entries.items() if b'{"value":1}' in item[1][0]]
    del entries[key]
    entries[key.rpartition(":")[0] + ":json"] = (body.replace(b'"value":1', b'"value":1,"token":"LEAK"'), expires)
    assert (await client.call("cached_generic", {}, via=via)).ok() == {"value": 1}


@EVERY_FORM
async def test_nor_a_page_template(client: TestClient, form: str) -> None:
    for name in (form, f"cached_{form}", f"cached_{form}"):
        _shows_only_the_value(await _template(name))


@EVERY_DOOR
@pytest.mark.parametrize("name", ["guarded_keys", "guarded_data", "guarded_pair"])
async def test_exclude_if_applies(client: TestClient, name: str, via: Via) -> None:
    answer = (await client.call(name, {}, via=via)).ok()
    assert answer == ([{"value": 1}] if name == "guarded_pair" else {"value": 1})


async def test_a_template_shows_a_record_in_a_generic_row_by_its_visible_fields(client: TestClient) -> None:
    item = (await _template("keep_cloaked_vault"))["item"]
    assert item["title"] == "seen"
    assert "LEAK" not in repr(item) and "code" not in item


@EVERY_DOOR
async def test_and_so_does_every_door(client: TestClient, via: Via) -> None:
    item = (await client.call("keep_cloaked_vault", {}, via=via)).ok()["item"]
    assert item["title"] == "seen" and "code" not in item


# --- what does not change ---------------------------------------------------------------------------


async def test_the_graphql_schema_and_the_mcp_tools_do_not_change(client: TestClient) -> None:
    """The two files were written by `main` at a92e34ec, before these results were typed."""
    schema = client.app.graphql_schema
    assert schema is not None
    assert schema.as_str().strip() == (APPS / "hidden_keys_schema.graphql").read_text().strip()
    async with mcp_client(client.app) as session:
        tools = {tool.name: tool.output_schema for tool in (await session.list_tools()).tools}
    assert tools == json.loads((APPS / "hidden_keys_tools.json").read_text())


@EVERY_DOOR
@pytest.mark.parametrize("name", NONES)
async def test_a_none_the_type_allows_is_still_answered(client: TestClient, name: str, via: Via) -> None:
    assert (await client.call(name, {}, via=via)).ok() == NONES[name]


# --- a value that does not match --------------------------------------------------------------------


@EVERY_DOOR
async def test_a_mutation_answering_a_wrong_value_saves_nothing(client: TestClient, via: Via) -> None:
    from tests.apps.hidden_keys import CloakedVault

    if via == "internal":  # a call from code gets the error itself
        with pytest.raises(ResultMismatch):
            await client.call("save_wrong_row", {}, via=via)
    else:
        assert (await client.call("save_wrong_row", {}, via=via)).error == "internal_error"
    async with context(actor=SYSTEM, org=None):
        assert await CloakedVault.query().count() == 0


# --- which types are written by their declared type -------------------------------------------------

T = TypeVar("T")
Many = TypeVarTuple("Many")
Hidden = Annotated[str, Field(exclude=True)]


class Plain(TypedDict):
    value: int
    token: Hidden


class Row(TypedDict, Generic[T]):
    value: T
    token: Hidden


class GuardedRow(TypedDict, Generic[T]):
    value: T
    maybe: Annotated[str, Field(exclude_if=bool)]


class MaskedRow(TypedDict, Generic[T]):
    value: T
    name: Annotated[str, PlainSerializer(str.upper)]


class BareRow(TypedDict, Generic[T]):
    value: T


@dataclass
class Data(Generic[T]):
    value: T


class Shape(BaseModel, Generic[T]):
    value: T


class Pair(NamedTuple):
    row: Plain
    number: int


class Holding(NamedTuple, Generic[T]):
    row: T


class Numbers(NamedTuple):
    first: int
    second: int


class Rooted(RootModel[Plain]):
    pass


class Unknowable(NamedTuple):
    row: Plain
    total: "OnlyWhileTyping"


class UnknowableNumbers(NamedTuple):
    first: int
    total: "OnlyWhileTyping"


type Alias = Row[int]
type AliasOf[X] = Row[X]
type ListOf[X] = list[X]
type Tree = dict[str, Tree] | Row[int] | None
type Endless = list[Endless]
type Numeric = int | None
type Lost = NeverDefinedAnywhere  # noqa: F821  # pyright: ignore
LaterAlias = typing_extensions.TypeAliasType("LaterAlias", Row[int])
LaterOf = typing_extensions.TypeAliasType("LaterOf", list[T], type_params=(T,))
Renamed = NewType("Renamed", Plain)
RenamedList = NewType("RenamedList", list[Plain])
Number = NewType("Number", int)

class CloakedHeld(NamedTuple):
    row: Plain


class CloakedHeldChild(CloakedHeld):
    registry: ClassVar[dict[str, "NeverDefinedAnywhere"]]  # noqa: F821  # pyright: ignore


class UnreadableRow(TypedDict, Generic[T]):
    value: T
    other: "NeverDefinedAnywhere"  # noqa: F821  # pyright: ignore


class LaterRow(typing_extensions.TypedDict, Generic[T]):
    value: T
    token: Hidden


class ExtendsPlain(Plain):
    more: int


class ExtendsRow(Row[int]):
    more: int


class SerializedRow(TypedDict, Generic[T]):
    value: T
    token: Hidden

    @field_serializer("value")  # pyright: ignore
    def _write(self, value: Any) -> Any:
        return value


class ExtendsSerialized(SerializedRow[T], Generic[T]):
    more: int


class ConfiguredRow(TypedDict, Generic[T]):
    __pydantic_config__ = ConfigDict(ser_json_bytes="base64")  # pyright: ignore
    value: T
    token: Hidden


class ExtraRow(typing_extensions.TypedDict, Generic[T], extra_items=Any):
    value: T
    token: Hidden


class ClosedRow(typing_extensions.TypedDict, Generic[T], closed=True):
    value: T
    token: Hidden


OpenPair = collections.namedtuple("OpenPair", ["x"])  # noqa: PYI024  # pyright: ignore


class OwnSchemaPair(Pair):
    @classmethod
    def __get_pydantic_core_schema__(cls, source: Any, handler: Any) -> Any:
        return handler(source)


class VariadicRow(TypedDict, Generic[*Many]):
    values: tuple[*Many]
    token: Hidden


class TaggedA(TypedDict):
    kind: str


class TaggedB(TypedDict):
    kind: str


class QualifiedRow(typing_extensions.TypedDict, Generic[T], total=False):
    value: typing_extensions.Required[T]
    label: typing_extensions.ReadOnly[str]
    token: typing_extensions.NotRequired[Hidden]
    code: Annotated[typing_extensions.NotRequired[str], Field(exclude=True)]


class RefilledRow(Row[int], Generic[T]):
    # `T` is two variables here: `Row`'s own, already filled, and this class's
    extra: T


class PassedOnRow(Row[T], Generic[T]):
    extra: T


class RefilledChild(RefilledRow[T], Generic[T]):
    more: T


class TaggedRow(TypedDict, Generic[T]):
    value: T
    tagged: Annotated[TaggedA | TaggedB, Field(discriminator="kind")]
    token: Hidden


class Color(enum.StrEnum):
    RED = "red"


class Count(int):
    pass


class Rows(list[int]):
    pass


TYPED: list[Any] = [
    # as before
    Plain, Row, BareRow, Data, Shape[int], Shape[Row[int]], list[Plain], Plain | None, set[Shape[int]], list[BareRow | int],
    collections.defaultdict[str, list[Plain]], Sequence[Plain], Literal["a"] | Plain, tuple[Any, Plain],
    # a `TypedDict` that hides a key, and nothing but known types
    Row[int], Row[Row[int]], BareRow[Row[int]], GuardedRow[int], Row[int] | None, Row[int] | str, Annotated[Row[int], "note"],
    Annotated[Row[int], Field(description="A row.")], Row[Annotated[int, Ge(1), Field(lt=9)]],
    list[Row[int]], dict[str, Row[int]], tuple[Row[int], int], tuple[Row[int], ...], Mapping[str, Row[int]],
    *(Row[plain] for plain in (str, float, bool, bytes, None, date, datetime, time, timedelta, Decimal, UUID)),
    Alias, AliasOf[int], ListOf[Plain], ListOf[Row[int]], LaterAlias, LaterOf[Plain], Tree, list[Tree],
    Renamed, RenamedList, list[Renamed], Pair, list[Pair], Holding[Plain], Holding[Row[int]], CloakedHeld,
    Page[Plain], Page[Row[int]], Page[Plain | None], Page[list[Plain]], Page[Pair], OffsetPage[Row[int]],
    OffsetPage[Plain | None], list[Page[Plain]], dict[str, Page[Row[int]]], Page[Plain] | OffsetPage[Plain],
    list[dict[str, tuple[AliasOf[int], ...]]], LaterRow[int], BareRow[LaterRow[int]], NewType("Extends", ExtendsPlain),
    QualifiedRow[int], list[QualifiedRow[Row[int]]], PassedOnRow[int],
]  # fmt: skip
UNTYPED: list[Any] = [
    # nothing in it is hidden by its declared type alone
    Any, None, int, str, datetime, Decimal, dict, list, dict[str, Any], list[int], int | None, Literal["a", "b"],
    JsonValue, list[JsonValue], Numeric, Endless, Number, ListOf[int], LaterOf[int], tuple[int, str], Numbers, Holding,
    Holding[int], collections.namedtuple("Untyped", "a b"), Rooted, RootModel[Plain], list[Rooted],
    Customer, Customer | None, list[Customer], Page, OffsetPage, Page[int], Page[Customer], Page[dict[str, Any]],
    list[Page[Customer]], OffsetPage[Customer | None],
    BareRow[int], list[BareRow[int]], BareRow[BareRow[int]], Page[BareRow[int] | None], Data[int], list[Data[int]],
    NewType("Kept", Data[int]), Page[Data[int] | None],
    # a part of it is not known: a loose type, a class, a subclass of a known type, another container
    tuple[Any, Row[int]], tuple[object, Row[int]], dict | Row[int], list[Any] | Row[int], tuple[T, Row[int]],
    tuple[Row[int], T], tuple[typing.List, Row[int]], tuple[typing.Dict, Row[int]], tuple[tuple[()], Row[int]],  # noqa: UP006
    Row["int"], list["Row[int]"], Page["Row[int]"], tuple[Page, Row[int]], tuple[Row[int], Holding[int], Holding],
    Data[Row[int]], Row[int] | Data[int], Customer | Row[int], Row[Color], Row[Count], Row[SecretStr], Row[Rows],
    Row[Literal["a"]], tuple[SerializeAsAny[Data[int]], Row[int]], Row[SerializeAsAny[int]], Row[Json[int]],
    Sequence[Row[int]], Iterable[Row[int]], Collection[Row[int]], MutableMapping[str, Row[int]], set[Row[int]],
    collections.deque[Row[int]], collections.OrderedDict[str, Row[int]], collections.defaultdict[str, Row[int]],
    # a class that says itself how it is written, or cannot be read
    ExtendsSerialized[int], ConfiguredRow[int], ExtraRow[int], ClosedRow[int], tuple[OpenPair, Row[int]], OwnSchemaPair, UnreadableRow[int], Unknowable,
    CloakedHeldChild, NewType("Extended", ExtendsRow),
    tuple[ListOf, Row[int]], VariadicRow[int, str], Row[Annotated[int, 5]],
    TaggedRow[int], RefilledRow[str], RefilledChild[str],
]  # fmt: skip
"""What is written as it always was."""
SERIALIZED: list[Any] = [MaskedRow[int], BareRow[Annotated[str, PlainSerializer(str.upper)]], SerializedRow[int]]
"""What is written by its type for its serializer (tests/test_masked_returns.py), not for the key it hides."""


def test_a_key_with_a_qualifier_is_hidden() -> None:
    render = renderer_for(list[QualifiedRow[int]])
    rows = [{"value": 1, "label": "a", "token": "LEAK", "code": "LEAK"}, {"value": 2}]
    assert render(rows) == b'[{"value":1,"label":"a"},{"value":2}]'


@pytest.mark.parametrize(("tp", "typed"), [(tp, True) for tp in TYPED] + [(tp, False) for tp in UNTYPED], ids=str)
def test_a_result_is_typed_only_when_its_type_alone_hides_a_key(tp: Any, typed: bool) -> None:
    assert contains_object_output(tp) is typed
    assert isinstance(renderer_for(tp), JsonRenderer) if typed else renderer_for(tp) is dumps


def test_a_type_that_cannot_be_read_is_refused() -> None:  # a serializer in it would not run
    with pytest.raises(ConfigurationError, match="holds Lost, which cannot be read"):
        renderer_for(tuple[NewType("LostOne", Lost), Row[int]])


@pytest.mark.parametrize("tp", SERIALIZED, ids=str)
def test_a_serializer_makes_a_result_typed_whatever_it_hides(tp: Any) -> None:
    assert not contains_object_output(tp)
    assert isinstance(renderer_for(tp), JsonRenderer)


type NumbersInQuotes = list["Numeric"]
type TreeInQuotes = dict[str, "TreeInQuotes"] | None
type Tuples[*X] = tuple[*X]
type Calls[**P] = Callable[P, int]


@pytest.mark.parametrize(
    "tp",
    [
        Never, NoReturn, LiteralString, list[LiteralString], str | Never, Tuples[int, str], Tuples[int], Tuples, Calls[[int]],
        NumbersInQuotes, TreeInQuotes, ListOf, Callable[[int], str], Callable[..., int],
    ],
    ids=str,
)  # fmt: skip
def test_a_form_that_holds_no_class_is_not_typed(tp: Any) -> None:
    """Some of them Pydantic cannot build: an action that returns one starts all the same."""
    assert not contains_object_output(tp)
    assert renderer_for(tp) is dumps


def test_a_name_that_names_nothing_leaves_a_named_tuple_as_it_was() -> None:
    """Pydantic cannot build it: the app still starts, and a hidden key in it is still sent (docs/limitations.md)."""
    assert renderer_for(Unknowable) is dumps
    assert renderer_for(UnknowableNumbers) is dumps


class CloakedNumbers(NamedTuple):
    number: int


class CloakedNumbersChild(CloakedNumbers):
    registry: ClassVar[dict[str, "NeverDefinedAnywhere"]]  # noqa: F821  # pyright: ignore
    spare: tuple[Plain, int]


def test_an_annotation_in_a_child_of_a_named_tuple_is_no_field() -> None:
    assert not contains_object_output(CloakedNumbersChild)
    assert renderer_for(CloakedNumbersChild)(CloakedNumbersChild(1)) == b"[1]"


# --- a value of another type than the declared one --------------------------------------------------


@dataclass(frozen=True)
class Secretive:
    shown: int
    token: Hidden


class SecretiveModel(BaseModel):
    token: Hidden


class SecretiveEnum(enum.Enum):
    ONE = Secretive(1, "LEAK")


type Nested[X] = dict[str, Nested[X]] | Row[X]

PLAIN: list[Any] = [str, int, float, bool, bytes, None, date, datetime, time, timedelta, Decimal, UUID]
ONE_SAFE: list[Any] = [
    *PLAIN, *(tp | Row[int] for tp in PLAIN if tp is not None), *(list[tp] for tp in PLAIN), *(tuple[tp, ...] for tp in PLAIN),
    *(tuple[tp, int] for tp in PLAIN), *(dict[str, tp] for tp in PLAIN), *(dict[tp, int] for tp in PLAIN),
    *(Mapping[str, tp] for tp in PLAIN), *(Mapping[tp, int] for tp in PLAIN), Row[int], BareRow[int], Numbers, Pair, Holding[int], Holding[Row[int]],
    Number, Renamed, Alias, ListOf[int], Nested[int], Page[int], Page[Row[int]], OffsetPage[int], Row[int] | BareRow[int], int | str | None,
    Annotated[str, Field(max_length=3)],
]  # fmt: skip
"""Each plain type, alone and in each container, and each class that the rule knows."""
_ONE = Secretive(1, "LEAK")
WRONG: list[Any] = [
    _ONE, SecretiveModel(token="LEAK"), SecretiveEnum.ONE, [_ONE], (_ONE,), (_ONE, _ONE), (1, _ONE), [[_ONE]], {_ONE: 1}, {_ONE},
    {"a": _ONE}, {"value": _ONE, "token": "k"}, {"value": 1, "token": "k", "other": _ONE}, {"value": {"value": _ONE}},
    Numbers(cast(Any, _ONE), 1), Holding(_ONE), Holding({"value": _ONE}), Pair(cast(Any, _ONE), 1), Page([_ONE], None),
    Page([{"value": _ONE}], None), Page([], cast(Any, _ONE)), OffsetPage([_ONE], 1, 1, 1, False),
]  # fmt: skip


@pytest.mark.parametrize("tp", ONE_SAFE, ids=str)
def test_a_value_of_another_type_shows_nothing_its_class_hides(tp: Any) -> None:
    """Each type that the rule calls safe is one where Pydantic refuses a wrong value, and never guesses what it is."""
    around: list[tuple[Any, Callable[[Any], Any]]] = [
        (Row[tp], lambda value: {"value": value, "token": "k"}),
        (tuple[tp, Row[int]], lambda value: (value, {"value": 1, "token": "k"})),
        (Page[Holding[tp] | Row[int]], lambda value: Page([Holding(value)], None)),
    ]
    for returned, put in around:
        assert contains_object_output(returned)
        render = renderer_for(returned)
        for value in WRONG:
            try:
                sent = render(put(value))
            except Exception:  # noqa: BLE001, S112  (refused, by Bast or by Pydantic: nothing is sent)
                continue
            assert b"LEAK" not in sent, value
