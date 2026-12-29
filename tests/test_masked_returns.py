"""A serializer anywhere in an action's return type applies on every door and in a page template (17tnw2bwghq, 17tnw2bwk1a).
The app is tests/apps/masked_returns.py: every value there that must not be sent is `LEAK`."""

import collections
import json
import re
import typing
from collections.abc import AsyncIterator, Collection, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from enum import Enum
from fractions import Fraction
from ipaddress import IPv4Address, IPv4Interface, IPv4Network, IPv6Address, IPv6Interface, IPv6Network
from pathlib import Path, PurePosixPath
from types import MappingProxyType, SimpleNamespace
from typing import Annotated, Any, ClassVar, Generic, Literal, NamedTuple, TypedDict, TypeVar, cast
from uuid import UUID

import pytest
from pydantic import (
    AnyUrl,
    Base64Bytes,
    Base64Str,
    BaseModel,
    ByteSize,
    ConfigDict,
    EncodedStr,
    EncoderProtocol,
    Field,
    FiniteFloat,
    HttpUrl,
    ImportString,
    InstanceOf,
    Json,
    JsonValue,
    PastDate,
    PlainSerializer,
    PostgresDsn,
    RootModel,
    Secret,
    SecretBytes,
    SecretStr,
    SerializeAsAny,
    SkipValidation,
    StrictStr,
    TypeAdapter,
    WrapSerializer,
    field_serializer,
    model_serializer,
    with_config,
)
from pydantic_core import core_schema

from bast import Page, Settings, output_types
from bast._context import context, system
from bast.actions import registry
from bast.errors import ConfigurationError
from bast.hooks import get_hooks
from bast.mcp.tools import tool_definitions
from bast.serialization import JsonRenderer, ResultMismatch, TemplateRenderer, dumps, renderer_for, template_renderer_of
from bast.testing import TestClient, Via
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
    message = r"holds a \S*Hides where \S*Parent is declared.* Declare \S*Hides in the return type, or return a \S*Parent$"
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


def test_a_serializer_that_cannot_be_applied_is_refused() -> None:
    class Unknown:
        """Pydantic has no schema for it."""

    json_only = Annotated[str, PlainSerializer(str.upper, when_used="json")]
    for tp in (json_only, list[json_only]):
        with pytest.raises(ConfigurationError, match="JSON mode only"):
            renderer_for(tp)
    with pytest.raises(ConfigurationError, match="serializer"):
        renderer_for(list["Nowhere"] | Annotated[str, PlainSerializer(str.upper)])  # type: ignore[name-defined]  # noqa: F821
    assert renderer_for(Unknown) is dumps


def test_a_json_only_serializer_around_a_record_is_refused_too() -> None:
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

    assert not output_types.app_serializer(Written, in_classes=False)
    assert not output_types.app_serializer(Page[Written | None])
    assert output_types.app_serializer(Annotated[Written, PlainSerializer(str)], in_classes=False)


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


def _function_serializers(tp: Any) -> set[str]:
    """The functions that Pydantic's schema of `tp` writes values with."""
    found: set[str] = set()
    pending: list[Any] = [TypeAdapter(tp).core_schema]
    while pending:
        node = pending.pop()
        if isinstance(node, dict):
            schema = cast(dict[str, Any], node)
            writer: Any = schema.get("serialization")
            function: Any = cast(dict[str, Any], writer).get("function") if isinstance(writer, dict) else None
            if function is not None:
                found.add(f"{getattr(function, '__module__', '?')}.{getattr(function, '__qualname__', repr(function))}")
            pending.extend(schema.values())
        elif isinstance(node, list | tuple):
            pending.extend(cast(list[Any], node))
    return found


