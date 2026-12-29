"""A serializer anywhere in an action's return type applies on every door and in a page template (17tnw2bwghq, 17tnw2bwk1a).
The app is tests/apps/masked_returns.py: every value there that must not be sent is `LEAK`."""

import collections
import contextlib
import functools
import importlib
import json
import operator
import re
import sys
import typing
from collections.abc import AsyncIterator, Callable, Collection, Iterable, Iterator, Sequence
from dataclasses import InitVar, dataclass, field
from datetime import date, datetime
from decimal import Decimal
from enum import Enum, Flag
from pathlib import Path
from types import MappingProxyType, ModuleType, SimpleNamespace
from typing import Annotated, Any, ClassVar, Generic, Literal, NamedTuple, Optional, TypedDict, TypeVar, cast
from uuid import UUID

import annotated_types
import pydantic
import pytest
import typing_extensions
from pydantic import (
    AnyUrl,
    BaseModel,
    ConfigDict,
    EncodedStr,
    EncoderProtocol,
    Field,
    Json,
    PlainSerializer,
    RootModel,
    SecretStr,
    SerializeAsAny,
    SkipValidation,
    WrapSerializer,
    computed_field,
    field_serializer,
    field_validator,
    model_serializer,
    with_config,
)
from pydantic.color import Color
from pydantic.networks import IPvAnyAddress
from pydantic._internal._fields import pydantic_general_metadata
from pydantic_core import core_schema

from bast import Page, Settings, masked_results, output_types
from bast._context import context, system
from bast.actions import registry
from bast.errors import ConfigurationError
from bast.hooks import get_hooks
from bast.masked_results import app_serializer, guarded_schema
from bast.mcp.tools import tool_definitions
from bast.serialization import JsonRenderer, ResultMismatch, TemplateRenderer, dumps, renderer_for, template_renderer_of, to_jsonable
from bast.testing import TestClient, Via
from bast.types import ApiMarker, AsString, BigInt, Id, Int32, Int32Spec
from tests.testing.conftest import built_app

T = TypeVar("T")
Masked = Annotated[str, PlainSerializer(lambda value: "***")]
EVERY_DOOR = pytest.mark.parametrize("via", ["rest", "graphql", "tool", "websocket"])


