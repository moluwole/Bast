"""The generated CRUD tools (`Meta.tools`) with public ids: their schemas take the UUID, a get and a delete
work with it alone, an integer is refused, and nothing answered holds a primary key."""

import os
import sys
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from bast import Bast, Settings
from bast._context import context, system
from bast.database import engine as bast_db
from bast.models import registry
from tests.support.mcp import body, error, mcp_client, running
from tests.support.public_ids import SECRET, every_pk, ints_in

APP = "tests.apps.testing_app"


@pytest.fixture
async def app(tmp_path: Path, fresh_process: None) -> AsyncIterator[Bast]:
    sys.modules.pop(APP, None)
    url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/tools.db"
    built = Bast(
        modules=[APP], features=("database", "mcp"), settings=Settings(database_url=url, app_key=SECRET), public_ids="uid"
    )
    engine = built.database.engine
    try:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.create_all)
        async with running(built):
            yield built
    finally:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.drop_all)
        await engine.dispose()
        bast_db.reset()


async def test_generated_tools_name_records_by_uuid_only(app: Bast) -> None:
    from tests.apps.testing_app import Gizmo  # imported by the build, in this process

    async with context(actor=system("test"), org=None):
        gizmo = Gizmo(name="g")
        await gizmo.save()
    public = str(gizmo.uid)  # pyright: ignore[reportAttributeAccessIssue]
    async with mcp_client(app, {}) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
        assert tools["get_gizmo"].input_schema["properties"]["gizmo_id"]["format"] == "uuid"
        got = body(await client.call_tool("get_gizmo", {"gizmo_id": public}))
        listed = body(await client.call_tool("list_gizmos", {}))
        guessed = error(await client.call_tool("get_gizmo", {"gizmo_id": str(gizmo.id)}))
        refused_delete = error(await client.call_tool("delete_gizmo", {"gizmo_id": gizmo.id}))
        await client.call_tool("delete_gizmo", {"gizmo_id": public})
        gone = error(await client.call_tool("get_gizmo", {"gizmo_id": public}))
    assert got["id"] == public and [g["id"] for g in listed["items"]] == [public]
    assert guessed["code"] == refused_delete["code"] == "validation_error"
    assert gone["code"] == "not_found"
    assert not ints_in([got, listed]) & ({gizmo.id} | await every_pk())
