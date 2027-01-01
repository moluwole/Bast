"""What a client is told when an action saves a value its model refuses (17tnw2bvkjp, tests/apps/save_values.py): the
same `validation_error` naming the fields on every door, a hidden field's rule untold, and no value in the answer, the
log or the audit entry."""

import logging
import sys
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from bast import Bast
from bast._context import context, system
from bast.audit import AuditEntry
from bast.database import engine as bast_db
from bast.settings import Settings
from bast.testing import TestClient
from bast.testing.database import create_tables, drop_tables, test_database_url
from bast.testing.result import ALL_DOORS, Via

APP = "tests.apps.save_values"
FEATURES = ("database", "audit", "mcp", "realtime")
LABEL, PIN = "label-that-is-too-long", "pin-that-is-too-long"  # what the action writes, as the app spells them


@pytest.fixture
async def client(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[TestClient]:
    sys.modules.pop(APP, None)
    app = Bast(
        modules=[APP], features=FEATURES, settings=settings.model_copy(update={"database_url": test_database_url(tmp_path)})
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
async def test_a_client_is_told_the_fields_and_nothing_holds_the_values(
    client: TestClient, via: Via, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    result = await client.call("send_parcel", {}, via=via)
    result.assert_error(
        "validation_error",
        details={
            "label": [{"code": "string_too_long", "message": "String should have at most 8 characters"}],
            "pin": [{"code": "invalid_value", "message": "Invalid value"}],
        },
    )
    assert LABEL not in repr(vars(result)) and PIN not in repr(vars(result))
    told = [record for record in caplog.records if record.name.startswith("bast")]
    logged = "".join(logging.Formatter().format(record) for record in told)
    assert LABEL not in logged and PIN not in logged
    async with context(actor=system("test"), org=None):
        entries = await AuditEntry.query().get()
    assert [(entry.action, entry.outcome, entry.error) for entry in entries] == [("send_parcel", "failed", "InvalidInput")]
    stored = repr([vars(entry) for entry in entries])
    assert LABEL not in stored and PIN not in stored