ATTRGETTER = "operator.operator.attrgetter('pattern')"
"""What Pydantic writes a `re.Pattern` with."""
PYDANTIC_TYPES: tuple[Any, ...] = (
    SecretStr, SecretBytes, Secret[int], AnyUrl, HttpUrl, PostgresDsn, IPv4Address, IPv6Address, IPv4Interface, IPv6Interface,
    IPv4Network, IPv6Network, Path, PurePosixPath, ImportString, Json, Json[int], JsonValue, Decimal, UUID, date, datetime, time,
    timedelta, bytes, complex, Fraction, collections.deque[int], collections.Counter[str], collections.OrderedDict[str, int],
    collections.defaultdict[str, int], typing.Sequence[int], typing.Iterable[int], typing.Mapping[str, int], frozenset[int],
    tuple[int, str], type[int], typing.Callable[[], int], Literal["a"], typing.Any, StrictStr, FiniteFloat, PastDate,
    Base64Str, Base64Bytes, ByteSize, InstanceOf[int], SkipValidation[str], re.Pattern, re.Pattern[str],
)  # fmt: skip


def test_the_functions_pydantic_writes_its_own_types_with_are_the_ones_listed() -> None:
    """A release of Pydantic that adds or renames one fails here. Until it is listed, Bast takes it for the app's own and
    writes the result by its declared type."""
    found = {name for tp in PYDANTIC_TYPES for name in _function_serializers(tp)}
    assert found == {name for name in output_types.LIBRARY_WRITERS if name.startswith("pydantic.")} | {"builtins.int", ATTRGETTER}
    assert not [tp for tp in PYDANTIC_TYPES if output_types.app_serializer(tp)]


def test_a_class_is_looked_into_only_when_its_instances_do_not_write_themselves() -> None:
    from tests.apps.masked_returns import Box, Card, SerializedRow

    @dataclass
    class Writes:
        token: Masked

    class Tree(BaseModel):
        token: Masked
        below: "list[Tree]"

    for tp in (Writes, list[Writes], Page[Writes | None], list[Tree], Page[Tree | None], Box[Card]):
        assert not output_types.app_serializer(tp), tp
    for tp in (Box[Masked], Page[Box[Masked] | None], SerializedRow[int], SerializedRow):
        assert output_types.app_serializer(tp), tp
        assert not output_types.app_serializer(tp, in_classes=False), tp


# --- what an instance hides is not lost where the result is written by its type -----------------------
# Each case: the declared type, the value, and what is sent; None for a refusal.


def last_four(value: str) -> str:
    return value[-4:]


type SharedMask = Annotated[str, PlainSerializer(lambda value: "***")]
Hidden = Annotated[str, Field(exclude=True)]


def _is_empty(value: str) -> bool:
    return value == ""


class Colour(Enum):
    RED = "red"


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
    inner: Any = None
    box: Card[str] = field(default_factory=lambda: Card("LEAK", "LEAK"))
    page: Page[str] = field(default_factory=lambda: Page(["LEAK"], None))
    either: str | int = "LEAK"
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
class MaskedSkipped(Places[T], Generic[T]):
    skipped: SkipValidation[Masked] = "LEAK"


@dataclass
class MaskedWrapped(Places[T], Generic[T]):
    wrapped: Annotated[Any, WrapSerializer(as_it_is, return_type=Masked)] = "LEAK"


@dataclass
class OtherMember(Places[T], Generic[T]):
    member: SecondMasked | FirstShown = field(default_factory=lambda: SecondMasked(kind="b", token="LEAK"))  # pyright: ignore


