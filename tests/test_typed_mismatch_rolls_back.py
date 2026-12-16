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
    "pack_wrong_literal", "pack_bad_bytes",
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


@pytest.mark.parametrize("via", ["rest", "graphql", "tool", "websocket", "internal"])
async def test_bytes_that_are_not_utf8_are_refused_naming_no_byte(
    client: TestClient, via: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """Refused before the commit, as every mismatch is (on GraphQL too, whose presenter would write it after);
    neither the answer nor the log holds a byte of the value."""
    import logging

    with caplog.at_level(logging.DEBUG):
        if via == "internal":
            with pytest.raises(ResultMismatch) as raised:
                await client.call("pack_bad_bytes", {}, via=via)
            answer = str(raised.value)
        else:
            result = await client.call("pack_bad_bytes", {}, via=via)
            assert result.failed_with("internal_error"), (via, result)
            answer = str(result.raw.text if result.raw is not None else result.message)
    logged = caplog.text + "".join(str(record.exc_info[1]) for record in caplog.records if record.exc_info)
    for leak in ("0xff", "\\xff", "\xff", "0xfe"):
        assert leak not in logged and leak not in answer, (via, leak)
    assert await crate_labels() == []
