"""A typed result that does not match its declared type fails the action before it commits, on every door:
REST, GraphQL, MCP, the WebSocket and calls from code. The row the action wrote is rolled back, the audit
entry says "failed" (once), and the caller gets `internal_error` (or `ResultMismatch`, from code)."""

import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from bast import Bast
from bast._context import context, system
from bast.database import engine as bast_db
from bast.serialization import ResultMismatch
from bast.testing import TestClient, assert_audited, assert_not_audited
from bast.testing.database import create_tables, drop_tables, test_database_url

MODULE = "tests.apps.typed_rollback"
ACTIONS = (
    "pack_dict_for_model", "pack_none_for_list", "pack_missing_key", "pack_none_in_alias", "pack_object_at_literal",
    "pack_wrong_literal",
)


@pytest.fixture
async def client(tmp_path: Path, settings: Any, fresh_process: None) -> AsyncIterator[TestClient]:
    sys.modules.pop(MODULE, None)
    app = Bast(
        modules=[MODULE], features=("database", "audit", "mcp", "realtime"),
        settings=settings.model_copy(update={"database_url": test_database_url(tmp_path)}),
    )
    engine = app.database.engine
    try:
        await create_tables(engine)
        async with TestClient(app) as test_client:
            yield test_client
    finally:
        try:
            await drop_tables(engine)
        finally:
            await engine.dispose()
            bast_db.reset()


async def crate_labels() -> list[str]:
    crate = sys.modules[MODULE].RollbackCrate
    async with context(actor=system("test"), org=None):
        return [row.label for row in await crate.query().get()]


@pytest.mark.parametrize("action", ACTIONS)
@pytest.mark.parametrize("via", ["rest", "graphql", "tool", "websocket"])
async def test_a_mismatched_result_rolls_back_and_is_audited_failed(client: TestClient, via: Any, action: str) -> None:
    result = await client.call(action, {}, via=via)
    assert result.failed_with("internal_error"), (via, action, result)
    assert await crate_labels() == []
    await assert_audited(action=action, outcome="failed", via=via, count=1)
    await assert_not_audited(action=action, outcome="succeeded")


@pytest.mark.parametrize("action", ACTIONS)
async def test_a_mismatched_result_from_code_rolls_back_and_is_audited_failed(client: TestClient, action: str) -> None:
    with pytest.raises(ResultMismatch):
        await client.call(action, {}, via="internal")
    assert await crate_labels() == []
    await assert_audited(action=action, outcome="failed", via="internal", count=1)
