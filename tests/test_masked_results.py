"""GraphQL sends what a serializer writes, never the value it masks, as the other doors do (17tnw2bwhuc). The app is
tests/apps/masked_results.py: every value there that must not be sent is `LEAK`."""

import dataclasses
import re
from collections.abc import AsyncIterator, Iterable
from pathlib import Path
from typing import Any, cast

import pydantic
import pytest
from pydantic import TypeAdapter, field_serializer

from bast import Settings
from bast.output_types import may_hold_records, serializes_itself
from bast.testing import TestClient, Via
from tests.testing.conftest import built_app

EVERY_DOOR = pytest.mark.parametrize("via", ["rest", "graphql", "tool", "websocket"])
STAMP = {"at": "2026-01-02T00:00:00Z", "price": "1000"}


@pytest.fixture
async def client(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[TestClient]:
    async with built_app("tests.apps.masked_results", ("database", "mcp", "realtime"), tmp_path, settings) as built:
        async with TestClient(built) as c:
            yield c


async def _answers(client: TestClient, forms: Iterable[str], via: Via) -> dict[str, Any]:
    """What each action answers; its error in place of an answer it could not give."""
    answers: dict[str, Any] = {}
    for form in forms:
        result = await client.call(f"show_{form}", {}, via=via)
        answers[form] = result.data if result.error is None else result.error
    return answers


def _graphql_types(client: TestClient) -> tuple[dict[str, str], dict[str, str]]:
    """The body of each object type of the schema, and the type of each action's field."""
    types = dict(re.findall(r"^type (\w+) \{\n(.*?)\n\}", client.app.graphql_schema.as_str(), re.DOTALL | re.MULTILINE))
    return types, dict(re.findall(r"^  show(\w+): (\S+)$", types["Query"], re.MULTILINE))


def _field(form: str) -> str:
    return "".join(word.title() for word in form.split("_"))


@EVERY_DOOR
async def test_a_class_with_a_serializer_is_sent_as_it_writes(client: TestClient, via: Via) -> None:
    from tests.apps.masked_results import CLASSES

    assert await _answers(client, CLASSES, via) == {form: written for form, (_, written) in CLASSES.items()}


@EVERY_DOOR
async def test_a_field_whose_type_holds_a_serializer_is_sent_as_it_writes(client: TestClient, via: Via) -> None:
    from tests.apps.masked_results import MARKED

    assert await _answers(client, MARKED, via) == {form: written for form, (_, written) in MARKED.items()}


@EVERY_DOOR
async def test_so_is_one_inside_another_type_or_around_a_whole_one(client: TestClient, via: Via) -> None:
    from tests.apps.masked_results import FORMS

    assert await _answers(client, FORMS, via) == {form: written for form, (_, _, written) in FORMS.items()}


@EVERY_DOOR
async def test_a_number_beside_a_serializer_is_sent_as_its_type_says(client: TestClient, via: Via) -> None:
    from tests.apps.masked_results import NUMBERS

    answers = await _answers(client, NUMBERS, via)
    if via == "graphql":  # its type has the declared fields only
        answers["open_numbers"]["more"] = NUMBERS["open_numbers"][2]["more"]
    # By their text: `1.0 == 1 == True`. GraphQL's own JSON writes a float as `1.0` too.
    assert {form: repr(answer) for form, answer in answers.items()} == {
        form: repr(sent) for form, (_, _, sent) in NUMBERS.items()
    }


@EVERY_DOOR
async def test_what_a_wrap_serializer_puts_under_a_declared_field_follows_its_type(client: TestClient, via: Via) -> None:
    from tests.apps.masked_results import PUT

    assert await _answers(client, PUT, via) == {form: sent for form, (_, _, sent) in PUT.items()}


@EVERY_DOOR
async def test_a_number_past_64_bits_from_a_serializer_is_an_error_that_does_not_name_it(
    client: TestClient, via: Via, caplog: pytest.LogCaptureFixture
) -> None:
    from tests.apps.masked_results import SECRET, TOO_BIG

    for form in TOO_BIG:
        result = await client.call(f"show_{form}", {}, via=via)
        assert result.error == "internal_error", form
        for value in (2**70, SECRET):
            assert str(value) not in repr(result) + repr(result.data) + caplog.text, form


async def test_a_bigint_marked_only_with_serialize_as_any_stays_a_bigint_on_graphql(client: TestClient) -> None:
    from tests.apps.masked_results import BIG

    assert _graphql_types(client)[1]["AsAnyBig"] == "BigInt"
    assert (await client.call("show_as_any_big", {}, via="graphql")).data == str(BIG)


async def test_such_a_class_is_json_in_the_graphql_schema(client: TestClient) -> None:
    from tests.apps.masked_results import CLASSES, MARKED

    types, fields = _graphql_types(client)
    masked = {**CLASSES, **MARKED}
    assert {form: fields[_field(form)] for form in masked} == dict.fromkeys(masked, "JSON")
    assert not {cls.__name__ for cls, _ in masked.values()} & set(types)


async def test_only_its_place_is_json_in_a_type_that_holds_it(client: TestClient) -> None:
    types, fields = _graphql_types(client)
    assert (types["Holder"], types["ListHolder"], types["ByFieldPage"].split("\n")[0]) == (
        "  row: JSON!", "  rows: [JSON!]!", "  items: [JSON!]!",
    )  # fmt: skip
    assert types["AsAnyComputed"] == types["AsAnyAliasField"] == "  row: JSON!"
    assert fields["Listed"] == "[JSON!]" and fields["Optional"] == "JSON"


async def test_a_serializer_in_the_return_type_makes_the_whole_result_json(client: TestClient) -> None:
    _, fields = _graphql_types(client)
    forms = (
        "Whole", "WholeAlias", "WholeListed", "WholeList", "WholeOptional", "GenericWhole", "AsAny", "AsAnyListed", "AsAnyMore",
        "Big", "BigOptional", "BigListed", "BigList", "BigKeyed",
    )  # fmt: skip
    assert {form: fields[form] for form in forms} == dict.fromkeys(forms, "JSON")


async def test_a_class_whose_children_are_written_by_their_own_class_is_json(client: TestClient) -> None:
    types, fields = _graphql_types(client)
    assert not {"Polymorphic", "PolymorphicCard"} & set(types)
    assert fields["Polymorphic"] == fields["PolymorphicCard"] == "JSON"


async def test_a_query_that_selects_its_fields_is_refused(client: TestClient) -> None:
    result = await client.call("show_by_field", {}, via="graphql", select="value token")
    assert result.error == "bad_request" and "LEAK" not in repr(result)


async def test_a_class_with_no_serializer_keeps_its_type(client: TestClient) -> None:
    types, fields = _graphql_types(client)
    assert fields["NoSerializer"] == "NoSerializer"
    assert types["NoSerializer"] == "  value: Int!\n  names: [String!]!\n  tree: JSON"


@EVERY_DOOR
async def test_what_a_serializer_returns_is_spelled_the_same_for_both_kinds_of_dataclass(client: TestClient, via: Via) -> None:
    forms = ("standard_stamp", "pydantic_stamp")
    assert await _answers(client, forms, via) == dict.fromkeys(forms, STAMP)


def _pydantic_runs_a_serializer(cls: type) -> bool:
    """Whether the serializer Pydantic builds for `cls` (whose fields are plain) calls a function."""
    pending: list[Any] = [TypeAdapter(cls).core_schema]
    while pending:
        node = pending.pop()
        if isinstance(node, dict):
            schema = cast(dict[str, Any], node)
            written: dict[str, Any] = schema.get("serialization") or {}
            if written.get("type") in ("function-plain", "function-wrap"):
                return True
            pending.extend(schema.values())
        elif isinstance(node, list):
            pending.extend(cast(list[Any], node))
    return False


def test_bast_finds_a_serializer_exactly_where_pydantic_runs_one(fresh_process: None) -> None:
    """`serializes_itself` reads Pydantic's private record: this fails when a release of Pydantic changes it."""
    from tests.apps import masked_results as app

    without = (app.Plain, app.PydanticPlain, app.Shown, app.Box)
    for cls in (*(cls for cls, _ in app.CLASSES.values()), app.PydanticMasked, app.ShownMasked, *without):
        assert serializes_itself(cls) is _pydantic_runs_a_serializer(cls) is (cls not in without), cls


def test_asking_leaves_the_class_as_it_was(fresh_process: None) -> None:
    from tests.apps.masked_results import MixinFirst

    before = dict(vars(MixinFirst))
    assert serializes_itself(MixinFirst)
    assert dict(vars(MixinFirst)) == before


@pytest.mark.parametrize("decorate", [dataclasses.dataclass, pydantic.dataclasses.dataclass])
def test_a_class_with_a_serializer_may_hold_a_record(decorate: Any) -> None:
    @decorate
    class Card:
        token: str

        @field_serializer("token")
        def write(self, value: str) -> Any:
            return value

    assert may_hold_records(Card)
