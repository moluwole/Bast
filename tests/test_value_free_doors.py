"""No door answers a refused input with the value the caller sent (17tnw2bu3tv): REST, GraphQL (a resolver's
`validation_error`), MCP, the `/realtime` WebSocket and an internal call give the same value-free details, and
nothing Bast logs holds the value."""

import logging
import sys
from collections.abc import AsyncIterator
from typing import Any

import pytest

from bast import Bast
from bast.settings import Settings
from bast.testing import TestClient
from bast.testing.result import Via

APP = "tests.apps.value_echo"
DOORS: tuple[Via, ...] = ("rest", "graphql", "tool", "websocket", "internal")
MARKER = "hunter2SECRET"


@pytest.fixture
async def client(settings: Settings, fresh_process: None) -> AsyncIterator[TestClient]:
    sys.modules.pop(APP, None)
    app = Bast(modules=[APP], features=("mcp", "realtime"), settings=settings)
    async with TestClient(app) as running:
        yield running


@pytest.mark.parametrize("via", DOORS)
@pytest.mark.parametrize(
    ("inputs", "details"),
    [
        ({"ident": MARKER}, {"ident": [{"code": "uuid_parsing", "message": "Input should be a valid UUID"}]}),
        (
            {"pet": {"kind": MARKER}},
            {
                "pet": [
                    {
                        "code": "union_tag_invalid",
                        "message": "Input tag found using 'kind' does not match any of the expected tags: 'cat', 'dog'",
                    }
                ]
            },
        ),
        ({"codes": [1]}, {"codes": [{"code": "too_short", "message": "List should have at least 2 items after validation"}]}),
        ({"tz": MARKER}, {"tz": [{"code": "zoneinfo_str", "message": "Input should be a valid IANA time zone"}]}),
        ({"size": f"12 {MARKER}"}, {"size": [{"code": "byte_size_unit", "message": "Could not interpret the byte unit"}]}),
    ],
)
async def test_a_refused_value_is_not_repeated_on_any_door(
    client: TestClient, via: Via, inputs: dict[str, Any], details: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.DEBUG):
        result = await client.call("take", inputs, via=via)
    result.assert_error("validation_error")
    assert result.details == details
    assert MARKER not in (result.raw.text if result.raw is not None else repr(result))
    assert MARKER not in caplog.text


KEY_DOORS: tuple[Via, ...] = ("rest", "tool", "websocket", "internal")  # GraphQL refuses unknown keys itself


@pytest.mark.parametrize("via", KEY_DOORS)
@pytest.mark.parametrize(
    ("inputs", "details"),
    [
        (
            {"profile": {"owner@tenant.example": MARKER}},
            {"profile": [{"code": "extra_forbidden", "message": "Extra inputs are not permitted"}]},
        ),
        (
            {"profile": {"colour": MARKER}},
            {"profile.colour": [{"code": "extra_forbidden", "message": "Extra inputs are not permitted"}]},
        ),
        (
            {"profile": {"first-name": 5}},
            {"profile.first-name": [{"code": "string_type", "message": "Input should be a valid string"}]},
        ),
        (
            {"scores": {"owner@tenant.example": MARKER}},
            {"scores": [{"code": "int_parsing", "message": "Input should be a valid integer, unable to parse string as an integer"}]},
        ),
        (
            {"scores": {"alice": MARKER}},
            {"scores.alice": [{"code": "int_parsing", "message": "Input should be a valid integer, unable to parse string as an integer"}]},
        ),
    ],
)
async def test_a_key_the_caller_chose_is_named_only_when_it_is_a_name(
    client: TestClient, via: Via, inputs: dict[str, Any], details: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.DEBUG):
        result = await client.call("take", inputs, via=via)
    result.assert_error("validation_error")
    assert result.details == details
    shown = result.raw.text if result.raw is not None else repr(result)
    assert MARKER not in shown and "owner@tenant.example" not in shown
    assert MARKER not in caplog.text and "owner@tenant.example" not in caplog.text


async def test_a_mapping_key_on_graphql_is_named_only_when_it_is_a_name(client: TestClient) -> None:
    result = await client.call("take", {"scores": {"owner@tenant.example": MARKER}}, via="graphql")
    assert result.details == {
        "scores": [{"code": "int_parsing", "message": "Input should be a valid integer, unable to parse string as an integer"}]
    }
