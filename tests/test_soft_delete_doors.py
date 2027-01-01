"""Soft delete on every door (17tnw2bu95x): REST, GraphQL, the MCP tool door, the `/realtime` WebSocket and an
internal call (tests/apps/soft_delete_doors.py). A soft-deleted row answers not found to get, update and delete, and
is left out of a list, whether it is named by its id or by a public id. The generated delete calls `.delete()`, so
it follows `DELETE_MODE`: `soft` keeps the row, flagged, and `hard` removes it."""

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
import sqlalchemy as sa

from bast import Settings
from bast._context import context, system
from bast.settings import get_settings
from bast.testing import ALL_DOORS, TestClient, Via
from tests.testing.conftest import built_app

APP = "tests.apps.soft_delete_doors"
EVERY_DOOR = pytest.mark.parametrize("via", ALL_DOORS)
MODELS = pytest.mark.parametrize("singular", ["card", "badge"])
SYSTEM = system("test")


@pytest.fixture
async def client(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[TestClient]:
    async with built_app(APP, ("database", "mcp", "realtime"), tmp_path, settings) as built, TestClient(built) as c:
        yield c


def _model(singular: str) -> Any:
    import tests.apps.soft_delete_doors as module

    return getattr(module, singular.title())


async def _make(client: TestClient, singular: str, name: str) -> Any:
    """Create a row through REST; the id a client names it by."""
    return (await client.call(f"create_{singular}", {"name": name})).ok()["id"]  # a badge's is its public id


async def _flags(singular: str) -> dict[str, bool]:
    """Every row's `is_deleted`, by name, straight from the database."""
    table = _model(singular).__table__
    async with context(actor=SYSTEM, org=None) as ctx:
        rows = await ctx.session.execute(sa.select(table.c.name, table.c.is_deleted))
        return {name: bool(flag) for name, flag in rows}


def _names(listed: Any) -> list[str]:
    items = listed["items"] if isinstance(listed, dict) else listed
    return sorted(item["name"] for item in items)


@EVERY_DOOR
@MODELS
async def test_doors_get_list_update_delete_of_a_soft_deleted_row_answer_not_found(
    client: TestClient, via: Via, singular: str
) -> None:
    kept = await _make(client, singular, "kept")
    gone = await _make(client, singular, "gone")
    model = _model(singular)
    async with context(actor=SYSTEM, org=None):
        await (await model.find_or_fail(gone) if singular == "card" else await model.find_by_public_id(UUID(gone))).soft_delete()
    key = f"{singular}_id"
    assert (await client.call(f"get_{singular}", {key: gone}, via=via)).failed_with("not_found")
    assert (await client.call(f"update_{singular}", {key: gone, "name": "back"}, via=via)).failed_with("not_found")
    assert (await client.call(f"delete_{singular}", {key: gone}, via=via)).failed_with("not_found")
    assert _names((await client.call(f"list_{singular}s", {}, via=via)).ok()) == ["kept"]
    assert (await client.call(f"get_{singular}", {key: kept}, via=via)).ok()["name"] == "kept"
    assert await _flags(singular) == {"kept": False, "gone": True}  # untouched by the refused calls


@EVERY_DOOR
@MODELS
@pytest.mark.parametrize("mode", ["soft", "hard"])
async def test_door_delete_follows_delete_mode(
    client: TestClient, via: Via, singular: str, mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "delete_mode", mode)
    kept = await _make(client, singular, "kept")
    gone = await _make(client, singular, "gone")
    key = f"{singular}_id"
    (await client.call(f"delete_{singular}", {key: gone}, via=via)).ok()
    assert (await client.call(f"get_{singular}", {key: gone}, via=via)).failed_with("not_found")
    assert (await client.call(f"get_{singular}", {key: kept}, via=via)).ok()["name"] == "kept"
    assert await _flags(singular) == ({"kept": False, "gone": True} if mode == "soft" else {"kept": False})
