"""A row the database refuses for a model's `Meta.indexes` or `Meta.checks` (a duplicate, a value out of range) is
`validation_error` (InvalidInput, 422 over REST) on every door, never `internal_error` (ticket 17tnw2bu3a6). On the test database, so CI covers
every database: MySQL and MariaDB report a broken CHECK as an `OperationalError` (3819, 4025), not an
`IntegrityError`."""

from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from bast import Settings
from bast.testing import ALL_DOORS, TestClient, Via
from tests.testing.conftest import built_app

EVERY_DOOR = pytest.mark.parametrize("via", ALL_DOORS)


@pytest.fixture
async def client(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[TestClient]:
    async with built_app("tests.apps.schema_rules", ("database", "mcp", "realtime"), tmp_path, settings) as built, TestClient(built) as c:
        yield c


@EVERY_DOOR
@pytest.mark.parametrize("action", ["create_gauge", "add_gauge"])
async def test_a_duplicate_is_a_client_error(client: TestClient, via: Via, action: str) -> None:
    assert (await client.call(action, {"code": "t1", "unit": "c", "level": 5}, via=via)).ok()
    result = await client.call(action, {"code": "t1", "unit": "c", "level": 6}, via=via)
    result.assert_error("validation_error")


@EVERY_DOOR
@pytest.mark.parametrize("action", ["create_gauge", "add_gauge"])
async def test_an_out_of_range_value_is_a_client_error(client: TestClient, via: Via, action: str) -> None:
    result = await client.call(action, {"code": "t2", "unit": "c", "level": 101}, via=via)
    result.assert_error("validation_error")
    assert (await client.call(action, {"code": "t2", "unit": "c", "level": 100}, via=via)).ok()
