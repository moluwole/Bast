"""Model fields typed `BigInt`, `Annotated[int, Int32]` and `Annotated[Decimal, AsString]` (tests/apps/typed_scalars.py).

The database-backed test runs on whatever `TEST_DATABASE_URL` names (SQLite by default)."""

import sys
from collections.abc import AsyncIterator
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any, Optional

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


def test_output_model_spells_bigint_as_a_string_in_json_mode(ledger: Any) -> None:
    from datetime import UTC, datetime

    now = datetime(2026, 1, 2, tzinfo=UTC)
    record = ledger(id=1, minor=2**63 - 1, maybe_minor=-(2**63), amount=Decimal("1"), created_at=now, updated_at=now)
    dumped = ledger.output_model().model_validate(record, from_attributes=True)
    assert dumped.model_dump(mode="json")["minor"] == "9223372036854775807"
    assert dumped.model_dump(mode="json")["maybe_minor"] == "-9223372036854775808"
    assert dumped.model_dump(mode="python")["minor"] == 2**63 - 1


def test_list_filter_takes_a_bigint_string(ledger: Any) -> None:
    from pydantic import TypeAdapter

    from bast.crud import _filter_type  # pyright: ignore[reportPrivateUsage]

    adapter = TypeAdapter(_filter_type(ledger, ledger.__bast__.fields["minor"]))
    assert adapter.validate_python("9223372036854775807") == 2**63 - 1
    assert adapter.validate_python(None) is None
    with pytest.raises(ValidationError):
        adapter.validate_python(1.5)


def test_bigint_passes_the_json_only_serializer_check() -> None:
    from pydantic import BaseModel, TypeAdapter

    from bast.serialization import json_only_serializer
    from bast.types import BigInt

    class Holds(BaseModel):
        n: BigInt

    declared: tuple[Any, ...] = (BigInt, list[BigInt], Optional[BigInt], Holds)  # noqa: UP045  (pyright reads no `|` on Annotated)
    for tp in declared:
        assert json_only_serializer(TypeAdapter(tp).core_schema) is None, tp


def test_another_json_only_serializer_is_still_refused_beside_a_bigint() -> None:
    from pydantic import BaseModel, PlainSerializer, TypeAdapter

    from bast.serialization import json_only_serializer
    from bast.types import BigInt

    class Mixed(BaseModel):
        n: BigInt
        other: Annotated[int, PlainSerializer(str, return_type=str, when_used="json")]

    assert json_only_serializer(TypeAdapter(Mixed).core_schema) is not None


def test_an_as_string_filter_still_takes_a_decimal(ledger: Any) -> None:
    from pydantic import TypeAdapter

    from bast.crud import _filter_type  # pyright: ignore[reportPrivateUsage]

    adapter = TypeAdapter(_filter_type(ledger, ledger.__bast__.fields["shown"]))
    assert adapter.validate_python("2.50") == Decimal("2.50")
    assert type(adapter.validate_python("2.50")) is Decimal
    assert adapter.validate_python(None) is None


def test_a_marker_beside_other_metadata_is_refused() -> None:
    """A marker is the `Annotated`'s one item: a `Field(ge=0)` beside it would be dropped, so it is refused, as
    `Annotated[int, Field(ge=0)]` is."""
    from pydantic import Field

    from bast import BigInt
    from bast.types import AsString, Int32

    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]
        with pytest.raises(ConfigurationError, match=r"unsupported field type .*: a marker \(BigInt, Int32, AsString\) must be the only item of its Annotated"):

            class WithInt32(Model):  # pyright: ignore[reportUnusedClass]
                n: Annotated[int, Int32, Field(ge=0)]

        with pytest.raises(ConfigurationError, match=r"unsupported field type .*: a marker \(BigInt, Int32, AsString\) must be the only item of its Annotated"):

            class WithAsString(Model):  # pyright: ignore[reportUnusedClass]
                n: Annotated[Decimal, Field(max_digits=4), AsString]

        with pytest.raises(ConfigurationError, match=r"unsupported field type .*: a marker \(BigInt, Int32, AsString\) must be the only item of its Annotated"):

            class WithBigInt(Model):  # pyright: ignore[reportUnusedClass]
                n: Annotated[BigInt, Field(ge=0)] | None = None
