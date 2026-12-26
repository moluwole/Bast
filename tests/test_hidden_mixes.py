"""Whatever `main` hid before 17tnw2bwghf stays hidden: writing a result by its declared type must not start sending a key
that the value's own class hides. The app is tests/apps/hidden_mixes.py: every hidden value there is `LEAK`."""

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from bast import Settings
from bast.testing import ALL_DOORS, TestClient, Via
from tests.testing.conftest import built_app

EVERY_DOOR = pytest.mark.parametrize("via", ALL_DOORS)
SHOWN: dict[str, Any] = {
    "child_new_type": {},
    "child_new_type_model": {},
    "child_named_tuple": [{}],
    "child_generic": {"value": 1},
    "child_beside_row": [{"value": 1}, {}],
    "child_or_row": {},
    "grandchild_or_row": {},
    "grandchild_only": {},
    "child_serializer": {"token": "***"},
    "child_model_or_row": {},
    "child_generic_or_row": {"value": 1},
    "record_or_data": {"value": 1},
    "records_or_data": [{"value": 1}],
    "any_or_data": {"value": 1},
    "alias_any_or_data": {"value": 1},
    "any_beside_data": [{}, {"value": 1}],
    "dict_any_or_data": {"card": {}},
    "named_tuple_any": [{}, {}],
    "named_tuple_object": [{}, {}],
    "as_any": {"value": 1},
    "any_beside_bare_row": [{}, {"value": 1}],
    "any_or_row": {},
    "alias_any_or_row": {},
    "json_or_row": {},
    "bare_dict_or_row": {"card": {}},
    "dict_any_or_row": {"card": {}},
    "as_any_or_row": {"value": 1},
    "record_or_data_or_row": {"value": 1},
    "alias_argument_any": [],
    "later_row": {"value": 1},
    "later_rows": [{"value": 1}],
    "outer_row": {"value": 1, "row": {"value": 1}},
    "row_in_bare_row": {"value": {"value": 1}},
    "marked_parent_beside_row": [{}, {"value": 1}],
    "model_or_row": {"value": 1},
    "alias_argument": [1, {"value": 1}],
    "rows": [{"value": 1}, {"value": 1}],
    "described_row": {"value": 1, "note": "a"},
}
SENT = {"value": 1, "token": "LEAK"}
LIMITS: dict[str, Any] = {
    "limit_any_beside_row": [{}, SENT],
    "limit_named_tuple_any": [SENT, {}],
    "limit_child_beside_row": [SENT, {}],
    "limit_any_in_row": {**SENT, "meta": {}},
    "limit_any_or_row": SENT,
    "limit_record_or_row": SENT,
    "limit_data_beside_row": [{"value": 1}, SENT],
    "limit_data_or_row": SENT,
    "limit_box": {"row": SENT},
    "limit_page_data_or_row": {"items": [{"value": 1}, SENT], "next_cursor": None},
    "limit_enum_in_row": {"value": "red", "token": "LEAK"},
    "limit_literal_in_row": {"value": "a", "token": "LEAK"},
    "limit_sequence": [SENT],
    "limit_iterable": [SENT],
    "limit_collection": [SENT],
    "limit_default_dict": {"a": SENT},
    "limit_masked_row": {**SENT, "name": "seen"},
    "limit_plain_class": SENT,
}


@pytest.fixture
async def client(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[TestClient]:
    async with built_app("tests.apps.hidden_mixes", ("database", "mcp", "realtime"), tmp_path, settings) as built:
        async with TestClient(built) as c:
            yield c


def test_every_mix_is_tested(fresh_process: None) -> None:
    from tests.apps import hidden_mixes

    assert (tuple(hidden_mixes.MIXES), tuple(hidden_mixes.LIMITS)) == (tuple(SHOWN), tuple(LIMITS))


@EVERY_DOOR
@pytest.mark.parametrize("mix", SHOWN)
async def test_a_mix_hides_what_it_hid_before(client: TestClient, mix: str, via: Via) -> None:
    assert (await client.call(mix, {}, via=via)).ok() == SHOWN[mix]


@EVERY_DOOR
@pytest.mark.parametrize("mix", LIMITS)
async def test_a_documented_limit_sends_no_more_than_it_did(client: TestClient, mix: str, via: Via) -> None:
    """The row's key is sent, as before: another part of the type is not known to be safe."""
    assert (await client.call(mix, {}, via=via)).ok() == LIMITS[mix]


async def test_an_enum_beside_a_row_is_answered_as_before(client: TestClient) -> None:
    assert (await client.call("flag_beside_row", {}, via="graphql")).ok() == [1, SENT]
    for via in ("rest", "tool", "websocket"):
        assert (await client.call("flag_beside_row", {}, via=via)).error == "internal_error"
