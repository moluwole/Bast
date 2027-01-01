"""A `None` a result's type allows is answered, and one it does not allow is refused (17tnw2bwgha)."""

import enum
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, Literal, TypedDict

import pytest
import typing_extensions
from pydantic import JsonValue, RootModel, create_model

from bast import Settings
from bast._context import context, system

from bast.serialization import ResultMismatch, renderer_for
from bast.testing import TestClient, Via
from tests.testing.conftest import built_app

BOTH: tuple[Via, ...] = ("rest", "graphql")
KINDS = ("model", "data", "keys")
ALLOWED: dict[str, Any] = {
    "json": None,
    "maybe": None,
    "literal": None,
    "string_literal": None,
    "json_items": [None],
    "maybe_items": [None],
    "tree": {"a": None},
}
"""What each field of the app's `ALLOWED` answers."""
REFUSED = ("union", "alias", "alias_items")
WHOLE = ("whole_maybe", "whole_alias", "whole_literal", "whole_json", "whole_union")

type MaybeOf[V] = V | None
type Same[V] = V
Json = typing_extensions.TypeAliasType("Json", "dict[str, Json] | None")


class Plain(TypedDict):
    value: int


class Root(RootModel[int | None]):
    pass


class Level(enum.Enum):
    NONE = None
    HIGH = 1


@pytest.fixture
async def client(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[TestClient]:
    async with built_app("tests.apps.none_results", ("database",), tmp_path, settings) as built, TestClient(built) as c:
        yield c


async def _saved() -> int:
    from tests.apps.none_results import NoneNote

    async with context(actor=system("test"), org=None):
        return await NoneNote.query().count()


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("name", ALLOWED)
async def test_a_field_answers_a_none_its_type_allows(client: TestClient, name: str, kind: str) -> None:
    for via in BOTH:
        for call in (f"{name}_{kind}", f"save_{name}_{kind}"):
            assert (await client.call(call, {}, via=via)).ok() == {"raw": ALLOWED[name]}, (via, call)
    assert await _saved() == len(BOTH)


@pytest.mark.parametrize("name", WHOLE)
async def test_a_whole_result_answers_a_none_its_type_allows(client: TestClient, name: str) -> None:
    for via in BOTH:
        assert (await client.call(name, {}, via=via)).ok() is None, via


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("name", REFUSED)
async def test_a_none_the_type_does_not_allow_is_refused_and_saves_nothing(client: TestClient, name: str, kind: str) -> None:
    for via in BOTH:
        for call in (f"{name}_{kind}", f"save_{name}_{kind}"):
            assert (await client.call(call, {}, via=via)).failed_with("internal_error"), (via, call)
    assert await _saved() == 0


@pytest.mark.parametrize("tp", [Same[Any], Same[Same[int | None]], Json, Same[MaybeOf[int]], int | Json], ids=str)
def test_nested_aliases_that_allow_none(tp: Any) -> None:
    out = create_model("Out", raw=(tp, ...))
    assert renderer_for(out)(out.model_construct(raw=None)) == b'{"raw":null}'


@pytest.mark.parametrize(
    "tp",
    [int, int | str, Same[int], Same[Same[int]], Same[int | str], Literal["a"], int | Literal["a"], Plain, Same[Plain], list[int], dict[str, Any]],
    ids=str,
)
def test_none_is_refused_where_the_type_does_not_allow_it(tp: Any) -> None:
    out = create_model("Out", raw=(tp, ...))
    with pytest.raises(ResultMismatch, match="got NoneType at raw"):
        renderer_for(out)(out.model_construct(raw=None))


@pytest.mark.parametrize("tp", [Root, Level, Same[Root], Same[Level], int | Root], ids=str)
def test_a_type_written_as_null_does_not_take_a_none_itself(tp: Any) -> None:
    """GraphQL shows the field as nullable, for `Root(None)` and `Level.NONE`; `None` is neither."""
    from bast.output_types import may_be_null

    assert may_be_null(tp) and not may_be_null(tp, written=False)
    out = create_model("Out", raw=(tp, ...))
    with pytest.raises(ResultMismatch, match="got NoneType at raw"):
        renderer_for(out)(out.model_construct(raw=None))


@pytest.mark.parametrize(("tp", "value"), [(Root, Root(None)), (Level, Level.NONE), (Same[Root], Root(None))], ids=str)
def test_the_value_it_writes_as_null_is_answered(tp: Any, value: Any) -> None:
    out = create_model("Out", raw=(tp, ...))
    assert renderer_for(out)(out.model_construct(raw=value)) == b'{"raw":null}'
