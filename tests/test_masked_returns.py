"""A serializer anywhere in an action's return type applies on every door and in a page template (17tnw2bwghq, 17tnw2bwk1a).
The app is tests/apps/masked_returns.py: every value there that must not be sent is `LEAK`."""

import collections
import dataclasses
import re
import typing
from collections.abc import AsyncIterator, Iterable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from fractions import Fraction
from ipaddress import IPv4Address, IPv4Interface, IPv4Network, IPv6Address, IPv6Interface, IPv6Network
from pathlib import Path, PurePosixPath
from typing import Annotated, Any, Generic, Literal, TypeVar, cast
from uuid import UUID

import pytest
from pydantic import (
    AnyUrl,
    Base64Bytes,
    Base64Str,
    BaseModel,
    FiniteFloat,
    HttpUrl,
    ImportString,
    Json,
    JsonValue,
    PastDate,
    PlainSerializer,
    PostgresDsn,
    Secret,
    SecretBytes,
    SecretStr,
    StrictStr,
    TypeAdapter,
    model_serializer,
)

from bast import Page, Settings, output_types
from bast._context import context, system
from bast.actions import registry
from bast.errors import ConfigurationError
from bast.hooks import get_hooks
from bast.mcp.tools import tool_definitions
from bast.serialization import JsonRenderer, ResultMismatch, dumps, renderer_for, template_renderer_of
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
async def test_a_child_that_hides_what_its_parent_shows_is_refused_and_any_other_is_sent(client: TestClient, via: Via) -> None:
    from tests.apps.masked_returns import CHILDREN

    expected = {form: "internal_error" if sent is None else sent for form, (_, _, sent) in CHILDREN.items()}
    assert await _answers(client, CHILDREN, via) == expected


async def test_the_refusal_names_the_classes_and_never_a_value(client: TestClient, caplog: pytest.LogCaptureFixture) -> None:
    from tests.apps.masked_returns import CHILDREN

    declared, value, _ = CHILDREN["std_hides"]
    with pytest.raises(TypeError, match=r"Hides hides or masks token, which .*Parent shows") as refused:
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


def test_a_child_is_compared_with_how_its_parent_is_written() -> None:
    """A child that inherits its parent's `model_serializer` is sent; one with its own, or without a field, is refused."""

    @dataclass
    class Written(Generic[T]):
        item: T
        token: str

        @model_serializer(mode="wrap")
        def write(self, handler: Any) -> Any:
            return {**handler(self), "token": "seen"}

    @dataclass
    class Same(Written[T], Generic[T]):
        more: int = 1

    @dataclass
    class Other(Written[T], Generic[T]):
        @model_serializer
        def write_other(self) -> Any:
            return {}

    @dataclass
    class Plain(Generic[T]):
        item: T
        token: str = ""

    @dataclass
    class Unwritten(Plain[T], Generic[T]):
        token: str = dataclasses.field(init=False)

        def __post_init__(self) -> None:
            self.token = "LEAK"

    @dataclass
    class Unread(Plain[T], Generic[T]):
        more: "Nowhere" = 1  # type: ignore[name-defined]  # noqa: F821

    render = JsonRenderer(Written[Masked])
    assert render(Same("LEAK", "LEAK")) == b'{"item":"***","token":"seen"}'
    with pytest.raises(ResultMismatch, match="Other has a model_serializer of its own"):
        render(Other("LEAK", "LEAK"))
    with pytest.raises(ResultMismatch, match="Unwritten hides or masks token"):
        JsonRenderer(Plain[Masked])(Unwritten("LEAK"))
    with pytest.raises(ResultMismatch, match="Unread cannot be read by Pydantic"):
        JsonRenderer(Plain[Masked])(Unread("LEAK"))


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
            function = (node.get("serialization") or {}).get("function") if isinstance(node.get("serialization"), dict) else None  # pyright: ignore
            if function is not None:
                found.add(f"{getattr(function, '__module__', '?')}.{getattr(function, '__qualname__', repr(function))}")
            pending.extend(node.values())  # pyright: ignore
        elif isinstance(node, list | tuple):
            pending.extend(node)  # pyright: ignore
    return found


PYDANTIC_TYPES: tuple[Any, ...] = (
    SecretStr, SecretBytes, Secret[int], AnyUrl, HttpUrl, PostgresDsn, IPv4Address, IPv6Address, IPv4Interface, IPv6Interface,
    IPv4Network, IPv6Network, Path, PurePosixPath, ImportString, Json, Json[int], JsonValue, Decimal, UUID, date, datetime, time,
    timedelta, bytes, complex, Fraction, collections.deque[int], collections.Counter[str], collections.OrderedDict[str, int],
    collections.defaultdict[str, int], typing.Sequence[int], typing.Iterable[int], typing.Mapping[str, int], frozenset[int],
    tuple[int, str], type[int], typing.Callable[[], int], Literal["a"], typing.Any, StrictStr, FiniteFloat, PastDate,
    Base64Str, Base64Bytes,
)  # fmt: skip


def test_the_functions_pydantic_writes_its_own_types_with_are_the_ones_listed() -> None:
    """A release of Pydantic that adds or renames one fails here. Until it is listed, Bast takes it for the app's own and
    writes the result by its declared type."""
    found = {name for tp in PYDANTIC_TYPES for name in _function_serializers(tp)}
    assert found == {name for name in output_types.LIBRARY_WRITERS if name.startswith("pydantic.")}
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