@dataclass
class SamePlaces(Places[T], Generic[T]):
    """Declares each field again as it was, or narrower."""

    pair: tuple[T, str] = cast(Any, ("LEAK", "seen"))
    row: TwoKeys = field(default_factory=lambda: TwoKeys(first="LEAK", second="seen"))
    inner: int | None = 1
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
    "a root model": (Page[RootCard[Masked] | None], Page([RootMasks[str]("LEAK")], None), None),
    "in a generator": (Iterable[Card[Masked]], (card for card in [HidingCard("LEAK", "LEAK")]), None),
    "declared elsewhere": (
        tuple[Card[Masked], HidingCard[Masked]], (HidingCard("LEAK", "LEAK"), HidingCard("LEAK", "LEAK")), None,
    ),
    "where it is declared": (
        tuple[Card[Masked], HidingCard[Masked]], (Card("LEAK", "seen"), HidingCard("LEAK", "LEAK")),
        [{"item": "***", "token": "seen"}, {"item": "***"}],
    ),
    "another default": (Rebuilt[Masked], RebuiltDefault("LEAK"), None),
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
    "what a library mark is around": (Places[Masked], MaskedSkipped("LEAK"), None),
    "what a wrapping serializer returns": (Places[Masked], MaskedWrapped("LEAK"), None),
    "another member of a union": (Places[Masked], OtherMember("LEAK"), None),
    "a serializer after the mark": (Annotated[str, cast(Any, SerializeAsAny)(), PlainSerializer(last_four)], "seen", "seen"),
    "a member of a union": (Places[Masked], MaskedEither("LEAK"), None),
    "the same places": (Places[Masked], SamePlaces("LEAK"), None),
    "a function made anew": (Rebuilt[Masked], RebuiltAdds("LEAK"), None),
    "made with another value": (Rebuilt[Masked], RebuiltShorter("LEAK"), None),
    "a class method that reads another value": (Rebuilt[Masked], RebuiltKeepsLess("LEAK"), None),
    "beside a mask": (StrippedCard[Masked], MaskedStripped("LEAK", " LEAK "), None),
    "in a set": (Holding[Masked], Holding("LEAK", {Frozen(1)}), {"item": "***", "held": [{"value": 1}]}),
    "a child in a set": (Holding[Masked], Holding("LEAK", {HidingFrozen(1)}), None),
    "a list for a set": (Holding[Masked], Holding("LEAK", cast(Any, [Frozen(1)])), None),
    # a value that is not sent is not looked at
    "in an excluded field": (Holder[Masked], Holder("LEAK", HidingCard("LEAK", "LEAK")), {"item": "***"}),
    "a loop in an excluded field": (Holder[Masked], _loops(), {"item": "***"}),
    # an instance where the type is loose
    "any": (tuple[Masked, Any], ("LEAK", Whole(1)), ["***", WHOLE]),
    "any model": (tuple[Masked, Any], ("LEAK", WholeModel(value=1)), ["***", WHOLE]),
    "any list": (tuple[Masked, Any], ("LEAK", [Whole(1), {"a": Whole(1)}]), ["***", [WHOLE, {"a": WHOLE}]]),
    "object": (tuple[Masked, object], ("LEAK", Whole(1)), ["***", WHOLE]),
    "bare list": (tuple[Masked, list], ("LEAK", [Whole(1)]), ["***", [WHOLE]]),  # type: ignore[type-arg]
    "dict of any": (dict[Masked, Any], {"LEAK": Whole(1)}, {"***": WHOLE}),
    "named tuple": (PairWithAny, PairWithAny("LEAK", Whole(1)), ["***", WHOLE]),
    "wrapped dict": (Annotated[dict[str, Any], WrapSerializer(lambda value, write: write(value))], {"a": Whole(1)}, {"a": WHOLE}),
    "bare sequence": (tuple[Masked, typing.Sequence], ("LEAK", [Whole(1)]), ["***", [WHOLE]]),  # type: ignore[type-arg]
    "serialize as any": (Page[SerializeAsAny[Whole] | Masked], Page([Whole(1)], None), {"items": [WHOLE], "next_cursor": None}),
    "what a serializer returns": (Annotated[str, PlainSerializer(lambda value: Whole(1))], "LEAK", WHOLE),
    "a key that is not declared": (OpenRow[Masked], {"item": "LEAK", "more": Whole(1)}, {"item": "***", "more": WHOLE}),
    "bare json": (tuple[Masked, cast(Any, Json)], ("LEAK", Whole(1)), ["***", WHOLE]),
    "an iterator": (tuple[Masked, Any], ("LEAK", iter([Whole(1)])), None),
    "a mapping": (tuple[Masked, Any], ("LEAK", MappingProxyType({"a": Whole(1)})), None),
    "an object": (tuple[Masked, Any], ("LEAK", SimpleNamespace(a=Whole(1))), None),
    "plain values": (tuple[Masked, Any], ("LEAK", [UUID(int=1), Colour.RED]), ["***", [str(UUID(int=1)), "red"]]),
    # an `Iterable` takes a list, and no iterator, which could be read only once
    "a generator": (Iterable[Masked], (text for text in ["LEAK"]), None),
    "a generator in any": (tuple[Masked, Any], ("LEAK", (text for text in ["LEAK"])), None),
    "a list": (Iterable[Masked], ["LEAK"], ["***"]),
    "a list in a field": (Holder[Iterable[Masked]], Holder(["LEAK"]), {"item": ["***"]}),
    "a model for a list": (tuple[Masked, Iterable[Any]], ("LEAK", cast(Any, WholeModel(value=1))), None),
    "text for a list": (Iterable[Masked], "LEAK", None),
    # the value that a `Literal` declares, and no other
    "literal": (dict[Literal["a", 1], tuple[Masked, Literal["a", 1, None]]], {"a": ("LEAK", 1), 1: ("LEAK", None)},
                {"a": ["***", 1], "1": ["***", None]}),
    "an enum's literal": (tuple[Masked, Literal[Colour.RED]], ("LEAK", Colour.RED), ["***", "red"]),
    "another literal": (tuple[Masked, Literal["a"]], ("LEAK", "LEAK"), None),
    "an object for a literal": (tuple[Masked, Literal["a"] | None], ("LEAK", Whole(1)), None),
    # serializers that are not functions, and Pydantic's own around the app's
    "format": (Annotated[str, SerializerMark(core_schema.format_ser_schema(".1s", when_used="always"))], "LEAK", "L"),
    "app encoder": (Annotated[str, EncodedStr(encoder=StarsEncoder)], "LEAK", "***"),
}  # fmt: skip


