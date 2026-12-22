"""The change log on every door (17tnw2bu95x, item 5): REST, GraphQL, the MCP tool door, the `/realtime` WebSocket
and an internal call (tests/apps/change_log_doors.py). A delete writes exactly one entry, `deleted` under
`DELETE_MODE=hard` and `soft_deleted` under `soft`; a restore one `restored`; a force delete one `deleted`. Each entry
names the door, and the caller's User-Agent and address. A rolled-back savepoint, a failed action and a refused
save leave no entry."""

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from bast import Settings
from bast._context import context, system
from bast.change_log import ChangeEntry
from bast.errors import InvalidInput
from bast.settings import get_settings
from bast.testing import ALL_DOORS, TestClient, Via
from tests.testing.conftest import built_app

APP = "tests.apps.change_log_doors"
EVERY_DOOR = pytest.mark.parametrize("via", ALL_DOORS)
SYSTEM = system("test")
AGENT = "ChangeLogTest/1.0"


@pytest.fixture
async def client(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[TestClient]:
    async with built_app(APP, ("database", "audit", "mcp", "realtime"), tmp_path, settings) as built, TestClient(built) as c:
        yield c


def _app() -> Any:
    import tests.apps.change_log_doors as module

    return module


async def _entries() -> list[ChangeEntry]:
    async with context(actor=SYSTEM, org=None):
        return list(await ChangeEntry.query().order_by("id").get())


async def _since(mark: int) -> list[tuple[str, int | None, str]]:
    return [(entry.action, entry.target_id, entry.via) for entry in (await _entries())[mark:]]


async def _note(name: str = "n") -> int:
    async with context(actor=SYSTEM, org=None):
        note = _app().Note(name=name)
        await note.save()
        return note.id


@EVERY_DOOR
@pytest.mark.parametrize("mode", ["hard", "soft"])
async def test_door_delete_writes_one_entry(
    client: TestClient, via: Via, mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "delete_mode", mode)
    note_id = await _note()
    mark = len(await _entries())
    (await client.call("delete_note", {"note_id": note_id}, via=via)).ok()
    action = "soft_deleted" if mode == "soft" else "deleted"
    assert await _since(mark) == [(action, note_id, via)]
    entry = (await _entries())[-1]
    if mode == "soft":
        assert entry.changes == {"before": {}, "after": {}}  # the flip is the action
    else:
        assert entry.changes["before"]["name"] == "n"


@EVERY_DOOR
async def test_restore_writes_one_restored(client: TestClient, via: Via) -> None:
    note_id = await _note()
    async with context(actor=SYSTEM, org=None):
        await (await _app().Note.find_or_fail(note_id)).soft_delete()
    mark = len(await _entries())
    (await client.call("restore_note", {"note_id": note_id}, via=via)).ok()
    assert await _since(mark) == [("restored", note_id, via)]


@EVERY_DOOR
@pytest.mark.parametrize("deleted", [False, True])
async def test_force_delete_writes_one_deleted(client: TestClient, via: Via, deleted: bool) -> None:
    note_id = await _note()
    if deleted:
        async with context(actor=SYSTEM, org=None):
            await (await _app().Note.find_or_fail(note_id)).soft_delete()
    mark = len(await _entries())
    (await client.call("purge_note", {"note_id": note_id}, via=via)).ok()
    assert await _since(mark) == [("deleted", note_id, via)]


async def test_repeat_soft_delete_and_restore_write_nothing(client: TestClient) -> None:
    note_id = await _note()
    async with context(actor=SYSTEM, org=None):
        note = await _app().Note.find_or_fail(note_id)
        await note.restore()  # live already
        await note.soft_delete()
        await note.soft_delete()  # deleted already
        await note.restore()
        await note.restore()
    assert [action for action, _, _ in await _since(0)] == ["created", "soft_deleted", "restored"]


async def test_user_agent_and_address_recorded_rest(client: TestClient) -> None:
    response = await client.rest.post("/api/notes", json={"name": "x"}, headers={"User-Agent": AGENT})
    assert response.status_code == 201, response.text
    [entry] = await _entries()
    assert (entry.action, entry.via, entry.user_agent, entry.client_address) == ("created", "rest", AGENT, "127.0.0.0")  # AUDIT_CLIENT_ADDRESS=truncate


async def test_user_agent_and_address_recorded_websocket(client: TestClient) -> None:
    async with client.websocket(headers={"User-Agent": AGENT}, client_address=("203.0.113.9", 50000)) as socket:
        answer = await socket.call("create_note", {"name": "x"})
    assert answer["type"] == "result", answer
    [entry] = await _entries()
    assert (entry.action, entry.via, entry.user_agent, entry.client_address) == (
        "created", "websocket", AGENT, "203.0.113.0"  # the network: AUDIT_CLIENT_ADDRESS=truncate
    )


async def test_internal_call_records_no_caller(client: TestClient) -> None:
    (await client.call("create_note", {"name": "x"}, via="internal")).ok()
    [entry] = await _entries()
    assert (entry.via, entry.user_agent, entry.client_address) == ("internal", None, None)


async def test_failed_hook_savepoint_leaves_no_entry(client: TestClient) -> None:
    async with context(actor=SYSTEM, org=None):
        fragile = _app().Fragile(name="f")
        await fragile.save()
        with pytest.raises(InvalidInput, match="refuses"):
            await fragile.soft_delete()
        await _app().Note(name="kept").save()
    entries = await _entries()
    assert [(entry.action, entry.target_type) for entry in entries] == [("created", "fragiles"), ("created", "notes")]
    assert entries[1].changes["after"]["name"] == "kept"  # not the note the hook wrote


@EVERY_DOOR
async def test_failed_action_leaves_no_entry(client: TestClient, via: Via) -> None:
    assert (await client.call("write_then_fail", {}, via=via)).failed_with("validation_error")
    assert await _entries() == []


async def test_refused_save_leaves_no_entry(client: TestClient) -> None:
    async with context(actor=SYSTEM, org=None):
        await _app().Note(name="first", code="dup").save()
    with pytest.raises(Exception):  # noqa: B017,PT011  # the refused row fails the context as a whole
        async with context(actor=SYSTEM, org=None):
            await _app().Note(name="other").save()
            with pytest.raises(InvalidInput):
                await _app().Note(name="second", code="dup").save()
    assert [entry.changes["after"]["name"] for entry in await _entries()] == ["first"]
