"""A key marked `exclude=True` in a result class reaches no client, in whatever form the return annotation names the
class (17tnw2bwghf). The app is tests/apps/hidden_keys.py: every hidden value there is `LEAK`."""

import collections
import json
from collections.abc import AsyncIterator, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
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
    cast,
)

import pytest
import typing_extensions
from pydantic import BaseModel, Field, JsonValue, PlainSerializer, PydanticUndefinedAnnotation, RootModel, SerializeAsAny

from bast import OffsetPage, Page, Settings
from bast._context import context, system
from bast.actions import registry
from bast.hooks import get_hooks
from bast.output_types import contains_object_output
from bast.pipeline import run_action
from bast.serialization import JsonRenderer, ResultMismatch, TemplateRenderer, dumps, renderer_for, template_renderer_of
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
    "keyed", "paired", "sequence", "mapping", "optional", "union", "annotated", "alias", "alias_plain", "alias_generic",
    "alias_list", "alias_inside", "alias_later", "new_type", "data", "boxed", "shape", "named_tuple",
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
async def test_exclude_if_a_serializer_and_a_secret_apply(client: TestClient, name: str, via: Via) -> None:
    shown = {"value": 1, "masked": "***", "secret": "**********"}
    answer = (await client.call(name, {}, via=via)).ok()
    assert answer == ([shown] if name == "guarded_pair" else shown)


async def test_a_template_shows_a_record_in_a_generic_row_by_its_visible_fields(client: TestClient) -> None:
    item = (await _template("keep_cloaked_vault"))["item"]
    assert item["title"] == "seen"
    assert "LEAK" not in repr(item) and "code" not in item


def _holding_a_record() -> dict[str, Any]:
    """Forms of a class whose own field, not its argument, is a record."""

    class WithRecord(TypedDict, Generic[T]):
        value: T
        token: Hidden
        customer: Customer

    class PairWithRecord(NamedTuple):
        row: WithRecord[int]

    class RecordPair(NamedTuple):
        row: Plain
        customer: Customer

    later = typing_extensions.TypeAliasType("later", WithRecord[int])
    renamed: Any = NewType("renamed", WithRecord[int])  # pyright: ignore
    now = datetime(2026, 1, 1, tzinfo=UTC)
    made: Any = {"id": 1, "name": "Ada", "email": "a@example.com", "organization_id": 1, "created_at": now, "updated_at": now}
    row = {"value": 1, "token": "x", "customer": Customer(**made)}
    return {
        "generic": (WithRecord[int], row),
        "listed": (list[WithRecord[int]], [row]),
        "alias_later": (later, row),
        "new_type": (renamed, row),
        "named_tuple": (PairWithRecord, PairWithRecord(cast(Any, row))),
        "record_pair": (RecordPair, RecordPair({"value": 1, "token": "x"}, row["customer"])),
        "paged": (Page[WithRecord[int]], Page([row], None)),
    }


@pytest.mark.parametrize("form", ["generic", "listed", "alias_later", "new_type", "named_tuple", "record_pair", "paged"])
def test_a_template_takes_a_record_in_any_form(form: str) -> None:
    tp, value = _holding_a_record()[form]
    render = renderer_for(tp)
    assert isinstance(render, JsonRenderer)
    shown = repr(TemplateRenderer(render)(value))
    assert "'name': 'Ada'" in shown and "<" not in shown  # its fields, never the live record


@EVERY_DOOR
async def test_and_so_does_every_door(client: TestClient, via: Via) -> None:
    item = (await client.call("keep_cloaked_vault", {}, via=via)).ok()["item"]
    assert item["title"] == "seen" and "code" not in item


# --- what does not change ---------------------------------------------------------------------------


async def test_the_graphql_schema_and_the_mcp_tools_do_not_change(client: TestClient) -> None:
    """The two files were written by `main` at 77e29326, before these results were typed."""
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