@pytest.mark.parametrize("case", GUARDED)
def test_what_an_instance_hides_is_hidden_or_the_result_is_refused(case: str) -> None:
    declared, value, sent = GUARDED[case]
    render = renderer_for(declared)
    template = TemplateRenderer(cast(JsonRenderer, render))
    if sent is None:
        with pytest.raises(ResultMismatch) as refused:
            render(value)
        assert "LEAK" not in str(refused.value)
        if case != "in a generator":  # it is read once
            with pytest.raises(ResultMismatch):
                template(value)
    else:
        assert json.loads(render(value)) == sent
        assert "LEAK" not in repr(template(value))


def test_a_json_only_mask_applies_where_the_type_is_loose() -> None:
    """On the doors that send JSON, as in any result with no declared type."""
    assert renderer_for(tuple[Masked, Any])(("LEAK", JsonMasked())) == b'["***",{"code":"***"}]'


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
        with pytest.raises(ResultMismatch, match="does not match its declared type") as refused:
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
        assert not output_types.app_serializer(tp, in_classes=False), tp
    assert not output_types.app_serializer(Page[Order | None])
    assert output_types.app_serializer(tuple[Money, Money, Order], in_classes=False)


def test_a_mark_that_cannot_be_applied_is_refused() -> None:
    mark = SerializerMark(core_schema.plain_serializer_function_ser_schema(last_four))
    with pytest.raises(ConfigurationError, match="holds a serializer"):
        renderer_for(Annotated[str, mark] | list["Nowhere"])  # type: ignore[name-defined]  # noqa: F821


class Checked:
    """A mark that only validates."""

    def __get_pydantic_core_schema__(self, source: Any, handler: Any) -> Any:
        return handler(source)


class Unknown(Generic[T]):
    """A class that Pydantic does not know."""


@pytest.mark.parametrize("in_classes", [True, False])
def test_a_type_that_pydantic_knows_or_that_holds_no_serializer_is_not_refused(in_classes: bool) -> None:
    from tests.apps.masked_returns import Memo

    def counts(tp: Any) -> bool:
        return output_types.app_serializer(tp, in_classes=in_classes)

    for beside in (Memo, Unknown[int], Collection[int]):
        assert counts(tuple[Holder[Masked], beside]) is in_classes
        assert not counts(tuple[beside, Annotated[str, Checked()]])
        assert counts(tuple[Masked, beside])
    assert not counts(list[Annotated[Memo, Checked()]])
    for known in (Sequence[OneKey], Sequence[OneKey] | None, dict[str, Sequence[OpenRow[Masked]]], OneKey | Path, tuple[OneKey, Path]):
        assert counts(known) is in_classes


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


