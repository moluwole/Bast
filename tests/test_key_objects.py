"""What Bast does today with an object as a dictionary key: it refuses most of them, and in some places sends the object's text.

These tests record a limit, they do not say how it should be: docs/limitations.md, "Where no type names the class". The app is
tests/apps/key_objects.py."""

import logging
import re
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast

import pytest

from bast import Settings
from bast.cache.api import encode_value
from bast.doors import error_details
from bast.errors import BastError
from bast.hooks import get_hooks
from bast.serialization import JsonRenderer, TemplateRenderer, dumps
from bast.testing import TestClient, Via
from tests.testing.conftest import built_app

EVERY_DOOR = pytest.mark.parametrize("via", ["rest", "graphql", "tool", "websocket"])


@pytest.fixture
async def client(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[TestClient]:
    async with built_app("tests.apps.key_objects", ("database", "mcp", "realtime"), tmp_path, settings) as built:
        async with TestClient(built) as c:
            yield c


@EVERY_DOOR
async def test_where_an_object_as_a_key_is_refused_today(client: TestClient, via: Via, caplog: pytest.LogCaptureFixture) -> None:
    from tests.apps.key_objects import REFUSED

    for name, (_, _, error) in REFUSED.items():
        caplog.clear()
        with caplog.at_level(logging.ERROR):
            answer = await client.call(f"refused_{name}", {}, via=via)
        assert answer.error == "internal_error", name
        assert re.search(error, caplog.text), name


@EVERY_DOOR
async def test_where_the_text_of_an_object_is_sent_as_a_key_today(client: TestClient, via: Via) -> None:
    from tests.apps.key_objects import SENT

    refused = {"written_by_a_key_serializer"} if via == "graphql" else set[str]()
    answers = {name: await client.call(f"sent_{name}", {}, via=via) for name in SENT}
    assert {name for name, answer in answers.items() if answer.error} == refused
    assert {name for name, answer in answers.items() if "token='LEAK'" in repr(answer.data)} == SENT.keys() - refused


def test_an_object_as_a_key_where_there_is_no_declared_type_today(fresh_process: None) -> None:
    from tests.apps.key_objects import Card, Holder, Out

    for write in (dumps, encode_value):
        for key in (Card(), Holder.CARD):
            with pytest.raises(TypeError, match="Cannot serialize a dict key of type"):
                write({"held": {key: 1}})
            assert "token=" in str(write(Out(held={key: 1})))
    error = BastError("no")
    cast(Any, error).details = {"held": {Card(): 1}}
    assert error_details(error) is None
    cast(Any, error).details = {"held": Out(held={Card(): 1})}
    assert "token='LEAK'" in str(error_details(error))


async def test_a_published_payload_with_an_object_as_a_key_today(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    published: list[str] = []

    async def publish(message: dict[str, Any]) -> None:
        published.append(str(message))

    monkeypatch.setattr(cast(Any, get_hooks().realtime).broker, "publish", publish)
    assert (await client.call("publish_key", {"in_an_object": False})).error == "internal_error"
    assert "Cannot serialize a dict key of type Card" in caplog.text
    assert published == []
    assert (await client.call("publish_key", {"in_an_object": True})).error is None
    assert len(published) == 1
    assert "token=" in published[0]


def test_a_page_template_gets_the_object_itself_as_a_key_today(fresh_process: None) -> None:
    from tests.apps.key_objects import REFUSED, SENT, Card, KeySheet

    def given(name: str) -> Any:
        output, make = SENT[name] if name in SENT else REFUSED[name][:2]
        return TemplateRenderer(JsonRenderer(output))(make())

    def key(held: Any) -> Any:
        return next(iter(held))

    for name in ("enum_member", "declared_enum"):
        assert isinstance(key(given(name)["held"]).value, Card), name
    assert isinstance(key(given("enum_member_in_a_deque")["held"][0]).value, Card)
    assert isinstance(key(given("value_of_an_enum")["held"].value), Card)
    assert isinstance(key(given("record")["held"]), KeySheet)
    for name in ("declared", "model", "field_of_a_record", "written_by_a_key_serializer"):
        with pytest.raises(TypeError, match="unhashable"):
            given(name)