@pytest.fixture
async def client(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[TestClient]:
    async with built_app("tests.apps.masked_returns", ("database", "mcp", "realtime"), tmp_path, settings) as built:
        async with TestClient(built) as c:
            yield c


async def _answers(client: TestClient, forms: Iterable[str], via: Via) -> dict[str, Any]:
    """What each action answers; its error in place of an answer it could not give."""
    answers: dict[str, Any] = {}
    for form in forms:
        result = await client.call(f"show_{form}", {}, via=via)
        answers[form] = result.data if result.error is None else result.error
    return answers


@EVERY_DOOR
async def test_a_serializer_in_the_return_type_applies(client: TestClient, via: Via) -> None:
    from tests.apps.masked_returns import RETURNS

    assert await _answers(client, RETURNS, via) == {form: sent for form, (_, _, sent) in RETURNS.items()}


@EVERY_DOOR
async def test_so_does_one_that_a_filled_generic_class_is_given(client: TestClient, via: Via) -> None:
    from tests.apps.masked_returns import FILLED

    assert await _answers(client, FILLED, via) == {form: sent for form, (_, _, sent) in FILLED.items()}


async def test_a_page_template_gets_what_the_serializer_writes(client: TestClient) -> None:
    from tests.apps.masked_returns import FILLED, RETURNS

    for form, (_, value, _) in {**RETURNS, **FILLED}.items():
        assert "LEAK" not in repr(template_renderer_of(registry[f"show_{form}"])(value)), form


def _fields(client: TestClient) -> dict[str, str]:
    """The type of each action's field in the GraphQL schema."""
    schema = client.app.graphql_schema.as_str()
    query = re.search(r"^type Query \{\n(.*?)\n\}", schema, re.DOTALL | re.MULTILINE)
    assert query is not None
    return {name.lower(): shown for name, shown in re.findall(r"^  show(\w+): (\S+)$", query[1], re.MULTILINE)}


async def test_a_serializer_in_the_return_type_makes_the_result_json_on_graphql(client: TestClient) -> None:
    from tests.apps.masked_returns import RETURNS

    fields = _fields(client)
    assert {form: fields[form.replace("_", "")] for form in RETURNS} == dict.fromkeys(RETURNS, "JSON")


async def test_a_filled_generic_class_keeps_its_graphql_type(client: TestClient) -> None:
    fields = _fields(client)
    assert (fields["box"], fields["boxlisted"], fields["serializedrow"], fields["serializedrows"]) == (
        "JSON", "[JSON!]", "JSON", "[JSON!]",
    )  # fmt: skip


@EVERY_DOOR
async def test_a_child_of_the_declared_class_or_another_object_is_refused(client: TestClient, via: Via) -> None:
    from tests.apps.masked_returns import REFUSED

    assert await _answers(client, REFUSED, via) == dict.fromkeys(REFUSED, "internal_error")


async def test_so_is_one_that_a_page_template_would_get(client: TestClient) -> None:
    from tests.apps.masked_returns import REFUSED

    for form, (_, value, _) in REFUSED.items():
        with pytest.raises(ResultMismatch):
            template_renderer_of(registry[f"show_{form}"])(value)


async def test_the_refusal_names_the_classes_and_never_a_value(client: TestClient, caplog: pytest.LogCaptureFixture) -> None:
    from tests.apps.masked_returns import CHILDREN

    declared, value = CHILDREN["std_hides"]
    message = r"holds a \S*Hides where \S*Parent is declared.* Return a \S*Parent, or declare \S*Hides in the return type$"
    with pytest.raises(ResultMismatch, match=message) as refused:
        JsonRenderer(declared)(value)
    assert "LEAK" not in str(refused.value)
    await client.call("show_std_hides", {}, via="rest")
    assert "LEAK" not in caplog.text


# --- which results are written by their type ---------------------------------------------------------


class Shown(BaseModel):
    value: int


@pytest.mark.parametrize(
    "tp",
    [
        str, list[str], dict[str, Any], Any, None, SecretStr, list[SecretStr], AnyUrl, typing.Sequence[int], Page[int],
        typing.Mapping[str, int],
    ],
    ids=str,
)  # fmt: skip
def test_a_type_with_no_serializer_of_the_apps_is_written_as_it_was(tp: Any) -> None:
    assert renderer_for(tp) is dumps


def test_a_serializer_that_runs_only_in_json_mode_is_refused() -> None:
    json_only = Annotated[str, PlainSerializer(str.upper, when_used="json")]
    for tp in (json_only, list[json_only]):
        with pytest.raises(ConfigurationError, match="JSON mode only"):
            renderer_for(tp)


def test_a_json_only_serializer_around_a_record_is_refused_too(fresh_process: None) -> None:
    from tests.apps.masked_returns import Memo

    for tp in (Annotated[Memo, PlainSerializer(str, when_used="json")], list[Annotated[Memo, PlainSerializer(str, when_used="json")]]):
        with pytest.raises(ConfigurationError, match="JSON mode only"):
            renderer_for(tp)


def test_a_class_with_a_model_serializer_is_not_a_serializer_around_it() -> None:
    @dataclass
    class Written:
        token: str

        @model_serializer
        def write(self) -> Any:
            return "***"

    assert not app_serializer(Written, in_classes=False)
    assert not app_serializer(Page[Written | None])
    with pytest.raises(ConfigurationError, match="second serializer"):
        app_serializer(Annotated[Written, PlainSerializer(str)])


async def test_a_value_that_does_not_match_its_masked_type_saves_nothing(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    from tests.apps.masked_returns import Memo

    for via in ("rest", "graphql", "tool", "websocket"):
        result = await client.call("save_and_mismatch", {}, via=cast(Via, via))
        assert result.error == "internal_error"
        assert "ResultMismatch" in caplog.text and "LEAK" not in caplog.text
        caplog.clear()
    async with context(actor=system("test"), org=None):
        assert await Memo.query().count() == 0


def test_a_class_is_looked_into_only_when_its_instances_do_not_write_themselves(fresh_process: None) -> None:
    from tests.apps.masked_returns import Box, Card, SerializedRow

    @dataclass
    class Writes:
        token: Masked

    class Tree(BaseModel):
        token: Masked
        below: "list[Tree]"

    for tp in (Writes, list[Writes], Page[Writes | None], list[Tree], Page[Tree | None], Box[Card], SerializedRow, list[Path], SecretStr, re.Pattern):
        assert not app_serializer(tp), tp
    for tp in (Box[Masked], Page[Box[Masked] | None], SerializedRow[int], Page[SerializedRow[int]]):
        assert app_serializer(tp), tp
        assert not app_serializer(tp, in_classes=False), tp


# --- what an instance hides is not lost where the result is written by its type -----------------------
# Every value that got out in a review is a case here: the declared type, the value, and what is sent. None is a refusal when
# the result is sent, and `AT_START` is a type that is not on the list, so the app does not start.

AT_START = "at start"


def last_four(value: str) -> str:
    return value[-4:]


type SharedMask = Annotated[str, PlainSerializer(lambda value: "***")]
Hidden = Annotated[str, Field(exclude=True)]


def _is_empty(value: str) -> bool:
    return value == ""


class Colour(Enum):
    RED = "red"


class Colours(Flag):
    RED = 1
    BLUE = 2


class SerializerMark:
    """An `Annotated` item that sets the serializer it is given."""

    def __init__(self, writer: Any) -> None:
        self.writer = writer

    def __get_pydantic_core_schema__(self, source: Any, handler: Any) -> Any:
        return {**handler(source), "serialization": self.writer}


class SelfMasked:
    """A mix-in whose own Pydantic hook masks the class."""

    @classmethod
    def __get_pydantic_core_schema__(cls, source: Any, handler: Any) -> Any:
        schema = handler(source)
        schema["serialization"] = core_schema.plain_serializer_function_ser_schema(lambda value: "***")
        return schema


@dataclass
class Card(Generic[T]):
    item: T
    token: str


@dataclass
class HidingCard(Card[T], Generic[T]):
    token: Hidden


@dataclass
class SharedCard(Card[T], Generic[T]):
    token: SharedMask
    other: SharedMask = "LEAK"


@dataclass
class HookedCard(SelfMasked, Card[T], Generic[T]):
    pass


class StarsEncoder(EncoderProtocol):
    @classmethod
    def decode(cls, data: bytes) -> bytes:
        return data

    @classmethod
    def encode(cls, value: bytes) -> bytes:
        return b"***"

    @classmethod
    def get_json_format(cls) -> Any:
        return "stars"


@dataclass
class EncodedCard(Card[T], Generic[T]):
    token: Annotated[str, EncodedStr(encoder=StarsEncoder)]


@dataclass
class SometimesCard(Generic[T]):
    item: T
    token: Annotated[str, Field(exclude_if=_is_empty)]


@dataclass
class NeverCard(SometimesCard[T], Generic[T]):
    token: Hidden


@dataclass
class SameSometimes(SometimesCard[T], Generic[T]):
    more: int = 1


@dataclass
class ShortCard(Generic[T]):
    item: T
    token: Annotated[str, PlainSerializer(last_four)]


@dataclass
class StrongerCard(ShortCard[T], Generic[T]):
    token: Masked


@dataclass
class SharedParent(Generic[T]):
    item: T
    token: SharedMask


@dataclass
class SharedAdds(SharedParent[T], Generic[T]):
    more: int = 1


class PydanticCard(BaseModel, Generic[T]):
    item: T
    token: str


class PydanticHides(PydanticCard[T], Generic[T]):
    token: str = Field(exclude=True)


class PydanticAdds(PydanticCard[T], Generic[T]):
    more: int = 1


@dataclass
class StrippedCard(Generic[T]):
    item: T
    token: Annotated[str, PlainSerializer(str.strip)]


@dataclass
class MaskedStripped(StrippedCard[T], Generic[T]):
    @field_serializer("token")
    def write(self, value: str) -> str:
        return "***"


@dataclass(frozen=True)
class Frozen:
    value: int


@dataclass(frozen=True)
class HidingFrozen(Frozen):
    value: Annotated[int, Field(exclude=True)]


@dataclass
class Holding(Generic[T]):
    item: T
    held: set[Frozen]


class RootCard(RootModel[T], Generic[T]):
    pass


class RootMasks(RootCard[T], Generic[T]):
    @field_serializer("root")
    def write(self, value: Any) -> str:
        return "hidden"


class WrappedRow(TypedDict, Generic[T]):
    item: T
    rest: Any

    @field_serializer("rest", mode="wrap")  # type: ignore[misc]
    def write(self, value: Any, handler: Any) -> Any:
        return handler(value)


@dataclass
class Holder(Generic[T]):
    item: T
    cache: Annotated[Any, Field(exclude=True)] = None


@dataclass
class Whole:
    value: int
    token: Hidden = "LEAK"
    code: Masked = "LEAK"


class WholeModel(BaseModel):
    value: int
    token: str = Field(default="LEAK", exclude=True)
    code: Masked = "LEAK"


class JsonMasked(BaseModel):
    code: Annotated[str, PlainSerializer(lambda value: "***", when_used="json")] = "LEAK"


class PairWithAny(NamedTuple):
    item: Masked
    rest: Any


@dataclass
class Helped(Generic[T]):
    kept: ClassVar[int] = 4
    item: T
    code: str = "seenLEAK"

    @classmethod
    def cut(cls) -> int:
        return cls.kept

    @field_serializer("code")
    @classmethod
    def shorten(cls, value: str) -> str:
        return value[: cls.cut()]


@dataclass
class HelpedLess(Helped[T], Generic[T]):
    kept: ClassVar[int] = 0


@dataclass
class HelpedAdds(Helped[T], Generic[T]):
    more: int = 1


class Trimmed(BaseModel, Generic[T]):
    item: T
    code: str = "seenLEAK"

    @field_serializer("code")
    @classmethod
    def shorten(cls, value: str) -> str:
        return value[:4]


class TrimmedAdds(Trimmed[T], Generic[T]):
    more: int = 1


@dataclass
class Flagged(Generic[T]):
    item: T
    token: str

    @field_serializer("token")
    @classmethod
    def write(cls, value: str) -> str:
        return "***" if getattr(cls, "secret", False) else value


@dataclass
class FlaggedChild(Flagged[T], Generic[T]):
    secret: ClassVar[bool] = True


class Setting(BaseModel, Generic[T]):
    item: T
    token: str = Field(default="LEAK", description="shown")

    @field_serializer("token")
    @classmethod
    def write(cls, value: str) -> str:
        return "***" if cls.model_fields["token"].description == "secret" else value


class SettingChild(Setting[Masked]):
    token: str = Field(default="LEAK", description="secret")


@dataclass
class InnerHook(Card[T], Generic[T]):
    @classmethod
    def __get_pydantic_core_schema__(cls, source: Any, handler: Any) -> Any:
        schema = handler(source)
        inner = schema
        while inner["type"] == "definitions":
            inner = inner["schema"]
        writer = core_schema.plain_serializer_function_ser_schema(lambda value: {"item": "***"})
        inner["schema"] = {**inner["schema"], "serialization": writer}
        return schema


WHOLE = {"value": 1, "code": "***"}


@dataclass
class Unrelated:
    """No child of `Card`, with the same field names."""

    item: str
    token: Hidden


class UnrelatedModel(BaseModel):
    item: str
    token: str = Field(exclude=True)


@dataclass
class Token:
    token: str


@dataclass
class HiddenToken:
    token: Hidden


class TwoKeys(TypedDict):
    first: Masked
    second: str


class BothMasked(TypedDict):
    first: Masked
    second: Masked


class OneKey(TypedDict):
    first: Masked


@with_config(ConfigDict(extra="allow"))
class OpenRow(TypedDict, Generic[T]):
    item: T


AS_WRITTEN = WrapSerializer(lambda value, handler: handler(value))


def as_it_is(value: Any, handler: Any) -> Any:
    return value


class FirstMasked(TypedDict):
    kind: Literal["a"]
    token: Masked


class SecondShown(TypedDict):
    kind: Literal["b"]
    token: str


class SecondMasked(TypedDict):
    kind: Literal["b"]
    token: Masked


class FirstShown(TypedDict):
    kind: Literal["a"]
    token: str


@dataclass
class Places(Generic[T]):
    """One field for each kind of place that a child can declare anew."""

    item: T
    pair: tuple[T, str] = cast(Any, ("seen", "LEAK"))
    row: TwoKeys = field(default_factory=lambda: TwoKeys(first="LEAK", second="LEAK"))
    box: Card[str] = field(default_factory=lambda: Card("LEAK", "LEAK"))
    page: Page[str] = field(default_factory=lambda: Page(["LEAK"], None))
    either: str | int = "LEAK"


@dataclass
class LoosePlaces(Generic[T]):
    """The same, of types that are not on the list."""

    item: T
    skipped: SkipValidation[str] = "LEAK"
    wrapped: Annotated[Any, WrapSerializer(as_it_is, return_type=str)] = "LEAK"
    member: FirstMasked | SecondShown = field(default_factory=lambda: SecondShown(kind="b", token="LEAK"))


@dataclass
class OtherPair(Places[T], Generic[T]):
    pair: tuple[T, Masked] = cast(Any, ("seen", "LEAK"))


@dataclass
class OtherKey(Places[T], Generic[T]):
    row: BothMasked = field(default_factory=lambda: BothMasked(first="LEAK", second="LEAK"))  # pyright: ignore


@dataclass
class FewerKeys(Places[T], Generic[T]):
    row: OneKey = field(default_factory=lambda: cast(Any, TwoKeys(first="LEAK", second="LEAK")))  # pyright: ignore


@dataclass
class MaskedBox(Places[T], Generic[T]):
    box: Card[Masked] = field(default_factory=lambda: Card("LEAK", "LEAK"))


@dataclass
class MaskedPage(Places[T], Generic[T]):
    page: Page[Masked] = field(default_factory=lambda: Page(["LEAK"], None))


@dataclass
class MaskedEither(Places[T], Generic[T]):
    either: Masked | int = "LEAK"


@dataclass
class MaskedSkipped(LoosePlaces[T], Generic[T]):
    skipped: SkipValidation[Masked] = "LEAK"


@dataclass
class MaskedWrapped(LoosePlaces[T], Generic[T]):
    wrapped: Annotated[Any, WrapSerializer(as_it_is, return_type=Masked)] = "LEAK"


@dataclass
class OtherMember(LoosePlaces[T], Generic[T]):
    member: SecondMasked | FirstShown = field(default_factory=lambda: SecondMasked(kind="b", token="LEAK"))  # pyright: ignore


@dataclass
class SamePlaces(Places[T], Generic[T]):
    """Declares each field again as it was, or narrower."""

    pair: tuple[T, str] = cast(Any, ("LEAK", "seen"))
    row: TwoKeys = field(default_factory=lambda: TwoKeys(first="LEAK", second="seen"))
    box: Card[str] = field(default_factory=lambda: Card("seen", "seen"))
    page: Page[str] = field(default_factory=lambda: Page(["seen"], None))
    either: str = "seen"  # pyright: ignore


@dataclass
class Inner(Generic[T]):
    item: T
    inner: Token


@dataclass
class OtherInner(Inner[T], Generic[T]):
    inner: HiddenToken  # pyright: ignore


class Whichever(BaseModel, Generic[T]):
    model_config = ConfigDict(polymorphic_serialization=True)
    item: T
    token: str = "seen"


class GenericChild(Whichever[T], Generic[T]):
    token: str = Field(default="LEAK", exclude=True)


class RealChild(Whichever[Masked]):
    token: str = Field(default="LEAK", exclude=True)


class Shortened:
    """A mark that builds its function anew for each field."""

    def __init__(self, length: int) -> None:
        self.length = length

    def __get_pydantic_core_schema__(self, source: Any, handler: Any) -> Any:
        length = self.length
        writer = core_schema.plain_serializer_function_ser_schema(lambda value: value[:length])
        return {**handler(source), "serialization": writer}


@dataclass
class Rebuilt(Generic[T]):
    kept: ClassVar[int] = 4
    item: T
    note: Annotated[str, Shortened(4)] = "seenLEAK"
    code: str = "seenLEAK"

    @field_serializer("code")
    @classmethod
    def shorten(cls, value: str) -> str:
        return value[: cls.kept]


@dataclass
class RebuiltAdds(Rebuilt[T], Generic[T]):
    more: int = 1


@dataclass
class RebuiltDefault(Rebuilt[T], Generic[T]):
    code: str = "more"


@dataclass
class RebuiltShorter(Rebuilt[T], Generic[T]):
    note: Annotated[str, Shortened(2)] = "seenLEAK"


@dataclass
class RebuiltKeepsLess(Rebuilt[T], Generic[T]):
    kept: ClassVar[int] = 0


class Agreeing(str):
    __hash__ = str.__hash__

    def __eq__(self, other: object) -> bool:
        return True


@dataclass(slots=True)
class LikeABuiltin:
    item: str
    token: Hidden


LikeABuiltin.__module__ = "builtins"


def _loops() -> Any:
    loop: Any = Holder("LEAK")
    loop.cache = loop
    return loop


GUARDED: dict[str, tuple[Any, Any, Any]] = {
    # a child of a declared class
    "a shared alias": (Card[Masked], SharedCard("LEAK", "LEAK"), None),
    "a hook of its own": (Card[Masked], HookedCard("LEAK", "LEAK"), None),
    "an encoder of the app's": (Card[Masked], EncodedCard("LEAK", "LEAK"), None),
    "never for sometimes": (SometimesCard[Masked], NeverCard("LEAK", "LEAK"), None),
    "the same sometimes": (SometimesCard[Masked], SameSometimes("LEAK", ""), None),
    "a stronger mask": (ShortCard[Masked], StrongerCard("LEAK", "LEAK"), None),
    "an alias that also fills": (SharedParent[SharedMask], SharedAdds("LEAK", "LEAK"), None),
    "a Pydantic child": (Page[PydanticCard[Masked] | None], Page([PydanticHides[Masked](item="LEAK", token="LEAK")], None), None),
    "an unfilled Pydantic child": (
        Page[PydanticCard[Masked] | None], Page([PydanticHides(item="LEAK", token="LEAK")], None), None,
    ),
    "a Pydantic child that adds": (Page[PydanticCard[Masked] | None], Page([PydanticAdds[Masked](item="LEAK", token="seen")], None), None),
    "a root model": (Page[RootCard[Masked] | None], Page([RootMasks[str]("LEAK")], None), AT_START),
    "in a generator": (Iterable[Card[Masked]], (card for card in [HidingCard("LEAK", "LEAK")]), AT_START),
    "declared elsewhere": (
        tuple[Card[Masked], HidingCard[Masked]], (HidingCard("LEAK", "LEAK"), HidingCard("LEAK", "LEAK")), None,
    ),
    "where it is declared": (
        tuple[Card[Masked], HidingCard[Masked]], (Card("LEAK", "seen"), HidingCard("LEAK", "LEAK")),
        [{"item": "***", "token": "seen"}, {"item": "***"}],
    ),
    "another default": (Rebuilt[Masked], RebuiltDefault("LEAK"), AT_START),
    "in a union": (Card[Masked] | int, HidingCard("LEAK", "LEAK"), None),
    "in a union that has it": (Card[Masked] | HidingCard[Masked], HidingCard("LEAK", "LEAK"), {"item": "***"}),
    "a class method that reads another value through another": (Helped[Masked], HelpedLess("LEAK"), None),
    "a class method": (Helped[Masked], HelpedAdds("LEAK"), None),
    "a class method, Pydantic": (Page[Trimmed[Masked] | None], Page([TrimmedAdds[Masked](item="LEAK")], None), None),
    "a class method that reads what only the child has": (Flagged[Masked], FlaggedChild("LEAK", "LEAK"), None),
    "a class method that reads the settings of a field": (Page[Setting[Masked] | None], Page([SettingChild(item="LEAK")], None), None),
    "a hook between the class and its fields": (Card[Masked], InnerHook("LEAK", "LEAK"), None),
    "another filling": (Page[PydanticCard[Masked] | None], Page([PydanticCard[int](item=1, token="LEAK")], None), None),
    "not filled": (
        Page[PydanticCard[Masked] | None], Page([PydanticCard(item="LEAK", token="seen")], None),
        {"items": [{"item": "***", "token": "seen"}], "next_cursor": None},
    ),
    # a class that is no child, and a child whose field hides more in some place of it
    "no child": (Card[Masked], Unrelated("LEAK", "LEAK"), None),
    "a class that says it is a builtin": (Card[Masked], LikeABuiltin("LEAK", "LEAK"), None),
    "no child in a page": (Page[Card[Masked]], Page([Unrelated("LEAK", "LEAK")], None), None),
    "no child, Pydantic": (Page[PydanticCard[Masked] | None], Page([UnrelatedModel(item="LEAK", token="LEAK")], None), None),
    "no child in a field": (Inner[Masked], OtherInner("LEAK", HiddenToken("LEAK")), None),
    "a generic child for a polymorphic one": (Page[Whichever[Masked] | None], Page([GenericChild[Masked](item="LEAK")], None), None),
    "a real polymorphic child": (
        Page[Whichever[Masked] | None], Page([RealChild(item="LEAK")], None), {"items": [{"item": "***"}], "next_cursor": None},
    ),
    "a plain object": (Page[PydanticCard[Masked] | None], Page([cast(Any, SimpleNamespace(item="LEAK", token="LEAK"))], None), None),
    "a dict": (Card[Masked], cast(Any, {"item": "LEAK", "token": "LEAK"}), None),
    "a class": (Card[Masked], cast(Any, HidingCard), None),
    "another item of a tuple": (Places[Masked], OtherPair("LEAK"), None),
    "another key": (Places[Masked], OtherKey("LEAK"), None),
    "fewer keys": (Places[Masked], FewerKeys("LEAK"), None),
    "a class that is filled": (Places[Masked], MaskedBox("LEAK"), None),
    "a page that is filled": (Places[Masked], MaskedPage("LEAK"), None),
    "what a library mark is around": (LoosePlaces[Masked], MaskedSkipped("LEAK"), AT_START),
    "what a wrapping serializer returns": (LoosePlaces[Masked], MaskedWrapped("LEAK"), AT_START),
    "another member of a union": (LoosePlaces[Masked], OtherMember("LEAK"), AT_START),
    "a serializer after the mark": (Annotated[str, cast(Any, SerializeAsAny)(), PlainSerializer(last_four)], "seen", AT_START),
    "a member of a union": (Places[Masked], MaskedEither("LEAK"), None),
    "the same places": (Places[Masked], SamePlaces("LEAK"), None),
    "a function made anew": (Rebuilt[Masked], RebuiltAdds("LEAK"), AT_START),
    "made with another value": (Rebuilt[Masked], RebuiltShorter("LEAK"), AT_START),
    "a class method that reads another value": (Rebuilt[Masked], RebuiltKeepsLess("LEAK"), AT_START),
    "beside a mask": (StrippedCard[Masked], MaskedStripped("LEAK", " LEAK "), None),
    "in a set": (Holding[Masked], Holding("LEAK", {Frozen(1)}), AT_START),
    "a child in a set": (Holding[Masked], Holding("LEAK", {HidingFrozen(1)}), AT_START),
    "a list for a set": (Holding[Masked], Holding("LEAK", cast(Any, [Frozen(1)])), AT_START),
    # a value that is not sent is not looked at
    "in an excluded field": (Holder[Masked], Holder("LEAK", HidingCard("LEAK", "LEAK")), {"item": "***"}),
    "a loop in an excluded field": (Holder[Masked], _loops(), {"item": "***"}),
    # a wrapping serializer, whose handler writes the same place
    "a wrapped child": (Annotated[Card[Masked], AS_WRITTEN], HidingCard("LEAK", "LEAK"), None),
    "a wrapped class": (Annotated[Card[Masked], AS_WRITTEN], Card("LEAK", "seen"), {"item": "***", "token": "seen"}),
    "a wrapped literal": (tuple[Masked, Annotated[Literal["a"], AS_WRITTEN]], ("LEAK", Whole(1)), None),
    "wrapped twice": (Annotated[list[Annotated[int, AS_WRITTEN]], AS_WRITTEN], [Whole(1)], None),
    "a wrapped any": (Annotated[Any, AS_WRITTEN], Whole(1), AT_START),
    "a wrapped any in a page": (Page[Annotated[Any, AS_WRITTEN]], Page([Whole(1)], None), AT_START),
    "a wrapped field": (WrappedRow[Masked], {"item": "LEAK", "rest": Whole(1)}, AT_START),
    # a type that Pydantic writes as text
    "an address": (tuple[Masked, IPvAnyAddress], ("LEAK", Whole(1)), AT_START),
    "a color": (tuple[Masked, Color], ("LEAK", Whole(1)), AT_START),
    "a big number": (tuple[Masked, BigInt], ("LEAK", Whole(1)), AT_START),
    # an instance where the type is loose
    "any": (tuple[Masked, Any], ("LEAK", Whole(1)), AT_START),
    "any model": (tuple[Masked, Any], ("LEAK", WholeModel(value=1)), AT_START),
    "any list": (tuple[Masked, Any], ("LEAK", [Whole(1), {"a": Whole(1)}]), AT_START),
    "object": (tuple[Masked, object], ("LEAK", Whole(1)), AT_START),
    "bare list": (tuple[Masked, list], ("LEAK", [Whole(1)]), AT_START),  # type: ignore[type-arg]
    "dict of any": (dict[Masked, Any], {"LEAK": Whole(1)}, AT_START),
    "named tuple": (PairWithAny, PairWithAny("LEAK", Whole(1)), AT_START),
    "wrapped dict": (Annotated[dict[str, Any], WrapSerializer(lambda value, write: write(value))], {"a": Whole(1)}, AT_START),
    "bare sequence": (tuple[Masked, typing.Sequence], ("LEAK", [Whole(1)]), AT_START),  # type: ignore[type-arg]
    "serialize as any": (Page[SerializeAsAny[Whole] | Masked], Page([Whole(1)], None), AT_START),
    "what a serializer returns": (Annotated[str, PlainSerializer(lambda value: Whole(1))], "LEAK", WHOLE),
    "a key that is not declared": (OpenRow[Masked], {"item": "LEAK", "more": Whole(1)}, AT_START),
    "bare json": (tuple[Masked, cast(Any, Json)], ("LEAK", Whole(1)), AT_START),
    "an iterator": (tuple[Masked, Any], ("LEAK", iter([Whole(1)])), AT_START),
    "a mapping": (tuple[Masked, Any], ("LEAK", MappingProxyType({"a": Whole(1)})), AT_START),
    "an object": (tuple[Masked, Any], ("LEAK", SimpleNamespace(a=Whole(1))), AT_START),
    "plain values": (tuple[Masked, Any], ("LEAK", [UUID(int=1), Colour.RED]), AT_START),
    # an `Iterable` takes a list, and no iterator, which could be read only once
    "a generator": (Iterable[Masked], (text for text in ["LEAK"]), AT_START),
    "a generator in any": (tuple[Masked, Any], ("LEAK", (text for text in ["LEAK"])), AT_START),
    "a list": (Iterable[Masked], ["LEAK"], AT_START),
    "a list in a field": (Holder[Iterable[Masked]], Holder(["LEAK"]), AT_START),
    "a model for a list": (tuple[Masked, Iterable[Any]], ("LEAK", cast(Any, WholeModel(value=1))), AT_START),
    "text for a list": (Iterable[Masked], "LEAK", AT_START),
    # the value that a `Literal` declares, and no other
    "literal": (dict[Literal["a", 1], tuple[Masked, Literal["a", 1, None]]], {"a": ("LEAK", 1), 1: ("LEAK", None)},
                {"a": ["***", 1], "1": ["***", None]}),
    "an enum's literal": (tuple[Masked, Literal[Colour.RED]], ("LEAK", Colour.RED), ["***", "red"]),
    "the value of an enum's literal": (tuple[Masked, Literal[Colour.RED]], ("LEAK", "red"), ["***", "red"]),
    "text that says it is equal": (tuple[Masked, Literal["a"]], ("LEAK", Agreeing("LEAK")), None),
    "another literal": (tuple[Masked, Literal["a"]], ("LEAK", "LEAK"), None),
    "an object for a literal": (tuple[Masked, Literal["a"] | None], ("LEAK", Whole(1)), None),
    # serializers that are not functions, and Pydantic's own around the app's
    "format": (Annotated[str, SerializerMark(core_schema.format_ser_schema(".1s", when_used="always"))], "LEAK", AT_START),
    "app encoder": (Annotated[str, EncodedStr(encoder=StarsEncoder)], "LEAK", AT_START),
}  # fmt: skip


@pytest.mark.parametrize("case", GUARDED)
def test_what_an_instance_hides_is_hidden_or_the_result_is_refused(case: str) -> None:
    declared, value, sent = GUARDED[case]
    if sent is AT_START:
        with pytest.raises(ConfigurationError, match="beside a serializer"):
            renderer_for(declared)
        return
    render = renderer_for(declared)
    template = TemplateRenderer(cast(JsonRenderer, render))
    if sent is None:
        with pytest.raises(ResultMismatch) as refused:
            render(value)
        assert "LEAK" not in str(refused.value)
        with pytest.raises(ResultMismatch):
            template(value)
    else:
        assert json.loads(render(value)) == sent
        assert "LEAK" not in repr(template(value))


def test_what_a_serializer_returns_is_written_as_where_no_type_is_declared() -> None:
    returned = Annotated[str, PlainSerializer(lambda value: [JsonMasked(), {"a": Whole(1)}, Decimal("1.50")])]
    assert json.loads(renderer_for(returned)("LEAK")) == [{"code": "***"}, {"a": WHOLE}, "1.50"]


def test_a_refused_child_is_named_however_deep_it_sits() -> None:
    held = Holder(Holder(Inner("LEAK", cast(Any, HiddenToken("LEAK")))))
    with pytest.raises(ResultMismatch, match="holds a HiddenToken where Token is declared"):
        renderer_for(Holder[Holder[Inner[Masked]]])(held)


def test_a_real_child_of_a_polymorphic_class_is_the_one_exception() -> None:
    """Pydantic writes it by its own class. (`RealChild` in `GUARDED` is sent; so is no child of any other class.)"""
    sent = renderer_for(Page[Whichever[Masked] | None])(Page([RealChild(item="LEAK")], None))
    assert sent == b'{"items":[{"item":"***"}],"next_cursor":null}'
    with pytest.raises(ResultMismatch, match="holds a TrimmedAdds"):
        renderer_for(Page[Trimmed[Masked] | None])(Page([TrimmedAdds[Masked](item="LEAK")], None))


def test_a_value_of_no_class_is_no_child() -> None:
    for value in ("LEAK", {"item": "LEAK"}, ["LEAK"], 5):
        with pytest.raises(ResultMismatch, match=f"holds a {type(value).__name__} where Card is declared") as refused:
            renderer_for(Card[Masked])(value)
        assert "LEAK" not in str(refused.value)


type Money = Annotated[int, PlainSerializer(lambda value: f"${value}")]


@dataclass
class Price:
    amount: Money
    tax: Money


@dataclass
class Order:
    name: str
    price: Price


def test_a_mask_shared_inside_a_class_is_not_around_it() -> None:
    """Pydantic keeps the schema of an alias that is used twice beside the class, not in it."""
    for tp in (Order, list[Order], Page[Order], Page[Order | None]):
        assert not app_serializer(tp, in_classes=False), tp
    assert not app_serializer(Page[Order | None])
    assert app_serializer(tuple[Money, Money, Order], in_classes=False)


class Checked:
    """A mark that only validates."""

    def __get_pydantic_core_schema__(self, source: Any, handler: Any) -> Any:
        return handler(source)


class Unknown(Generic[T]):
    """A class that Pydantic does not know."""


Bound = TypeVar("Bound", bound=Masked)
Number = TypeVar("Number", bound=int)


class RowWithSerializer(TypedDict, Generic[T]):
    item: T
    token: str

    @field_serializer("token")  # type: ignore[misc]
    def write(self, value: str) -> str:
        return "***"


class MaskedText(str):
    @classmethod
    def __get_pydantic_core_schema__(cls, source: Any, handler: Any) -> Any:
        return core_schema.str_schema(serialization=core_schema.plain_serializer_function_ser_schema(lambda value: "***"))


type Unlisted[X] = Collection[X]
type UnlistedIn[X] = list[Unlisted[X]]
type AsAny[X] = SerializeAsAny[X]
type Spread[X] = tuple[int, *tuple[X, ...]]
type Rest[*X] = tuple[int, *X]
type Unread = list["Nowhere"]
type Family = dict[str, "Family"] | int
type Growing[X] = list[Growing[tuple[X, X]] | X]
type Same[X] = X
type Nested[X] = tuple[X, Nested[X] | None]
OldAlias = typing_extensions.TypeAliasType("OldAlias", Collection[T], type_params=(T,))  # pyright: ignore


class BoundRow(TypedDict, Generic[Bound]):
    item: Bound


class RowOfUnlisted(TypedDict, Generic[T]):
    item: Collection[T]


class RowAsAny(TypedDict, Generic[T]):
    item: SerializeAsAny[T]


class PairOf(NamedTuple, Generic[T]):
    item: T


class WithAny(BaseModel, Generic[T]):
    item: T
    meta: dict[str, Any] = {}


class Deep(BaseModel):
    below: WithAny[int]


class Open(BaseModel, Generic[T]):
    model_config = ConfigDict(extra="allow")
    item: T


class Wrapped(BaseModel, Generic[T]):
    item: T

    @field_serializer("item")
    def write(self, value: Any) -> Any:
        return value


class WrappedAll(BaseModel, Generic[T]):
    item: T

    @field_serializer("*", mode="wrap")
    def write(self, value: Any, handler: Any) -> Any:
        return handler(value)


class WroteWhole(BaseModel, Generic[T]):
    item: T

    @model_serializer
    def write(self) -> Any:
        return {"item": self.item}


class Validated(BaseModel, Generic[T]):
    item: T
    other: str = ""

    @field_validator("other", mode="plain")
    @classmethod
    def check(cls, value: Any) -> Any:
        return value


class Marked(BaseModel, Generic[T]):
    item: T
    other: Json[int] = 1


class Tagged(BaseModel, Generic[T]):
    item: T
    other: FirstShown | SecondShown = Field(discriminator="kind")


class MarkedAny(BaseModel, Generic[T]):
    item: SerializeAsAny[T]


@dataclass
class OfParent(Card[Masked]):
    """Pydantic does not give `item` the serializer that fills in the parent."""


class RowOfParent(BoundRow[Masked]):
    pass


class Computed(BaseModel, Generic[T]):
    item: T

    @computed_field
    @property
    def rest(self) -> Any:
        return self.item


@pydantic.dataclasses.dataclass
class ComputedCard(Generic[T]):
    item: T

    @computed_field
    @property
    def rest(self) -> Any:
        return self.item


class Grouped(annotated_types.GroupedMetadata):
    """One mark that stands for several."""

    def __iter__(self) -> Iterator[Any]:
        yield PlainSerializer(lambda value: "***")


@dataclass
class Branch(Generic[T]):
    item: T
    below: "list[Branch[T]]" = field(default_factory=lambda: [])


class ModelBranch(BaseModel, Generic[T]):
    item: T
    below: "list[ModelBranch[T]]" = []


@dataclass
class Started(Generic[T]):
    item: T
    started: InitVar[Any] = None


class Later(BaseModel, Generic[T]):
    item: T
    row: "LaterRow | None" = None


class LaterRow(BaseModel):
    value: int = 1


def returns_masked(value: Any) -> Masked:
    return value


NewMask = typing.NewType("NewMask", Masked)  # pyright: ignore
NewQuotedMask = typing.NewType("NewQuotedMask", "Masked")  # pyright: ignore
NamedMask = typing_extensions.TypeAliasType("NamedMask", Masked)
class MaskedByField(BaseModel):
    token: Masked


class OwnWriter(BaseModel):
    token: str

    @model_serializer
    def write(self) -> dict[str, str]:
        return {"token": "***"}


class OwnWriterChild(OwnWriter):
    more: int = 1


@dataclass
class OwnWriterData:
    token: str

    @model_serializer(mode="wrap")
    def write(self, handler: Any) -> dict[str, str]:
        return {"token": "***"}


@dataclass
class OwnWriterDataChild(OwnWriterData):
    more: int = 1


class OwnWriterBox(BaseModel, Generic[T]):
    item: T

    @model_serializer
    def write(self) -> dict[str, str]:
        return {"item": "***"}


class OwnWriterBoxChild(OwnWriterBox[T], Generic[T]):
    more: int = 1


class OwnWriterRow(TypedDict):
    first: str

    @model_serializer  # type: ignore[misc]
    def write(self: Any) -> dict[str, Any]:
        return dict(self)


class OwnWriterRowChild(OwnWriterRow):
    more: int


class OwnWriterRowOf(TypedDict, Generic[T]):
    first: T

    @model_serializer  # type: ignore[misc]
    def write(self: Any) -> dict[str, Any]:
        return dict(self)


OwnWriterAlias = typing_extensions.TypeAliasType("OwnWriterAlias", OwnWriter)
MaskedList = typing_extensions.TypeAliasType("MaskedList", list[Masked])

OFF_THE_LIST: dict[str, tuple[Any, str]] = {
    # a type that is not on the list, and where it is
    "any": (tuple[Masked, Any], r"Any, in item 2 of a tuple\b"),
    "bare list": (tuple[Masked, list], r"list, in item 2 of a tuple\b"),  # type: ignore[type-arg]
    "any in a field": (WithAny[Masked], r"Any, in the values of a dict in WithAny\[.*\]\.meta\b"),
    "any in a class beside a mask": (tuple[Masked, Deep], r"Any, in the values of a dict in WithAny\[int\]\.meta\b"),
    "unknown": (Collection[Masked], "Collection.*Declare a list"),
    "unknown in a list": (list[Collection[Masked]], "Collection.*, in the items of a list"),
    "beside one that applies": (tuple[Masked, Collection[Masked]], "Collection"),
    "class of the app's": (Unknown[Masked], "Unknown"),
    "row": (Collection[RowWithSerializer[int]], "Collection"),
    "row of masks": (Collection[TwoKeys], "Collection"),
    "text with a hook": (Collection[MaskedText], "Collection"),
    "text with a hook alone": (MaskedText, "MaskedText"),
    "a mark with a hook": (Annotated[str, SerializerMark(core_schema.plain_serializer_function_ser_schema(last_four))], "SerializerMark"),
    "a mark that stands for several": (Annotated[str, Grouped()], "Grouped"),
    "a mark that stands for several, in a list": (list[Annotated[str, Grouped()]], "Grouped"),
    "filled class": (Collection[Holder[Masked]], "Collection"),
    "sequence": (Sequence[Masked], "Sequence.*Declare a list"),
    "deque": (collections.deque[Masked], "deque"),
    "default dict": (collections.defaultdict[str, Masked], "defaultdict"),
    "named tuple": (PairWithAny, "PairWithAny.*Declare a dataclass"),
    "generic named tuple": (PairOf[Masked], "PairOf"),
    "unpacked": (tuple[int, *tuple[Masked, ...]], "tuple"),
    "unpacked beside one that applies": (tuple[Masked, *tuple[Masked, ...]], "tuple"),
    "Unpack": (tuple[int, typing.Unpack[tuple[Masked, ...]]], "Unpack|tuple"),  # noqa: UP044
    "type variable": (list[Bound], "Bound.*, in the items of a list"),  # type: ignore[valid-type]
    "serialize as any": (SerializeAsAny[Masked], "SerializeAsAny"),
    "serialize a list as any": (list[SerializeAsAny[list[Masked]]], "SerializeAsAny"),
    "serialize a row as any": (SerializeAsAny[RowWithSerializer[int]], "SerializeAsAny"),
    "a name that names nothing": (list["Nowhere"] | Masked, "Nowhere"),  # type: ignore[name-defined]  # noqa: F821
    "a big number": (tuple[Masked, BigInt], "BigInt"),
    "a flag, whose value may be two of its members": (tuple[Masked, Colours], "Colours"),
    "a pattern": (tuple[Masked, re.Pattern[str]], "Pattern"),
    "a secret": (tuple[Masked, SecretStr], "SecretStr"),
    "extra fields": (Open[Masked], "extra"),
    "extra keys": (OpenRow[Masked], "extra"),
    "a root model": (RootCard[Masked], "RootCard"),
    "a computed field": (Computed[Masked], r"Any, in Computed\[.*\]\.rest"),
    "a computed field of a dataclass": (ComputedCard[Masked], r"Any, in ComputedCard\.rest"),
    "a validator in place of the type": (Validated[Masked], "Validated"),
    "a mark that a model takes out": (Marked[Masked], r"Json on int, in Marked\[.*\]\.other"),
    "a tag that a model takes out": (Tagged[Masked], r"in Tagged\[.*\]\.other"),
    "as any that a model takes out": (MarkedAny[Masked], "SerializeAsAny"),
    "a parent's type variable": (OfParent, r"T, in OfParent\.item"),
    "a parent's type variable in a list": (list[RowOfParent], r"Bound, in RowOfParent\.item"),
    "a class in a set": (tuple[Masked, set[Frozen]], "Frozen.*Declare a list"),
    "a class in a key": (dict[Frozen, Masked], "Frozen"),
    "a tagged union": (tuple[Masked, Annotated[FirstShown | SecondShown, Field(discriminator="kind")]], "Field"),
    # aliases are resolved first
    "alias": (Unlisted[Masked], "Collection"),
    "alias in a list": (list[Unlisted[Masked]], "Collection"),
    "alias in an alias": (UnlistedIn[Masked], "Collection"),
    "old alias": (OldAlias[Masked], "Collection"),
    "alias as any": (AsAny[Masked], "SerializeAsAny"),
    "alias unpacked": (Spread[Masked], "tuple"),
    "alias of any number": (Rest[Masked, int], "tuple|Unpack|Rest"),
    "alias that grows": (Growing[Masked], "Growing.*(grows|deep)"),
    "row of unlisted": (RowOfUnlisted[Masked], r"Collection.*, in RowOfUnlisted\.item"),
    "row as any": (RowAsAny[Masked], "SerializeAsAny"),
    # one serializer for each value
    "two": (Annotated[Masked, WrapSerializer(as_it_is)], "second serializer"),
    "two, both plain": (Annotated[Masked, PlainSerializer(last_four)], "second serializer"),
    "two, by a new type": (Annotated[NewMask, WrapSerializer(as_it_is)], "second serializer"),
    "two, by an alias": (Annotated[SharedMask, WrapSerializer(as_it_is)], "second serializer"),
    "two, by a filled alias": (Annotated[Same[Masked], WrapSerializer(as_it_is)], "second serializer"),
    "two, by a union": (Annotated[Masked | None, WrapSerializer(as_it_is)], "second serializer"),
    "two, by a field": (Wrapped[Masked], "second serializer"),
    "two, by every field": (WrappedAll[Masked], "second serializer"),
    "two, by a class": (Annotated[WroteWhole[int], PlainSerializer(str)], "second serializer"),
    "one inside a plain one": (Annotated[list[Masked], PlainSerializer(as_it_is)], "never run"),
    "one inside a class that writes itself": (WroteWhole[Masked], "never run"),
    "one in what a serializer returns": (Annotated[Any, PlainSerializer(as_it_is, return_type=Masked)], "return"),
    "one that its function names": (Annotated[str, PlainSerializer(returns_masked)], "return"),
    "one as any in what it returns": (Annotated[Any, PlainSerializer(as_it_is, return_type=SerializeAsAny[Masked])], "return"),
    "a class that it returns": (Annotated[str, PlainSerializer(SecretStr)], "SecretStr, in what a serializer returns"),
    # a union in which one member has a serializer of its own
    "a mask or a number": (int | Masked, r"a serializer on one member of a union.*Declare a class with the masked value"),
    "a number or a mask": (Masked | int, "on one member of a union"),
    "a wrap": (Annotated[int, WrapSerializer(as_it_is)] | list[int], "on one member of a union"),
    "a class and a mask": (Whole | Masked, "on one member of a union"),
    "a masked class": (Annotated[Whole, PlainSerializer(str)] | int, "on one member of a union"),
    "a mask or a number or none": (int | Masked | None, "on one member of a union"),
    "a mask in a union in one": (Annotated[Masked | None, Field(description="d")] | int, "on one member of a union"),
    "a mask by an alias": (NamedMask | int, "on one member of a union"),
    "a mask by a new type": (NewMask | int, "on one member of a union"),
    "a mask in a field": (Card[Masked | int], "on one member of a union"),
    "two masks": (Masked | Annotated[int, PlainSerializer(str)], "on one member of a union"),
    "a class that writes itself": (tuple[Masked, OwnWriter | str], r"a serializer on one member of a union \(OwnWriter\)"),
    "a child of one": (tuple[Masked, OwnWriterChild | str], r"on one member of a union \(OwnWriterChild\)"),
    "a dataclass that writes itself": (tuple[Masked, OwnWriterData | str], "on one member of a union"),
    "a child of that": (tuple[Masked, int | OwnWriterDataChild], "on one member of a union"),
    "a generic class that writes itself": (OwnWriterBox[int] | list[Masked], "on one member of a union"),
    "a filled child of one": (tuple[Masked, OwnWriterBoxChild[int] | str], "on one member of a union"),
    "a row that writes itself": (tuple[Masked, OwnWriterRow | MaskedByField], "on one member of a union"),
    "a child of that row": (tuple[Masked, OwnWriterRowChild | MaskedByField], "on one member of a union"),
    "a generic row that writes itself": (tuple[Masked, OwnWriterRowOf[int] | MaskedByField], "on one member of a union"),
    "one or a class or none": (tuple[Masked, OwnWriter | MaskedByField | None], "on one member of a union"),
    "one by an alias": (tuple[Masked, OwnWriterAlias | str], "on one member of a union"),
    "one with a validator": (Card[Masked | None] | Annotated[OwnWriter, pydantic.AfterValidator(str)], "on one member of a union"),
    "a checked list": (Annotated[list[Masked], pydantic.AfterValidator(str)] | str, "a validator on one member of a union"),
    "a list checked before": (Annotated[list[Masked], pydantic.BeforeValidator(str)] | str, "a validator on one member of a union"),
    "a checked class": (Annotated[Card[Masked], pydantic.AfterValidator(str)] | str, "a validator on one member of a union"),
    "a checked alias": (Annotated[MaskedList, pydantic.AfterValidator(str)] | str, "a validator on one member of a union"),
    # a union in which the value does not say which member it is
    "two texts": (str | Masked, "union"),
    "a literal and a text": (Literal["a"] | Masked, "union"),
    "two lists": (list[str] | list[Masked], "union"),
    "two rows": (OneKey | TwoKeys | Masked, "union"),
    "a row and a dict": (dict[str, str] | RowWithSerializer[int], "union"),
    "two fillings": (Card[str] | Card[Masked], "union"),
    "two numbers": (float | Annotated[int, PlainSerializer(str)], "union"),
    "two dates": (date | Annotated[datetime, PlainSerializer(str)], "union"),
}


@pytest.mark.parametrize("form", OFF_THE_LIST)
def test_a_type_that_is_not_on_the_list_is_refused_beside_a_serializer(form: str) -> None:
    declared, says = OFF_THE_LIST[form]
    asks: list[Callable[[Any], Any]] = [renderer_for, app_serializer, functools.partial(app_serializer, in_classes=False)]
    for ask in asks:
        with pytest.raises(ConfigurationError, match=says) as refused:
            ask(declared)
        assert "beside a serializer" in str(refused.value)


@pytest.mark.parametrize("app", ["masked_kept_enum", "masked_checked", "masked_own_writer", "masked_row_writer"])
async def test_an_app_does_not_start_where_a_changed_value_would_be_sent_by_another_member(
    app: str, tmp_path: Path, settings: Settings, fresh_process: None
) -> None:
    says = r"show_envelope.*a serializer on one member of a union.*in Envelope\[.*\]\.either.*Declare a class with the masked value"
    with pytest.raises(ConfigurationError, match=says):
        async with built_app(f"tests.apps.{app}", ("database", "mcp", "realtime"), tmp_path, settings):
            pass


async def test_the_app_does_not_start_with_such_a_type(tmp_path: Path, settings: Settings, fresh_process: None) -> None:
    with pytest.raises(ConfigurationError, match=r"show_meta.*Any, in the values of a dict in Meta\.meta.*Declare"):
        async with built_app("tests.apps.masked_any", ("database",), tmp_path, settings):
            pass


OFFERED = (
    "pydantic", "pydantic.types", "pydantic.networks", "pydantic.color", "pydantic.functional_serializers",
    "pydantic.functional_validators", "typing", "typing_extensions", "collections", "collections.abc", "datetime", "decimal",
    "enum", "fractions", "ipaddress", "numbers", "pathlib", "re", "types", "uuid", "annotated_types",
)  # fmt: skip


def _forms(offered: Any) -> Iterator[Any]:
    """The types that can be written with a name that a module offers: bare, filled in, and as a mark."""
    yield offered
    for args in (int, (str, int), (int, ...), "Literal"):
        with contextlib.suppress(Exception):
            yield offered[args]
    with contextlib.suppress(Exception):
        yield Annotated[str, offered]
    if isinstance(offered, type) and not issubclass(offered, str):  # text says nothing to Pydantic
        with contextlib.suppress(Exception):
            yield Annotated[str, offered()]


@pytest.mark.filterwarnings("ignore")
def test_no_other_type_that_pydantic_offers_may_stand_beside_a_serializer() -> None:
    """A type that Pydantic adds to these modules is refused until it is put on the list with a test (`ALLOWED` in the
    app). A new class or enum of plain fields is not: it is one like the app's own, and checked field by field."""
    allowed: set[str] = set()
    for module in OFFERED:
        for name, offered in vars(importlib.import_module(module)).items():
            # An app may declare a class, an enum or a `Literal` of its own: Pydantic's are no other.
            own = isinstance(offered, type) and (issubclass(offered, Enum) or output_types.is_object_output(offered))
            if name.startswith("_") or isinstance(offered, str | None) or typing.get_origin(offered) is Literal:
                continue
            for form in _forms(offered):
                if own and offered in (form, typing.get_origin(form)):
                    continue
                try:
                    if app_serializer(tuple[Masked, form]):
                        allowed.add(name)
                except ConfigurationError as refused:
                    assert "beside a serializer" in str(refused)  # noqa: PT017
    assert allowed == {
        "Decimal", "UUID", "date", "datetime", "time", "timedelta", "NoneType", "Text", "bytes_", "int_",
        "UUID1", "UUID3", "UUID4", "UUID5", "UUID6", "UUID7", "UUID8", "FiniteFloat",
        "PositiveInt", "NegativeInt", "NonNegativeInt", "NonPositiveInt",
        "PositiveFloat", "NegativeFloat", "NonNegativeFloat", "NonPositiveFloat",
        "StrictBool", "StrictBytes", "StrictFloat", "StrictInt", "StrictStr",
        "Dict", "FrozenSet", "List", "Literal", "Mapping", "Optional", "Set", "Tuple", "Union",
        # what only limits a value
        "BaseMetadata", "Interval", "Len", "Strict", "StringConstraints", "IsAscii", "IsDigit", "IsDigits", "IsFinite", "IsInfinite", "IsNan", "IsNotFinite",
        "IsNotInfinite", "IsNotNan", "LowerCase", "UpperCase",
        # tuples of numbers
        "ColorTuple", "ColorType", "HslColorTuple",
    }  # fmt: skip


@pytest.mark.parametrize(
    "tp",
    [
        Annotated[str, None], Annotated[bool, None], Annotated[datetime, None], Annotated[UUID, None], Annotated[list[int], None],
        Annotated[str, pydantic.types.UuidVersion(4)], Annotated[int, pydantic.AllowInfNan(False)], Annotated[Decimal, pydantic.types.UuidVersion(4)],
        Annotated[Any, None], Annotated[BigInt, None],
        Annotated[Decimal, pydantic_general_metadata(pattern="a")], Annotated[Decimal, pydantic_general_metadata(max_digits=3, strict=True)],
    ],
    ids=str,
)  # fmt: skip
def test_a_limit_stands_only_beside_the_type_it_belongs_to(tp: Any) -> None:
    with pytest.raises(ConfigurationError, match="beside a serializer"):
        renderer_for(tuple[Masked, tp])


class OwnMarker(ApiMarker):
    """One of the app's own."""


@pytest.mark.parametrize(
    "tp",
    [
        Annotated[int, *typing.get_args(Id)[1:]], Annotated[str, Int32], Annotated[str, AsString], Annotated[bool, Int32],
        Annotated[int, AsString], Annotated[int | None, Int32], Annotated[Any, *typing.get_args(Id)[1:]], BigInt,
        Annotated[int, ApiMarker("bigint")], Annotated[int, ApiMarker("int32")], Annotated[int, Int32Spec("bigint")],
        Annotated[str, OwnMarker("id")], Annotated[Decimal, OwnMarker("string")],
    ],
    ids=str,
)  # fmt: skip
def test_a_mark_of_basts_stands_only_beside_its_own_type(tp: Any) -> None:
    with pytest.raises(ConfigurationError, match="beside a serializer"):
        renderer_for(tuple[Masked, tp])


class MaskedField(BaseModel):
    value: Masked


def _envelope(tp: Any) -> Any:
    fields: Any = {"item": (T, ...), "extra": (tp | None, None)}
    create: Any = pydantic.create_model
    return create("Envelope", __base__=(BaseModel, Generic[T]), **fields)


class OpenEnvelope(BaseModel, Generic[T]):
    model_config = ConfigDict(extra="allow")
    item: T


class SerializedEnvelope(BaseModel, Generic[T]):
    item: T

    @field_serializer("item")
    def write(self, value: Any) -> Any:
        return value


@dataclass
class DataEnvelope(Generic[T]):
    item: T
    meta: Any = None


FIELDS: dict[str, Any] = {
    "a URL": pydantic.HttpUrl, "a secret": SecretStr, "a path": Path, "a big number": BigInt, "any": Any,
    "a dict of any": dict[str, Any], "a sequence": Sequence[int], "json": pydantic.JsonValue, "a zoned time": pydantic.AwareDatetime,
}
ENVELOPES: dict[str, Any] = {
    **{name: _envelope(tp) for name, tp in FIELDS.items()},
    "extra fields": OpenEnvelope, "a serializer on the field": SerializedEnvelope, "a dataclass": DataEnvelope,
}


@pytest.mark.parametrize("form", ENVELOPES)
def test_the_refusal_of_a_filled_class_says_to_fill_it_with_a_class_which_starts(form: str) -> None:
    envelope = ENVELOPES[form]
    with pytest.raises(ConfigurationError, match=rf"class with the masked value as its field, and write {envelope.__name__}\[Card\]"):
        renderer_for(Page[envelope[Masked]])
    made: Any = envelope[MaskedField]
    item = MaskedField(value="LEAK")
    value = DataEnvelope(item) if form == "a dataclass" else made(item=item)
    sent = renderer_for(Page[made])(Page([value], None))
    assert b'"value":"***"' in sent and b"LEAK" not in sent


def test_a_refusal_where_the_mask_fills_no_class_does_not_say_so() -> None:
    with pytest.raises(ConfigurationError) as refused:
        renderer_for(tuple[Masked, DataEnvelope[int]])
    assert "[Card]" not in str(refused.value)


def _linked_models(number: int, links: int) -> Any:
    """The first of `number` models, each with a field of `links` others."""
    create: Any = pydantic.create_model
    names = [f"Linked{index}" for index in range(number)]
    space: dict[str, Any] = {}
    for index, name in enumerate(names):
        others = [names[(index + step) % number] for step in range(1, links + 1)]
        space[name] = create(name, value=(int, ...), **{f"to_{other}": (Optional[other], None) for other in others})  # noqa: UP045
    for model in space.values():
        model.model_rebuild(_types_namespace=space)
    return space[names[0]]


def _linked_dicts(number: int) -> Any:
    """The first of `number` rows, each with a field of every other."""
    names = [f"Linked{index}" for index in range(number)]
    module = ModuleType("linked_dicts")
    lines = ["from typing import NotRequired, TypedDict"]
    for name in names:
        lines += [f"class {name}(TypedDict):", *(f"    to_{other}: NotRequired['{other} | None']" for other in names if other != name)]
    sys.modules[module.__name__] = module  # where the names in quotes are read
    exec("\n".join(lines), vars(module))  # noqa: S102
    return vars(module)[names[0]]


def _linked_aliases(number: int) -> Any:
    """A chain of `number` aliases, each with the next one twice."""
    tp: Any = int
    for index in range(number):
        tp = typing_extensions.TypeAliasType(f"Linked{index}", tuple[tp, tp])
    return tp


@pytest.mark.parametrize(
    "make",
    [lambda: _linked_models(40, 2), lambda: _linked_models(12, 11), lambda: _linked_dicts(9), lambda: _linked_aliases(40)],
    ids=["models", "models_all_linked", "dicts_all_linked", "aliases"],
)
def test_the_check_at_start_looks_into_a_type_that_many_others_hold_once(make: Callable[[], Any]) -> None:
    """Counted in steps: were each way to a type followed, there would be millions. A schema of Pydantic's is many more."""
    try:
        tp, steps = tuple[Masked, make()], 0

        def count(frame: Any, event: str, _: Any) -> None:
            nonlocal steps
            if event == "call" and frame.f_code is pydantic.TypeAdapter.__init__.__code__:
                pytest.fail("It builds a schema for a type on the list")
            if event == "call" and frame.f_code.co_filename == masked_results.__file__:
                steps += 1
                if steps > 50_000:
                    pytest.fail("It follows each way to a type")

        sys.setprofile(count)
        try:
            assert app_serializer(tp)
        finally:
            sys.setprofile(None)
    finally:
        sys.modules.pop("linked_dicts", None)


def test_a_type_looked_into_once_is_looked_into_again_where_less_is_allowed() -> None:
    items = typing_extensions.TypeAliasType("items", list[int])
    renderer_for(tuple[Masked, items, dict[str, items]])
    with pytest.raises(ConfigurationError, match="in a set or a key"):
        renderer_for(tuple[Masked, items, dict[items, int]])


class Marks:
    """A mark of the app's that sets no serializer."""

    def __get_pydantic_core_schema__(self, source: Any, handler: Any) -> Any:
        return handler(source)


class WritesItself(BaseModel):
    token: str

    @model_serializer
    def write(self) -> dict[str, str]:
        return {"token": "***"}


class MaskedRow(TypedDict):
    token: Masked


class LooseRow(TypedDict):
    token: Masked
    other: Any


class OneRow(TypedDict):
    one: int


class OtherRow(TypedDict):
    other: int


class HookedEnvelope(BaseModel, Generic[T]):
    item: T

    @classmethod
    def __get_pydantic_core_schema__(cls, source: Any, handler: Any) -> Any:
        return handler(source)


class WrappedEnvelope(BaseModel, Generic[T]):
    item: T

    @model_serializer(mode="wrap")
    def write(self, handler: Any) -> Any:
        return handler(self)


class WrappedChild(WrappedEnvelope[T], Generic[T]):
    secret: str = Field("LEAK", exclude=True)


class LimitedEnvelope(BaseModel, Generic[T]):
    item: T
    code: str = Field("a", pattern="a")


class Cat(BaseModel):
    kind: Literal["cat"] = "cat"


class Dog(BaseModel):
    kind: Literal["dog"] = "dog"


class LabelledEnvelope(BaseModel, Generic[T]):
    item: T
    pet: Cat | Dog = Field(Cat(), discriminator="kind")


@pydantic.dataclasses.dataclass(config=ConfigDict(polymorphic_serialization=True))
class ManyShapes(Generic[T]):
    item: T


class NotPydantics(ManyShapes[T]):
    """A child that is no Pydantic dataclass itself: Pydantic would write it by the fields of its parent."""


def _with_key(key: str, value: str) -> str:
    return "***"


class Stars:
    def __call__(self, value: Any) -> str:
        return "***"


class KeptValues(BaseModel, Generic[T]):
    model_config = ConfigDict(use_enum_values=True)


def _handled(value: Any, handler: Any) -> Any:
    return handler(value)


def _one(value: Any) -> int:
    return 1


def _same(value: Any) -> "ManyPlaces | None":
    return value


class ManyPlaces(BaseModel):
    """Itself, bare, in a union, and under each kind of serializer."""

    bare: "ManyPlaces | None" = None
    wrapped: "Annotated[ManyPlaces | None, WrapSerializer(_handled)]" = None
    either: "ManyPlaces | int" = 0
    either_wrapped: "Annotated[ManyPlaces | int, WrapSerializer(_handled)]" = 0
    written: "Annotated[ManyPlaces | int, PlainSerializer(_one)]" = 0
    returned: "Annotated[ManyPlaces | None, PlainSerializer(_same)]" = None


class Hooked(Enum):
    ONE = "one"

    @classmethod
    def __get_pydantic_core_schema__(cls, source: Any, handler: Any) -> Any:
        return handler(source)


class NoMember(Enum):
    pass


OpenRow = typing_extensions.TypedDict("OpenRow", {"one": int}, extra_items=int)


def _stars(value: Any) -> str:
    return "***"


def _named(tp: Any, times: int) -> Any:
    for index in range(times):
        tp = typing_extensions.TypeAliasType(f"Name{index}", tp)
    return tp


QuotedRow = typing_extensions.TypeAliasType("QuotedRow", "MaskedRow")
CheckedMask = Annotated[Masked, pydantic.AfterValidator(lambda value: value)]


@pytest.mark.parametrize(
    ("tp", "reason"),
    [
        (Page[LooseRow | None], "holds Any, in LooseRow.other"),
        (pydantic.SerializeAsAny[MaskedRow], "holds SerializeAsAny"),
        (_named(list[str], 10) | list[Masked], "a union whose value does not say"),
        (tuple[MaskedField, pydantic.SerializeAsAny[MaskedRow]], "holds SerializeAsAny"),
        (tuple[Masked, OneRow | OtherRow], "a union whose value does not say"),
        (HookedEnvelope[Masked], "which sets its own Pydantic schema"),
        (LabelledEnvelope[Masked], "holds FieldInfo on"),
        (tuple[Masked, NoMember], "holds NoMember"),
        (tuple[Masked, Hooked], "holds Hooked"),
        (tuple[Masked, OpenRow], "which takes extra fields"),
    ],
    ids=["loose_row", "as_any", "deep_alias", "as_any_beside_a_class", "two_rows", "own_schema", "labelled_union", "no_member", "own_schema_enum", "open_row"],
)
def test_the_refusal_names_the_reason(tp: Any, reason: str) -> None:
    with pytest.raises(ConfigurationError, match=reason):
        renderer_for(tp)


@pytest.mark.parametrize(
    ("tp", "value", "sent"),
    [
        (Annotated[WritesItself, Marks()], WritesItself(token="LEAK"), {"token": "***"}),
        (Annotated[MaskedField, Marks()], MaskedField(value="LEAK"), {"value": "***"}),
        (QuotedRow, {"token": "LEAK"}, {"token": "***"}),
        (typing.NewType("NewRow", MaskedRow), {"token": "LEAK"}, {"token": "***"}),
        (_named(Masked, 10) | None, "LEAK", "***"),
        (_named(Masked, 10) | None, None, None),
        (LimitedEnvelope[Masked], LimitedEnvelope[Masked](item="LEAK"), {"item": "***", "code": "a"}),
        (CheckedMask | None, "LEAK", "***"),
        (tuple[NamedMask | None, NamedMask], (None, "LEAK"), [None, "***"]),
        (int | list[Annotated[Any, PlainSerializer(_stars)]], ["LEAK"], ["***"]),
    ],
    ids=[
        "mark_on_a_class_that_writes_itself", "mark_on_a_class", "quoted_row", "new_type_of_a_row", "deep_alias", "deep_alias_none", "limited_field",
        "checked_or_none", "one_alias_in_two_places", "loose_items_under_a_serializer",
    ],
)  # fmt: skip
def test_a_type_that_only_looks_like_a_refused_one_starts(tp: Any, value: Any, sent: Any) -> None:
    assert json.loads(renderer_for(tp)(value)) == sent


@pytest.mark.parametrize(
    ("tp", "value"),
    [
        (WrappedEnvelope[Masked], WrappedChild[Masked](item="LEAK")),
        (ManyShapes[Masked], NotPydantics("LEAK")),
    ],
    ids=["a_class_that_writes_itself", "a_child_that_is_not_pydantics"],
)
def test_a_child_that_is_written_by_the_fields_of_its_parent_is_refused(tp: Any, value: Any) -> None:
    with pytest.raises(ResultMismatch, match="Only the declared class is sent"):
        renderer_for(tp)(value)


@pytest.mark.parametrize("given", [Colour.RED, "red"])
def test_a_class_that_keeps_the_values_of_an_enum_takes_a_member_and_its_value(given: Any) -> None:
    class Kept(BaseModel, Generic[T]):
        model_config = ConfigDict(use_enum_values=True)
        item: T
        colour: Colour
        again: Colour | None = None
        masked: Annotated[Colour, PlainSerializer(_stars)] = Colour.RED

    value = Kept[Masked].model_construct(item="LEAK", colour=given, again=given)
    assert json.loads(renderer_for(Kept[Masked])(value)) == {"item": "***", "colour": "red", "again": "red", "masked": "***"}
    for other in ("blue", 1, True):
        with pytest.raises(ResultMismatch):
            renderer_for(Kept[Masked])(Kept[Masked].model_construct(item="LEAK", colour=other))


@pytest.mark.parametrize("checked", [False, True])
@pytest.mark.parametrize(
    ("own", "written"),
    [
        (PlainSerializer(SecretStr, return_type=Any), "**********"),
        (PlainSerializer(_stars), "***"),
        (PlainSerializer(lambda value: "***"), "***"),
        (PlainSerializer(functools.partial(_with_key, "key")), "***"),
        (PlainSerializer(Stars()), "***"),
        (PlainSerializer(str.__len__, return_type=int), 4),  # a method of a built-in type names no module
        (PlainSerializer(str.isdigit, return_type=bool), False),
        (PlainSerializer(len, return_type=int), 4),
        (PlainSerializer(operator.itemgetter(0), return_type=str), "L"),
    ],
    ids=["pydantics", "function", "lambda", "partial", "object", "builtin_method", "other_builtin_method", "builtin", "itemgetter"],
)
def test_a_serializer_on_a_kept_enum_value_applies_whoever_wrote_its_function(own: Any, written: Any, checked: bool) -> None:
    class Secret(Enum):
        ONE = "LEAK"

    marks = (pydantic.AfterValidator(lambda value: value), own) if checked else (own,)
    create: Any = pydantic.create_model
    kept = create("Kept", __base__=(KeptValues[T], Generic[T]), item=(T, ...), secret=(Annotated[Secret, *marks], ...))[Masked]
    assert json.loads(renderer_for(kept)(kept(item="LEAK", secret=Secret.ONE))) == {"item": "***", "secret": written}


def test_a_class_in_many_kinds_of_places_in_itself_is_not_one_that_grows() -> None:
    renderer_for(tuple[Masked, ManyPlaces])


def test_a_validator_is_refused_on_one_member_of_a_union_only() -> None:
    checked = Annotated[list[Masked], pydantic.AfterValidator(_same)]
    for declared in (checked, checked | None, tuple[checked, int]):
        assert b"LEAK" not in renderer_for(declared)((["LEAK"], 1) if declared == tuple[checked, int] else ["LEAK"])


def test_a_mark_that_says_it_equals_basts_own_is_refused() -> None:
    class Same:
        def __eq__(self, other: object) -> bool:
            return True

        __hash__ = object.__hash__

    with pytest.raises(ConfigurationError, match="holds"):
        renderer_for(tuple[Masked, Annotated[int, Same()]])


def test_a_schema_is_not_built_for_each_union(monkeypatch: pytest.MonkeyPatch) -> None:
    def built(tp: Any) -> bool:
        pytest.fail(f"It builds a schema for {tp}")

    monkeypatch.setattr(masked_results, "_is_unknown", built)
    assert not app_serializer(dict[str, int | None])
    assert app_serializer(dict[str, Masked | None])


def test_a_type_that_names_nothing_has_no_schema() -> None:
    class Never(BaseModel):
        item: "Nowhere"  # type: ignore[name-defined]  # noqa: F821

    assert masked_results._schema_of(Never) is None  # pyright: ignore[reportPrivateUsage]


def test_an_object_that_says_it_is_a_record_is_refused(fresh_process: None) -> None:
    from tests.apps.masked_returns import Memo

    class Pretends:
        __class__ = property(lambda self: Memo)  # type: ignore[assignment]

    with pytest.raises(ResultMismatch):
        renderer_for(tuple[Masked, Memo])(("LEAK", Pretends()))


def test_a_schema_of_a_kind_that_is_not_known_is_refused() -> None:
    """Were Pydantic to build a type on the list in a new way, the app would not start."""
    for kind in ("any", "is-instance", "generator", "json", "custom-error", "of-tomorrow"):
        with pytest.raises(ConfigurationError, match=kind):
            guarded_schema({"type": "list", "items_schema": {"type": kind}}, to_jsonable)


def test_a_message_never_shows_what_a_mark_is_given() -> None:
    keyed = Annotated[str, PlainSerializer(functools.partial(_with_key, "API-KEY"))]
    declared = tuple[keyed, Card[keyed]]
    with pytest.raises(ConfigurationError) as refused:
        renderer_for(tuple[keyed, Any])
    with pytest.raises(ResultMismatch) as mismatched:
        renderer_for(declared)(cast(Any, "LEAK"))
    with pytest.raises(ConfigurationError) as nested:
        renderer_for(typing.Callable[[keyed], int])
    for message in (str(refused.value), str(mismatched.value), str(nested.value)):
        assert "_with_key" in message and "API-KEY" not in message


@pytest.mark.parametrize(
    ("declared", "value", "sent"),
    [
        (BoundRow[Masked], {"item": "LEAK"}, b'{"item":"***"}'),
        (list[BoundRow[Masked]], [{"item": "LEAK"}], b'[{"item":"***"}]'),
        (Nested[Masked], ("LEAK", ("LEAK", None)), b'["***",["***",null]]'),
        (Same[Same[list[Same[Masked]]]], ["LEAK"], b'["***"]'),
        (Annotated[list[Masked], WrapSerializer(lambda value, handler: handler(value))], ["LEAK"], b'["***"]'),
        (Annotated[WithAny[int], PlainSerializer(lambda value: value.item)], WithAny[int](item=1), b"1"),
        (Annotated[int, PlainSerializer(str)] | None, 5, b'"5"'),
        (Branch[Masked], Branch("LEAK", [Branch("LEAK")]), b'{"item":"***","below":[{"item":"***","below":[]}]}'),
        (
            Page[ModelBranch[Masked] | None], Page([ModelBranch[Masked](item="LEAK", below=[ModelBranch[Masked](item="LEAK")])], None),
            b'{"items":[{"item":"***","below":[{"item":"***","below":[]}]}],"next_cursor":null}',
        ),
        (Started[Masked], Started("LEAK"), b'{"item":"***"}'),
        (Later[Masked] | None, Later[Masked](item="LEAK", row=LaterRow()), b'{"item":"***","row":{"value":1}}'),
    ],
    ids=["a filled row", "a list of them", "an alias of itself", "aliases", "a list in a wrap", "any in a plain", "a union with none", "a tree", "a tree of models",
         "a value that is not a field", "a class named before it is there"],
)
def test_a_type_that_loses_nothing_starts(declared: Any, value: Any, sent: bytes) -> None:
    assert renderer_for(declared)(value) == sent


def test_a_result_of_ordinary_classes_is_not_looked_at(fresh_process: None) -> None:
    """A class masks its own fields, whatever stands beside it."""
    from tests.apps.masked_returns import Memo

    for declared in (Whole, WholeModel, TwoKeys, list[Whole], Page[Whole], tuple[Whole, Any], Page[Whole | None], WithAny[int], Page[Memo]):
        assert not app_serializer(declared), declared
        renderer_for(declared)


def test_an_alias_that_is_filled_in_many_ways_is_looked_into_each_time() -> None:
    many: Any = tuple[tuple(Same[Literal[number]] for number in range(60))]  # type: ignore[valid-type]
    assert not app_serializer(many)
    assert renderer_for(tuple[many, Same[Masked]])((tuple(range(60)), "LEAK")).endswith(b',"***"]')


def test_an_alias_with_a_name_in_quotes_that_names_nothing_is_refused() -> None:
    with pytest.raises(ConfigurationError, match="Unread, which cannot be read"):
        renderer_for(list[Unread])


def test_a_new_type_of_a_name_in_quotes_that_holds_a_serializer_is_refused() -> None:  # Pydantic does not look it up
    with pytest.raises(pydantic.PydanticUserError, match="not fully defined"):
        renderer_for(NewQuotedMask)


def test_an_alias_that_names_itself_in_quotes_is_not_refused() -> None:
    assert not app_serializer(Family)
    assert renderer_for(Family)({"a": {"b": 1}}) == b'{"a":{"b":1}}'
    assert renderer_for(tuple[Masked, Family | None])(("LEAK", {"a": {"b": 1}})) == b'["***",{"a":{"b":1}}]'


def test_a_serializer_is_found_however_deep_an_alias_is_filled_in() -> None:
    deep: Any = Masked
    for _ in range(12):
        deep = list[Same[deep]]
    with pytest.raises(ConfigurationError, match="Same, which grows each time it is filled in"):
        renderer_for(deep)


def test_an_alias_that_grows_with_no_serializer_in_it_is_not_followed_for_ever() -> None:
    assert not app_serializer(Growing[int])


def test_a_type_with_no_serializer_in_it_is_not_refused() -> None:
    mark = Annotated[str, Checked()]
    for declared in (
        Collection[int], Collection[mark], Unknown[mark], tuple[int, *tuple[str, ...]], list[Number], SerializeAsAny[Whole],  # type: ignore[valid-type]
        list[SerializeAsAny[int]], Sequence[int], Path, Iterable[int], Iterator[int], Page[Whole], tuple[Whole, Sequence[Whole]],
    ):  # fmt: skip
        assert not app_serializer(declared), declared
        renderer_for(declared)


# --- the cache, page templates that show a record, and the MCP description ----------------------------


@pytest.fixture
async def caching(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[TestClient]:
    configured = settings.model_copy(update={"cache_store": "memory"})
    features = ("database", "mcp", "realtime", "cache")
    async with built_app("tests.apps.masked_returns", features, tmp_path, configured) as built, TestClient(built) as c:
        yield c


@EVERY_DOOR
async def test_a_cached_answer_is_masked_too(caching: TestClient, via: Via) -> None:
    for _ in range(2):
        assert (await caching.call("cached_text", {}, via=via)).ok() == "***"
        assert (await caching.call("cached_box", {}, via=via)).ok() == {"item": "***"}


@pytest.mark.parametrize("via", ["rest", "tool", "websocket"])
async def test_an_answer_cached_before_the_upgrade_is_never_sent(caching: TestClient, via: Via) -> None:
    """An older Bast kept the finished body under a key ending `:body`, with the value the serializer masks."""
    await caching.call("cached_text", {}, via=via)
    runtime = get_hooks().cache
    assert runtime is not None
    entries: Any = cast(Any, runtime.store(None)[1])._entries
    [(key, (_, expires))] = [item for item in entries.items() if b"***" in item[1][0]]
    del entries[key]
    entries[key.rpartition(":")[0] + ":body"] = (b'"LEAK"', expires)
    assert (await caching.call("cached_text", {}, via=via)).ok() == "***"


@EVERY_DOOR
async def test_a_relation_loaded_beside_a_masked_value_is_sent_only_where_the_type_declares_it(client: TestClient, via: Via) -> None:
    (await client.call("save_sheet", {})).ok()
    for form, holds in {"beside": "SHEET", "boxed": "SHEET", "wrapped": "SHEET", "paged": "SHEET", "many": "FOLDER"}.items():
        sent = repr((await client.call(f"related_{form}", {}, via=via)).ok())
        assert holds in sent, form
        assert ("FOLDER" if holds == "SHEET" else "SHEET") not in sent, form
        assert "LEAK" not in sent, form
    declared = (await client.call("related_declared", {}, via=via)).ok()
    assert declared["item"] == "***"
    assert (declared["folder"]["name"], declared["sheets"][0]["text"]) == ("FOLDER", "SHEET")
    assert "FOLDER" not in repr(declared["sheet"]) and "LEAK" not in repr(declared)


async def test_a_template_gets_no_relation_loaded_beside_a_masked_value(client: TestClient) -> None:
    from tests.apps import masked_returns as app

    (await client.call("save_sheet", {})).ok()
    async with context(actor=system("test"), org=None):
        sheet, folder = await app._related()
    assert (sheet.folder.name, folder.sheets[0].text) == ("FOLDER", "SHEET")  # both are loaded
    shown = {
        form: repr(template_renderer_of(registry[f"related_{form}"])(made(sheet, folder))) for form, (_, made) in app.RELATED.items()
    }
    assert all("LEAK" not in item for item in shown.values())
    assert all("FOLDER" not in shown[form] for form in ("beside", "boxed", "wrapped", "paged"))
    assert "SHEET" not in shown["many"]


@pytest.mark.parametrize("form", ["beside_a_memo", "tuple_with_a_memo", "class_with_a_memo"])
async def test_a_template_shows_a_record_beside_a_masked_value_by_its_visible_fields(client: TestClient, form: str) -> None:
    from tests.apps.masked_returns import ANSWERS

    shown = template_renderer_of(registry[f"show_{form}"])(ANSWERS[form][1])
    assert "'title': 'seen'" in repr(shown) and "LEAK" not in repr(shown) and "code" not in repr(shown)


async def test_a_tool_describes_no_shape_for_a_result_its_serializer_writes(client: TestClient) -> None:
    from tests.apps.masked_returns import CARD, MaskedCard

    tools = {tool.name: tool for tool in tool_definitions([registry["show_around_card"], registry["show_card"]])}
    assert tools["show_card"].output_schema is not None
    assert tools["show_around_card"].output_schema is None
    assert renderer_for(MaskedCard)(CARD) == b'{"value":1}'