LOST: dict[str, tuple[Any, str]] = {
    "unknown": (Collection[Masked], "Collection.* Sequence"),
    "unknown in a list": (list[Collection[Masked]], "Collection.* Sequence"),
    "beside one that applies": (tuple[Masked, Collection[Masked]], "Collection.* Sequence"),
    "class of the app's": (Unknown[Masked], "Unknown.* Sequence"),
    "row": (Collection[RowWithSerializer[int]], "Collection.* Sequence"),
    "row of masks": (Collection[TwoKeys], "Collection.* Sequence"),
    "text with a hook": (Collection[MaskedText], "Collection.* Sequence"),
    "filled class": (Collection[Holder[Masked]], "Collection.* Sequence"),
    "no schema": (collections.defaultdict[str, Masked], "cannot build a schema.* a list, a dict"),
    "unpacked": (tuple[int, *tuple[Masked, ...]], "unpacked tuple.* list"),
    "unpacked beside one that applies": (tuple[Masked, *tuple[Masked, ...]], "unpacked tuple.* list"),
    "Unpack": (tuple[int, typing.Unpack[tuple[Masked, ...]]], "unpacked tuple.* list"),  # noqa: UP044
    "type variable": (list[Bound], "Bound.* the type itself"),  # type: ignore[valid-type]
    "serialize as any": (SerializeAsAny[Masked], "SerializeAsAny.* leave it out"),
    "serialize a list as any": (list[SerializeAsAny[list[Masked]]], "SerializeAsAny.* leave it out"),
    "serialize a row as any": (SerializeAsAny[RowWithSerializer[int]], "SerializeAsAny.* leave it out"),
}


@pytest.mark.parametrize("form", LOST)
def test_a_type_in_which_a_serializer_cannot_apply_is_refused(form: str) -> None:
    declared, says = LOST[form]
    with pytest.raises(ConfigurationError, match=says):
        renderer_for(declared)
    with pytest.raises(ConfigurationError, match=says):
        output_types.app_serializer(declared, in_classes=False)


class BoundRow(TypedDict, Generic[Bound]):
    item: Bound


@pytest.mark.parametrize(
    ("declared", "value", "sent"),
    [
        (BoundRow[Masked], {"item": "LEAK"}, b'{"item":"***"}'),
        (list[BoundRow[Masked]], [{"item": "LEAK"}], b'[{"item":"***"}]'),
        (Annotated[list[SerializeAsAny[Masked]], PlainSerializer(len)], ["LEAK"], b"1"),
    ],
    ids=["a filled row", "a list of them", "a serializer around SerializeAsAny"],
)
def test_a_type_that_loses_nothing_starts(declared: Any, value: Any, sent: bytes) -> None:
    assert renderer_for(declared)(value) == sent


def test_a_bound_beside_a_filled_row_is_still_refused() -> None:
    with pytest.raises(ConfigurationError, match="Bound"):
        renderer_for(tuple[BoundRow[Masked], list[Bound]])  # type: ignore[valid-type]


def test_a_type_with_no_serializer_to_lose_is_not_refused() -> None:
    mark = Annotated[str, Checked()]
    for declared in (
        Collection[int], Collection[mark], Unknown[mark], tuple[int, *tuple[str, ...]], list[Number], SerializeAsAny[Whole],  # type: ignore[valid-type]
        list[SerializeAsAny[int]], Sequence[int], Path, Iterable[int], Iterator[int], Page[Whole], tuple[Whole, Sequence[Whole]],
    ):  # fmt: skip
        assert not output_types.app_serializer(declared), declared
        renderer_for(declared)


def test_a_mark_that_runs_only_in_json_mode_is_refused() -> None:
    with pytest.raises(ConfigurationError, match="JSON mode only"):
        renderer_for(Annotated[str, SerializerMark(core_schema.format_ser_schema(".1s"))])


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


@pytest.mark.parametrize("form", ["beside_a_memo", "pair_with_a_memo", "new_type_with_a_memo"])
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
