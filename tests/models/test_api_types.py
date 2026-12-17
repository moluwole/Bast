"""Model fields typed `BigInt`, `Annotated[int, Int32]` and `Annotated[Decimal, AsString]` (tests/apps/typed_scalars.py).

The database-backed test runs on whatever `TEST_DATABASE_URL` names (SQLite by default)."""

import sys
from collections.abc import AsyncIterator
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any

import pytest
from pydantic import ValidationError
from sqlalchemy import BigInteger

from bast import Model
from bast.errors import ConfigurationError
from bast.models import registry

MODULE = "tests.apps.typed_scalars"


@pytest.fixture
def ledger(fresh_process: None) -> Any:
    sys.modules.pop(MODULE, None)
    module = __import__(MODULE, fromlist=["Ledger"])
    registry.configure(features=frozenset({"database", "mcp"}))
    return module.Ledger


def test_marked_fields_are_bigint_columns(ledger: Any) -> None:
    columns = ledger.__table__.c
    assert isinstance(columns["minor"].type, BigInteger)
    assert isinstance(columns["small"].type, BigInteger)


def test_api_type_recorded(ledger: Any) -> None:
    fields = ledger.__bast__.fields
    assert fields["minor"].api_type == "bigint"
    assert fields["maybe_minor"].api_type == "bigint"
    assert fields["maybe_minor"].nullable
    assert fields["small"].api_type == "int32"
    assert fields["shown"].api_type == "string"
    assert fields["count"].api_type is None
    assert fields["amount"].api_type is None
    assert fields["minor"].python_type is int
    assert fields["small"].python_type is int
    assert fields["shown"].python_type is Decimal


def test_other_annotated_still_unsupported() -> None:
    with registry._registry_snapshot(), pytest.raises(ConfigurationError, match="unsupported field type"):  # pyright: ignore[reportPrivateUsage]

        class BadAnnotated(Model):  # pyright: ignore[reportUnusedClass]
            n: Annotated[int, "x"]


def test_marker_on_the_wrong_type_is_refused() -> None:
    from bast.types import AsString, Int32

    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]
        with pytest.raises(ConfigurationError, match="unsupported field type"):

            class BadInt32(Model):  # pyright: ignore[reportUnusedClass]
                n: Annotated[str, Int32]

        with pytest.raises(ConfigurationError, match="unsupported field type"):

            class BadAsString(Model):  # pyright: ignore[reportUnusedClass]
                n: Annotated[int, AsString]


def test_bigint_input_model(ledger: Any) -> None:
    model = ledger.input_model()
    sent = {"minor": "9223372036854775807", "amount": "1.50"}
    built = model.model_validate(sent)
    assert built.minor == 2**63 - 1
    assert type(built.minor) is int
    with pytest.raises(ValidationError):
        model.model_validate({"minor": 1.5, "amount": "1"})
    assert model.model_validate_json('{"minor": 9223372036854775807, "amount": "1"}').minor == 2**63 - 1
    assert built.model_dump(mode="json")["minor"] == "9223372036854775807"


@pytest.fixture
async def ledger_tables(fresh_process: None, tmp_path: Path, settings: Any) -> AsyncIterator[Any]:
    from bast import Bast
    from bast.testing.database import create_tables, drop_tables, test_database_url

    sys.modules.pop(MODULE, None)
    app = Bast(
        modules=[MODULE], features=("database", "mcp"),
        settings=settings.model_copy(update={"database_url": test_database_url(tmp_path)}),
    )
    engine = app.database.engine
    try:
        await create_tables(engine)
        yield sys.modules[MODULE].Ledger
    finally:
        try:
            await drop_tables(engine)
        finally:
            await engine.dispose()
            from bast import database as bast_db

            bast_db.reset()


async def test_bigint_field_round_trips_extremes(ledger_tables: Any) -> None:
    from bast._context import context, system

    async with context(actor=system("t"), org=None):
        high = ledger_tables(minor=2**63 - 1, amount=Decimal("1"))
        low = ledger_tables(minor=-(2**63), amount=Decimal("2"))
        await high.save()
        await low.save()
        high_id, low_id = high.id, low.id
    async with context(actor=system("t"), org=None):
        assert (await ledger_tables.find_or_fail(high_id)).minor == 2**63 - 1
        assert (await ledger_tables.find_or_fail(low_id)).minor == -(2**63)