TYPED: list[Any] = [
    Plain, Row, BareRow, Data, Shape[int], Shape[Row[int]], list[Plain], Plain | None, set[Shape[int]], list[BareRow | int],
    Row[int], Row[Row[int]], BareRow[Row[int]], GuardedRow[int], MaskedRow[int], BareRow[Annotated[str, PlainSerializer(str.upper)]],
    Data[Row[int]], Row[int] | None, Row[int] | str, Annotated[Row[int], "note"], Literal["a"] | Row[int], Row[int] | Data[int],
    list[Row[int]], dict[str, Row[int]], tuple[Row[int], int], tuple[Row[int], ...],
    Sequence[Row[int]], Iterable[Row[int]], Mapping[str, Row[int]], collections.deque[Row[int]],
    collections.OrderedDict[str, Row[int]], collections.defaultdict[str, list[Plain]],
    Alias, AliasOf[int], ListOf[Plain], ListOf[Row[int]], LaterAlias, LaterOf[Plain], Tree, list[Tree],
    Renamed, RenamedList, list[Renamed], Pair, list[Pair], Holding[Plain], Holding[Row[int]],
    Page[Plain], Page[Row[int]], Page[Plain | None], Page[list[Plain]], Page[Pair], OffsetPage[Row[int]],
    OffsetPage[Plain | None], list[Page[Plain]], dict[str, Page[Row[int]]], Page[Plain] | OffsetPage[Plain],
    list[dict[str, tuple[AliasOf[int], ...]]],
]  # fmt: skip
"""What `main` wrote by its declared type before 17tnw2bwghf, and each form of a `TypedDict` that hides or masks a key."""
UNTYPED: list[Any] = [
    Any, None, int, str, datetime, Decimal, dict, list, dict[str, Any], list[int], int | None, Literal["a", "b"],
    JsonValue, list[JsonValue], Numeric, Endless, Number, ListOf[int], LaterOf[int], tuple[int, str], Numbers, Holding,
    Holding[int], collections.namedtuple("Untyped", "a b"), Rooted, RootModel[Plain], list[Rooted],
    Customer, Customer | None, list[Customer], Page, OffsetPage, Page[int], Page[Customer], Page[dict[str, Any]],
    list[Page[Customer]], OffsetPage[Customer | None],
    BareRow[int], list[BareRow[int]], BareRow[BareRow[int]], Page[BareRow[int] | None], Data[int], list[Data[int]],
    NewType("Kept", Data[int]), Page[Data[int] | None], Unknowable,
    tuple[Any, Row[int]], tuple[object, Row[int]], dict | Row[int], list[Any] | Row[int], tuple[T, Row[int]], tuple[Row[int], T], tuple[NewType("LostOne", Lost), Row[int]],
    Customer | Row[int], tuple[SerializeAsAny[Data[int]], Row[int]],
]  # fmt: skip
"""What is written as it always was: nothing in it is hidden by its declared type alone, or something beside is loose."""


@pytest.mark.parametrize(("tp", "typed"), [(tp, True) for tp in TYPED] + [(tp, False) for tp in UNTYPED], ids=str)
def test_a_result_is_typed_only_when_its_type_alone_hides_a_key(tp: Any, typed: bool) -> None:
    assert contains_object_output(tp) is typed
    assert isinstance(renderer_for(tp), JsonRenderer) if typed else renderer_for(tp) is dumps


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


class CloakedHeld(NamedTuple):
    row: Plain


class CloakedHeldChild(CloakedHeld):
    registry: ClassVar[dict[str, "NeverDefinedAnywhere"]]  # noqa: F821  # pyright: ignore


def test_a_field_a_named_tuple_inherits_is_looked_into() -> None:
    assert contains_object_output(CloakedHeldChild)


class UnreadableRow(TypedDict, Generic[T]):
    value: T
    other: "NeverDefinedAnywhere"  # noqa: F821  # pyright: ignore


def test_a_row_whose_keys_cannot_be_read_is_refused() -> None:
    """It may hide one: Bast does not guess that it does not."""
    with pytest.raises(PydanticUndefinedAnnotation):
        renderer_for(UnreadableRow[int])
