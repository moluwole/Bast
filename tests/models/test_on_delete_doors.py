"""ON DELETE through every door, with tenancy and audit (17tnw2bu798, gap G33), on tests/apps/on_delete_doors.py and
the test database, so CI covers all five databases.

The generated delete of a parent nulls its set_null children through REST, GraphQL and MCP alike. The parent's delete
is audited once, and the children the action changes are not. Another organization's parent is refused as before,
and a read-only context refuses before any action runs. A restrict reference is a clean `validation_error`.
"""

from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import event

from bast import Settings, context, system
from bast._context import open_context
from bast.audit import AuditEntry
from bast.auth.models import User
from bast.errors import BastError
from bast.organizations.models import Organization
from bast.testing import TestClient, Via
from tests.testing.conftest import built_app

APP = "tests.apps.on_delete_doors"
SEED = system("seed")


@pytest.fixture
async def client(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[TestClient]:
    features = ("database", "auth", "organizations", "audit", "mcp", "realtime")
    async with built_app(APP, features, tmp_path, settings) as built, TestClient(built) as c:
        yield c


def _app() -> Any:
    import tests.apps.on_delete_doors as app

    return app


async def _caller(client: TestClient) -> tuple[Organization, User]:
    acme = await client.orgs.create("Acme")
    ada = await client.users.create(email="ada@example.test", org=acme, role="admin")
    return acme, ada


async def _owner_with_notes(org: Organization) -> tuple[int, list[int]]:
    """An owner, and two of org's notes stamped by it (one with both stamps)."""
    app = _app()
    async with context(actor=SEED, org=None):
        owner = app.OdrOwner(name="ada")
        await owner.save()
    async with context(actor=SEED, org=org.id):
        both = app.OdrNote(text="both", created_by_id=owner.id, updated_by_id=owner.id)
        one = app.OdrNote(text="one", created_by_id=owner.id)
        await both.save()
        await one.save()
    return owner.id, [both.id, one.id]


async def _stamps(org: Organization, note_ids: list[int]) -> list[tuple[Any, Any]]:
    app = _app()
    async with context(actor=SEED, org=org.id):
        notes = [await app.OdrNote.find_or_fail(id_) for id_ in note_ids]
    return [(getattr(note, "created_by_id"), getattr(note, "updated_by_id")) for note in notes]


async def _owner_exists(owner_id: int) -> bool:
    async with context(actor=SEED, org=None):
        return await _app().OdrOwner.find(owner_id) is not None


@contextmanager
def _writes(client: TestClient) -> Iterator[list[str]]:
    """The UPDATE and DELETE statements sent to the database inside the block."""
    statements: list[str] = []

    def record(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        if statement.lstrip().upper().startswith(("UPDATE", "DELETE")):
            statements.append(statement)

    engine = client.app.database.engine.sync_engine
    event.listen(engine, "before_cursor_execute", record)
    try:
        yield statements
    finally:
        event.remove(engine, "before_cursor_execute", record)


async def _delete_nulls_the_children(client: TestClient, via: Via) -> None:
    acme, ada = await _caller(client)
    owner_id, note_ids = await _owner_with_notes(acme)

    assert (await client.as_user(ada).call("delete_odr_owner", {"odr_owner_id": owner_id}, via=via)).ok() is None

    assert not await _owner_exists(owner_id)
    assert await _stamps(acme, note_ids) == [(None, None), (None, None)]


async def test_rest_delete_nulls_the_children(client: TestClient) -> None:
    await _delete_nulls_the_children(client, "rest")


async def test_graphql_delete_nulls_the_children(client: TestClient) -> None:
    await _delete_nulls_the_children(client, "graphql")


async def test_mcp_delete_tool_nulls_the_children(client: TestClient) -> None:
    await _delete_nulls_the_children(client, "tool")


async def test_the_delete_is_still_audited(client: TestClient) -> None:
    acme, ada = await _caller(client)
    owner_id, note_ids = await _owner_with_notes(acme)
    async with context(actor=SEED, org=None):
        before = max((entry.id for entry in await AuditEntry.query().get()), default=0)

    (await client.as_user(ada).call("delete_odr_owner", {"odr_owner_id": owner_id})).ok()

    async with context(actor=SEED, org=None):
        written = [entry for entry in await AuditEntry.query().order_by("id").get() if entry.id > before]
    assert [(e.action, e.outcome, e.record_id) for e in written] == [("delete_odr_owner", "succeeded", owner_id)]
    assert await _stamps(acme, note_ids) == [(None, None), (None, None)]


async def test_another_organizations_parent_is_still_refused(client: TestClient) -> None:
    app = _app()
    acme, _ = await _caller(client)
    other = await client.orgs.create("Other")
    bob = await client.users.create(email="bob@example.test", org=other, role="admin")
    async with context(actor=SEED, org=acme.id):
        project = app.OdrProject(name="p")
        await project.save()
        task = app.OdrTask(name="t", project_id=project.id)
        await task.save()

    with _writes(client) as statements:
        result = await client.as_user(bob).call("delete_odr_project", {"odr_project_id": project.id})

    result.assert_error("not_found")
    assert statements == []
    async with context(actor=SEED, org=acme.id):
        assert await app.OdrProject.find(project.id) is not None
        kept = await app.OdrTask.find_or_fail(task.id)
        assert getattr(kept, "project_id") == project.id


async def test_a_read_only_context_refuses_before_any_action(client: TestClient) -> None:
    acme, _ = await _caller(client)
    owner_id, note_ids = await _owner_with_notes(acme)
    reader = open_context(
        actor=system("reader"), org=None, via="internal", label="reader", defer_events=False, read_only=True, audit_writes=True
    )

    with _writes(client) as statements, pytest.raises(BastError, match="read-only"):
        async with reader:
            owner = await _app().OdrOwner.find_or_fail(owner_id)
            await owner.delete()

    assert statements == []
    assert await _owner_exists(owner_id)
    assert await _stamps(acme, note_ids) == [(owner_id, owner_id), (owner_id, None)]


async def test_restrict_through_rest_is_a_clean_invalid_input(client: TestClient) -> None:
    if client.app.database.engine.dialect.name == "sqlite":
        pytest.skip("SQLite in Bast does not enforce foreign keys")
    acme, ada = await _caller(client)
    owner_id, _ = await _owner_with_notes(acme)
    async with context(actor=SEED, org=None):
        await _app().OdrLock(label="l", owner_id=owner_id).save()

    result = await client.as_user(ada).call("delete_odr_owner", {"odr_owner_id": owner_id}, via="rest")

    result.assert_error("validation_error")
    assert result.status == 422
    assert "still referenced" in (result.message or "")
    assert await _owner_exists(owner_id)
