"""Driver debug logs never carry a statement's parameters: an audited action whose input the audit
redaction hides must not have that value written out by the database driver's or SQLAlchemy's
loggers, even with every logger at DEBUG (aiosqlite logs each call, SQL and parameters included)."""

import logging
from collections.abc import Iterator
from typing import Any

import pytest

from bast import Model, field, policy, run_action
from bast._context import Actor
from bast.actions import ActionSpec
from bast.audit import REDACTED, AuditEntry
from bast.crud import generate_crud
from bast.database.engine import Database
from bast.models import registry as models_registry

SECRET_PIN = "PIN-7d1f-never-logged"


@pytest.fixture
def safe() -> Iterator[Any]:
    """A model with a hidden field: the audit entry of its `create` redacts it, the row stores it."""

    class DriverLogSafe(Model):
        label: str
        pin_code: str = field(hidden=True, read_only=False)

        class Meta:
            global_model = True
            expose = ["create"]

    try:
        yield DriverLogSafe
    finally:
        models_registry.unregister("DriverLogSafe")


def _create(model: Any) -> ActionSpec:
    [spec] = [spec for spec in generate_crud(model) if spec.name.startswith("create_")]
    return spec


def _rendered(record: logging.LogRecord) -> str:
    text = record.getMessage()
    if record.exc_info and record.exc_info[1] is not None:
        text += repr(record.exc_info[1])
    return text + repr(record.args)


async def test_a_redacted_input_never_reaches_the_driver_debug_logs(
    safe: Any, database: Database, caplog: pytest.LogCaptureFixture
) -> None:
    spec = _create(safe)
    policy(spec.policy)(lambda actor, record: True)
    caplog.set_level(logging.DEBUG)  # the root: every logger without a level of its own, aiosqlite's included
    caplog.set_level(logging.DEBUG, logger="sqlalchemy.engine")  # as an app that turns SQL logging on would

    await run_action(
        spec,
        {"label": "front", "pin_code": SECRET_PIN},
        actor=Actor(type="user", id="1"),
        organization_id=None,
        via="internal",
    )
    async with database.session() as session:  # the stored value read back: SQLAlchemy logs rows at DEBUG
        [row] = (await session.execute(safe.__table__.select())).all()
    assert row.pin_code == SECRET_PIN  # stored as given: only the logs leave it out
    assert any(r.getMessage().startswith("Row ") for r in caplog.records)

    caplog.set_level(logging.WARNING)
    async with database.session() as session:
        [entry] = (await session.execute(AuditEntry.__table__.select())).all()
    assert entry.inputs == {"label": "front", "pin_code": REDACTED}  # audited, and redacted there
    drivers = [r for r in caplog.records if r.name.startswith(("aiosqlite", "sqlalchemy.engine"))]
    if database.engine.dialect.name == "sqlite":
        assert any(r.name == "aiosqlite" for r in drivers)  # the driver did log: the check below is not vacuous
    assert any(r.name.startswith("sqlalchemy.engine") for r in drivers)
    leaked = [f"{r.name}: {_rendered(r)}" for r in caplog.records if SECRET_PIN in _rendered(r)]
    assert leaked == []
