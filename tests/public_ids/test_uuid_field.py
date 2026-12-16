"""`uuid.UUID` is a field type: native `uuid` on PostgreSQL, an exact 36-character string elsewhere, with a
callable default (`default=uuid4`) called once per record.

The database-backed tests run on whatever `TEST_DATABASE_URL` names (SQLite by default)."""

from uuid import UUID, uuid4

import pytest
from sqlalchemy import String
from sqlalchemy.dialects import mssql, mysql, postgresql, sqlite

from bast import Model, field
from bast._context import context, system
from bast.database import Database
from bast.errors import InvalidInput
from bast.models import registry
from bast.models.fields import PortableUUID, column_type
from tests.conftest import ALL_FEATURES

ALL = frozenset(ALL_FEATURES)
SYSTEM = system("test")


def _compiled(dialect: object) -> str:
    impl = PortableUUID().load_dialect_impl(dialect)  # type: ignore[arg-type]
    return impl.compile(dialect=dialect)  # type: ignore[arg-type]


def test_uuid_is_a_field_type() -> None:
    assert isinstance(column_type(UUID, None), PortableUUID)


@pytest.mark.parametrize(
    ("dialect", "expected"),
    [
        (postgresql.dialect(), "UUID"),
        (sqlite.dialect(), "VARCHAR(36)"),
        (mysql.dialect(), "VARCHAR(36) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin"),
        (mssql.dialect(), "NVARCHAR(36) COLLATE Latin1_General_100_BIN2"),
    ],
)
def test_uuid_column_is_native_on_postgres_and_an_exact_string_elsewhere(dialect: object, expected: str) -> None:
    assert _compiled(dialect) == expected


def test_uuid_binds_as_lower_case_text_off_postgres_and_reads_back_a_uuid() -> None:
    value = UUID("8F3B2C1E-0000-4000-8000-00000000000A")
    decorator = PortableUUID()
    stored = decorator.process_bind_param(value, sqlite.dialect())
    assert stored == "8f3b2c1e-0000-4000-8000-00000000000a"
    assert decorator.process_result_value(stored, sqlite.dialect()) == value
    assert decorator.process_bind_param(None, sqlite.dialect()) is None


def test_uuid_bind_takes_its_text_form_and_refuses_anything_else() -> None:
    decorator = PortableUUID()
    assert decorator.process_bind_param("8f3b2c1e-0000-4000-8000-00000000000a", sqlite.dialect()) == (
        "8f3b2c1e-0000-4000-8000-00000000000a"
    )
    with pytest.raises(ValueError):
        decorator.process_bind_param("not-a-uuid", sqlite.dialect())


def test_a_callable_default_is_called_once_per_record() -> None:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class Ticket(Model):
            uid: UUID = field(unique=True, default=uuid4)

            class Meta:
                global_model = True

        registry.configure(features=ALL)
        first, second = Ticket(), Ticket()
        assert isinstance(first.uid, UUID)
        assert first.uid != second.uid
        column = registry.metadata.tables["tickets"].c["uid"]
        assert isinstance(column.type, PortableUUID)
        assert column.unique


def test_a_callable_default_is_a_factory_in_the_create_input() -> None:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class Badge(Model):
            uid: UUID = field(unique=True, default=uuid4)

            class Meta:
                global_model = True

        registry.configure(features=ALL)
        made = Badge.input_model()
        assert made().uid != made().uid  # pyright: ignore[reportAttributeAccessIssue]
        given = uuid4()
        assert made(uid=str(given)).uid == given  # pyright: ignore[reportAttributeAccessIssue]


async def test_uuid_round_trips_through_the_database_and_filters(database: Database) -> None:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class Voucher(Model):
            uid: UUID = field(unique=True, default=uuid4)
            other: UUID | None = None

            class Meta:
                global_model = True

        registry.configure(features=ALL)
        table = registry.metadata.tables["vouchers"]
        async with database.engine.begin() as conn:
            await conn.run_sync(table.create)
        try:
            async with context(actor=SYSTEM, org=None):
                voucher = Voucher()
                await voucher.save()
                found = await Voucher.where(uid=voucher.uid).first()
                assert found is not None and found.id == voucher.id
                by_text = await Voucher.where(uid=str(voucher.uid).upper()).first()
                assert by_text is not None and by_text.id == voucher.id
                assert await Voucher.where(uid__in=[str(uuid4()), voucher.uid]).count() == 1
                assert isinstance(found.uid, UUID)
                with pytest.raises(InvalidInput):
                    await Voucher.where(uid="not-a-uuid").first()
        finally:
            async with database.engine.begin() as conn:
                await conn.run_sync(table.drop)


def test_uuid_output_is_a_json_string() -> None:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class Stub(Model):
            ref: UUID

            class Meta:
                global_model = True

        registry.configure(features=ALL)
        value = uuid4()
        dumped = Stub.output_model()(id=1, ref=value, created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z")
        assert dumped.model_dump(mode="json")["ref"] == str(value)
        assert not isinstance(column_type(UUID, None), String)


def test_a_migration_writes_the_uuid_column_as_it_is_on_every_database() -> None:
    from types import SimpleNamespace

    import sqlalchemy as sa

    from bast.models.migrate import render_item

    imports: set[str] = set()
    code = render_item("type", PortableUUID(), SimpleNamespace(imports=imports))
    assert isinstance(code, str)
    rebuilt = eval(code, {"sa": sa, "mysql": mysql, "mssql": mssql, "postgresql": postgresql})  # noqa: S307
    for dialect in (postgresql.dialect(), sqlite.dialect(), mysql.dialect(), mssql.dialect()):
        assert str(rebuilt.compile(dialect=dialect)) == _compiled(dialect)
    assert "from sqlalchemy.dialects import postgresql" in imports


@pytest.mark.parametrize(
    "reflected",
    [postgresql.UUID(), String(36), mysql.VARCHAR(36, collation="utf8mb4_bin"), mssql.NVARCHAR(36), mssql.UNIQUEIDENTIFIER()],
)
def test_compare_type_takes_a_stored_uuid_as_the_same(reflected: object) -> None:
    from bast.models.migrate import compare_type

    expected = False if not isinstance(reflected, mssql.UNIQUEIDENTIFIER) else None
    assert compare_type(None, None, None, reflected, PortableUUID()) is expected


def test_compare_type_reports_a_uuid_column_that_holds_something_else() -> None:
    from sqlalchemy import Integer

    from bast.models.migrate import compare_type

    assert compare_type(None, None, None, String(20), PortableUUID()) is True
    assert compare_type(None, None, None, Integer(), PortableUUID()) is True


@pytest.mark.parametrize(
    "text",
    [
        "----0b7e9a1c2d3e4f5a8b9c0d1e2f3a4b5c",  # 36 characters, hyphens moved
        "urn:0b7e9a1c2d3e4f5a8b9c0d1e2f3a4b5c",
        "0b7e9a1c-2d3e-4f5a-8b9c-0d1e2f3a4b5\u0663",  # a non-ASCII digit
        "{0b7e9a1c-2d3e-4f5a-8b9c-0d1e2f3a4b}",
        "0b7e9a1c2d3e4f5a8b9c0d1e2f3a4b5c",
    ],
)
def test_a_uuid_has_one_text_form_up_to_case(text: str) -> None:
    from bast.models.fields import as_uuid

    assert str(as_uuid("0B7E9A1C-2D3E-4F5A-8B9C-0D1E2F3A4B5C")) == "0b7e9a1c-2d3e-4f5a-8b9c-0d1e2f3a4b5c"
    with pytest.raises(ValueError):
        as_uuid(text)
