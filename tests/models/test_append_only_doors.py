"""The generated actions of an append-only model (tests/apps/append_only_doors.py, 17tnw2bwru7): list, get and create work
on every door, and no door offers an update or a delete."""

import sys
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from bast import Bast
from bast.database import engine as bast_db
from bast.settings import Settings
from bast.testing import TestClient
from bast.testing.database import create_tables, drop_tables, test_database_url
from bast.testing.result import ALL_DOORS, Via

APP = "tests.apps.append_only_doors"
FEATURES = ("database", "mcp", "realtime", "storage")


@pytest.fixture
async def client(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[TestClient]:
    sys.modules.pop(APP, None)
    app = Bast(
        modules=[APP],
        features=FEATURES,
        settings=settings.model_copy(
            update={"database_url": test_database_url(tmp_path), "storage_root": str(tmp_path / "store")}
        ),
    )
    engine = app.database.engine
    try:
        await create_tables(engine)
        async with TestClient(app) as running:
            yield running
    finally:
        try:
            await drop_tables(engine)
        finally:
            await engine.dispose()
            bast_db.reset()


@pytest.mark.parametrize("via", ALL_DOORS)
async def test_create_get_and_list(client: TestClient, via: Via) -> None:
    made = (await client.call("create_receipt", {"memo": "a"}, via=via)).ok()
    assert (await client.call("get_receipt", {"receipt_id": made["id"]}, via=via)).ok()["memo"] == "a"
    assert [item["memo"] for item in (await client.call("list_receipts", {}, via=via)).ok()["items"]] == ["a"]


async def test_no_door_changes_or_deletes_one(client: TestClient) -> None:
    made = (await client.call("create_receipt", {"memo": "a"}, via="rest")).ok()
    url = f"/api/receipts/{made['id']}"
    assert (await client.rest.get(url)).status_code == 200
    for method in ("PATCH", "PUT", "DELETE"):
        assert (await client.rest.request(method, url, json={"memo": "b"})).status_code == 405, method

    names = {tool["name"] for tool in await client.tools()}
    assert {"create_receipt", "get_receipt", "list_receipts"} <= names
    assert not names & {"update_receipt", "delete_receipt"}
    schema = client.app.graphql_schema.as_str()
    assert "createReceipt" in schema and "updateReceipt" not in schema and "deleteReceipt" not in schema
