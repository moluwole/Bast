"""Field options, field metadata, and the mapping from Python types to columns."""

import copy
import re
import types
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Annotated, Any, Final, Literal, Union, get_args, get_origin

from sqlalchemy import JSON, BigInteger, Boolean, Date, DateTime, Float, Integer, Numeric, String, Text, func
from sqlalchemy.dialects import mssql, mysql, oracle
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PostgresUUID
from sqlalchemy.engine import Dialect
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.sql import expression
from sqlalchemy.types import TypeDecorator, TypeEngine

from bast._dialects import MYSQL_FAMILY, NAIVE_UTC
from bast.errors import ConfigurationError
from bast.types import ApiMarker, api_marker

DECIMAL_PRECISION: Final = 18
DECIMAL_SCALE: Final = 2
"""A `Decimal` field's digits and places when `field()` gives none: `NUMERIC(18, 2)`."""
DECIMAL_MAX_DIGITS: Final = 38
"""The most digits a `Decimal` field may declare: SQL Server's DECIMAL holds at most 38."""
DECIMAL_MAX_PLACES: Final = 30
"""The most decimal places a `Decimal` field may declare: MySQL and MariaDB's DECIMAL hold at most 30."""


class _Missing:
    """Sentinel for "no default given"."""

    def __repr__(self) -> str:
        return "MISSING"


MISSING: Final = _Missing()

OnDelete = Literal["set_null", "cascade", "restrict"]
"""What a belongs-to does when the row it points at is deleted (`field(on_delete=...)`)."""
ON_DELETE_VALUES: Final[tuple[str, ...]] = ("set_null", "cascade", "restrict")


@dataclass(frozen=True)
class FieldOptions:
    """Extra column options, produced by `field(...)`."""

    default: Any = MISSING
    unique: bool = False
    index: bool = False
    max_length: int | None = None
    read_only: bool | None = None  # None: resolved from `hidden` (hidden implies read-only)
    hidden: bool = False
    requires: str | None = None
    on_delete: OnDelete | None = None
    max_digits: int | None = None
    decimal_places: int | None = None


def field(
    *,
    default: Any = MISSING,
    unique: bool = False,
    index: bool = False,
    max_length: int | None = None,
    read_only: bool | None = None,
    hidden: bool = False,
    requires: str | None = None,
    on_delete: OnDelete | None = None,
    max_digits: int | None = None,
    decimal_places: int | None = None,
) -> Any:
    """Declare extra options for a model field: `email: str = field(unique=True)`.

    On a tenant model `unique` means unique within the organization.

    `read_only=True` (ruling R16) keeps the field out of every create and update input
    (`Model.input_model()`, and so the generated CRUD actions and all three doors: REST, GraphQL and
    the MCP tool door): clients cannot send it, and sending it is a validation error. It is still in
    the output. Its value comes from the default or from an action's code
    (`order.status = "approved"`), e.g. a status only a guarded action may change. Plain fields
    only, not belongs-to relations or their id columns.

    `hidden=True` keeps the field out of every output (`Model.output_model()`, REST responses,
    GraphQL types) and out of the generated list filters, so it can never be read or probed through a
    door; code still reads and writes it. Use it for secrets such as password and token hashes.
    A hidden field is read-only unless you say otherwise: clients cannot send it to the generated
    create and update either, so a secret cannot be mass-assigned (give it a default or `| None`
    when `create` is exposed). `field(hidden=True, read_only=False)` is the explicit opt-in for a
    write-only field, such as a PIN or a webhook secret that clients set but never read back; it is
    then writable on both create and update, so anyone allowed to update can replace it.
    Plain fields only, not belongs-to relations or their id columns.

    `requires="organizations"` makes the field exist only in apps with that feature on: without it
    the field has no column and is in no input or output. On a belongs-to the relation and its
    foreign key go; its `<name>_id` column stays (a plain column, no foreign key) only if the model
    annotates it (`organization_id: int | None`).

    `on_delete="set_null" | "cascade" | "restrict"`, on a belongs-to only, says what happens to this row when
    the row it points at is deleted: `set_null` clears the reference and keeps the row (the belongs-to must be
    optional, `X | None`), `cascade` deletes this row too, and `restrict` refuses the delete while this row
    points at it. The generated foreign key carries it as `ON DELETE SET NULL | CASCADE | RESTRICT`. The
    default, None, gives the foreign key no ON DELETE clause, which the database treats as NO ACTION: a
    referenced row cannot be deleted.

    `max_digits` and `decimal_places`, on a `Decimal` field only, are its column's precision and scale:
    `qty: Decimal = field(max_digits=18, decimal_places=4)` is `NUMERIC(18, 4)`. An omitted one keeps its default,
    18 digits and 2 places (`NUMERIC(18, 2)`). `max_digits` is 1 to 38 (SQL Server's most) and `decimal_places` 0
    to 30 (MySQL and MariaDB's most), and never more than `max_digits`, so the model migrates on every supported
    database. A client value with more places or more whole digits than fit is refused, never rounded, and every
    door sends the value at its declared places (`"1.2500"`).

    Typed as `Any` so it can be assigned to a field of any type.
    """
    return FieldOptions(
        default=default,
        unique=unique,
        index=index,
        max_length=max_length,
        read_only=read_only,
        hidden=hidden,
        requires=requires,
        on_delete=on_delete,
        max_digits=max_digits,
        decimal_places=decimal_places,
    )


@dataclass(frozen=True)
class FieldSpec:
    """A writable column of a model: a declared scalar field or a belongs-to `<name>_id`."""

    name: str
    python_type: Any
    nullable: bool
    default: Any = MISSING
    unique: bool = False
    index: bool = False
    max_length: int | None = None
    relation: str | None = None  # the belongs-to relation this foreign key column serves
    read_only: bool = False  # never client input (ruling R16); set by defaults and action code
    hidden: bool = False  # never output nor a list filter; secrets such as hashes
    requires: str | None = None  # the feature without which the field does not exist
    api_type: Literal["bigint", "int32", "string", "id"] | None = None  # how a door presents the value (`bast.types`)
    max_digits: int | None = None  # a `Decimal` field's precision (`decimal_digits`)
    decimal_places: int | None = None  # a `Decimal` field's scale (`decimal_digits`)

    @property
    def has_default(self) -> bool:
        return self.default is not MISSING

    @property
    def default_is_factory(self) -> bool:
        """The default is a callable (`default=uuid4`): called for each new record, never shared."""
        return callable(self.default)

    def make_default(self) -> Any:
        """A fresh default: the callable's result (`default=uuid4`), else a copy of the value, so mutable
        defaults are never shared."""
        if self.default_is_factory:
            return self.default()
        return copy.deepcopy(self.default)


class UTCDateTime(TypeDecorator[datetime]):
    """Timezone-aware datetimes, stored and returned in UTC with microseconds on every backend.

    Postgres and SQLite keep `DateTime(timezone=True)` and Oracle `TIMESTAMP WITH TIME ZONE`; MySQL and MariaDB store
    `DATETIME(6)` and SQL Server `DATETIME2(6)`, both as naive UTC (their plain DATETIME types drop
    microseconds, which breaks cursors and `created_at` ordering). Naive values read back are taken
    to already be UTC (SQLite and those two return naive values).
    """

    impl = DateTime(timezone=True)
    cache_ok = True

    def load_dialect_impl(self, dialect: Dialect) -> TypeEngine[Any]:
        if dialect.name in MYSQL_FAMILY:
            return dialect.type_descriptor(mysql.DATETIME(fsp=6))
        if dialect.name == "mssql":
            return dialect.type_descriptor(mssql.DATETIME2(precision=6))
        if dialect.name == "oracle":  # plain DateTime is DATE there: no fractional seconds
            return dialect.type_descriptor(oracle.TIMESTAMP(timezone=True))
        return dialect.type_descriptor(DateTime(timezone=True))

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        value = _as_utc(value)
        if value is not None and dialect.name in NAIVE_UTC:
            return value.replace(tzinfo=None)
        return value

    def process_result_value(self, value: Any, dialect: Dialect) -> datetime | None:
        return _as_utc(value)




UUID_TEXT_LENGTH: Final = 36
"""A UUID as text: 32 hexadecimal digits and 4 hyphens, the form stored off PostgreSQL."""


class PortableUUID(TypeDecorator[uuid.UUID]):
    """`uuid.UUID` values on every backend: PostgreSQL's native `uuid`; elsewhere a 36-character string that
    compares exactly (`_portable_string(..., exact=True)`: `utf8mb4_bin` on MySQL and MariaDB, a binary
    collation on SQL Server, whose own UNIQUEIDENTIFIER sorts in another order than its text). Stored as the
    lower-case hyphenated form, so equal UUIDs are equal text; read back as a `uuid.UUID`. A bound value may
    be a `UUID` or its text form (any letter case); anything else is a ValueError (a query's input error)."""

    impl = String(UUID_TEXT_LENGTH)
    cache_ok = True

    def load_dialect_impl(self, dialect: Dialect) -> TypeEngine[Any]:
        if dialect.name == "postgresql":
            return dialect.type_descriptor(PostgresUUID(as_uuid=True))
        return dialect.type_descriptor(_portable_string(UUID_TEXT_LENGTH, exact=True))

    def process_bind_param(self, value: Any, dialect: Dialect) -> Any:
        if value is None:
            return None
        parsed = as_uuid(value)
        return parsed if dialect.name == "postgresql" else str(parsed)

    def process_result_value(self, value: Any, dialect: Dialect) -> uuid.UUID | None:
        if value is None:
            return None
        return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))


_UUID_TEXT: Final = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", re.ASCII)
"""A UUID's one text form, up to letter case: ASCII hexadecimal digits in groups of 8-4-4-4-12."""


def as_uuid(value: Any) -> uuid.UUID:
    """`value` as a UUID: a `uuid.UUID`, or its text form (hyphenated 8-4-4-4-12, any letter case), so one
    record has one text form up to case; ValueError or TypeError otherwise (an int or bytes too: a UUID is
    never taken from a number)."""
    if isinstance(value, uuid.UUID):
        return value
    if not isinstance(value, str):
        raise TypeError("not a UUID")
    if _UUID_TEXT.fullmatch(value) is None:
        raise ValueError("not a UUID")
    return uuid.UUID(value)


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


# Postgres-first ids: BIGINT on Postgres, INTEGER on SQLite (needed for rowid autoincrement).
ID_TYPE: Final = BigInteger().with_variant(Integer(), "sqlite")


class UnsupportedType(Exception):
    """Raised by the helpers below; the declaration turns it into a ConfigurationError."""


def unwrap_optional(annotation: Any) -> tuple[Any, bool]:
    """`X | None` -> (X, True); `X` -> (X, False). Other unions are unsupported."""
    origin = get_origin(annotation)
    if origin is Union or origin is types.UnionType:
        args = get_args(annotation)
        rest = [arg for arg in args if arg is not type(None)]
        if len(rest) == 1 and len(rest) != len(args):
            return rest[0], True
        raise UnsupportedType
    return annotation, False


def unwrap_field(annotation: Any) -> tuple[Any, bool, ApiMarker | None]:
    """`unwrap_optional` for a field annotation, through one `Annotated` that carries an `ApiMarker`.

    `BigInt`, `BigInt | None`, `Annotated[int, Int32]`, `Annotated[Decimal, AsString]` and `Id` give the bare type
    (`int`, `Decimal`, `str`), whether it is optional, and the marker. A marker on any other type is unsupported, and
    so is an `Annotated` with no marker, or with anything beside its marker (`Annotated[int, Int32, Field(ge=0)]`
    would lose the `Field`, as `Annotated[int, Field(ge=0)]` would)."""
    base, nullable = unwrap_optional(annotation)
    if get_origin(base) is not Annotated:
        return base, nullable, None
    marker = api_marker(base)
    inner, *metadata = get_args(base)
    if marker is not None and len(metadata) != 1:
        raise UnsupportedType(MARKER_ALONE)
    if marker is None or inner is not _MARKED_TYPES[marker.kind]:
        raise UnsupportedType
    return inner, nullable, marker


_MARKED_TYPES: Final[dict[str, type]] = {"bigint": int, "int32": int, "string": Decimal, "id": str}
"""The Python type each `ApiMarker` kind marks on a model field."""

MARKER_ALONE: Final = (
    "a marker (BigInt, Int32, AsString, Id) must be the only item of its Annotated: anything beside it would be lost"
)


def is_json_dict(annotation: Any) -> bool:
    return get_origin(annotation) is dict and get_args(annotation) == (str, Any)


def is_filterable(spec: FieldSpec) -> bool:
    """Whether a field may be a list filter: not hidden (a hidden field cannot be probed), not a JSON object."""
    return not spec.hidden and not is_json_dict(spec.python_type)


def literal_values(annotation: Any) -> tuple[str, ...] | None:
    if get_origin(annotation) is not Literal:
        return None
    values = get_args(annotation)
    if not values or not all(isinstance(value, str) for value in values):
        raise UnsupportedType
    return tuple(str(value) for value in values)


FLOAT_TYPE: Final = Float().with_variant(mysql.DOUBLE(asdecimal=False), "mysql", "mariadb")
"""A `float`'s column: 64 bits on every database, as a Python float is. MySQL and MariaDB's `FLOAT` holds 32, so a value
came back changed and a filter or a page cursor did not find it (17tnw2bwwgh). Their `DOUBLE` reads as a `Decimal`
unless told not to."""

_SCALAR_TYPES: Final[dict[Any, TypeEngine[Any]]] = {
    int: BigInteger(),
    bool: Boolean(),
    float: FLOAT_TYPE,
    Decimal: Numeric(DECIMAL_PRECISION, DECIMAL_SCALE, asdecimal=True),
    datetime: UTCDateTime(),
    date: Date(),
}


def fits_digits(value: Decimal | int, digits: int, places: int) -> bool:
    """Whether `value` fits a column of `digits` digits and `places` places as it is, without rounding: finite, at
    most `places` places once trailing zeros are dropped (`1.2500` has 2), and at most `digits - places` whole digits
    (zero has none). Counted from the digits themselves, never through a decimal context, which would round a value
    past 28 digits or overflow on a large exponent."""
    number = Decimal(value)
    if not number.is_finite():
        return False
    _, coefficient, exponent = number.as_tuple()
    assert isinstance(exponent, int)  # a finite number's exponent
    kept = list(coefficient)
    while kept and kept[-1] == 0:  # trailing zeros: `1.2500` is `1.25`, `100` is `1E+2`
        kept.pop()
        exponent += 1
    if not kept:  # zero, at any places
        return True
    decimals = max(0, -exponent)
    whole = max(0, len(kept) + exponent)
    return decimals <= places and whole <= digits - places


def decimal_digits(spec: FieldSpec) -> tuple[int, int]:
    """A `Decimal` field's digits and places (its column's precision and scale): 18 and 2 when not declared."""
    return (
        DECIMAL_PRECISION if spec.max_digits is None else spec.max_digits,
        DECIMAL_SCALE if spec.decimal_places is None else spec.decimal_places,
    )


def column_type(
    python_type: Any, max_length: int | None, *, keyed: bool = False, digits: tuple[int, int] | None = None
) -> TypeEngine[Any]:
    """The column type for a (non-optional) field type, or UnsupportedType. `keyed`: the column is unique,
    indexed or part of a unique key (a string then compares exactly on SQL Server too: `_portable_string`).
    `digits`: a `Decimal`'s precision and scale (`decimal_digits`), 18 and 2 when None."""
    if python_type is Decimal and digits is not None:
        return Numeric(*digits, asdecimal=True)
    if python_type is str:
        return _portable_string(max_length, exact=keyed)
    if max_length is not None:
        raise UnsupportedType
    choices = literal_values(python_type)
    if choices is not None:
        return _portable_string(max(len(choice) for choice in choices), exact=keyed)
    if is_json_dict(python_type):
        return JSON().with_variant(JSONB(), "postgresql")
    if python_type is uuid.UUID:
        return PortableUUID()
    if isinstance(python_type, type) and python_type in _SCALAR_TYPES:
        return _SCALAR_TYPES[python_type]
    raise UnsupportedType


MYSQL_COLLATION: Final = "utf8mb4_bin"
MSSQL_COLLATION: Final = "Latin1_General_100_CS_AS_SC"
MSSQL_EXACT_COLLATION: Final = "Latin1_General_100_BIN2"
"""SQL Server's collation for a unique, indexed or keyed string: binary (UTF-16 code units, as NVARCHAR
stores them), so two values are equal only when they are the same text. The linguistic collation above
equates full-width and half-width letters, hiragana and katakana, ignorable characters (a soft hyphen)
with none, `ß` with `ss`, and canonically equivalent spellings; an identity (an email, a slug, a token
hash) must not."""
MAX_KEY_LENGTH: Final = 768
"""The longest indexed `str`: MySQL's 3072-byte key limit over utf8mb4's 4 bytes a character."""
TENANT_KEY_LENGTH: Final = 766
"""The longest unique `str` of a tenant model, keyed with `organization_id` (8 bytes): 8 + 4 x 766 <= 3072."""


def _portable_string(length: int | None, *, exact: bool = False) -> TypeEngine[str]:
    """The one place a string column type is decided.

    Equality and uniqueness are case- and accent-sensitive on every database, as on Postgres:
    MySQL and MariaDB use `utf8mb4_bin`; SQL Server uses `NVARCHAR` (so non-Latin text survives)
    with a case- and accent-sensitive collation that handles supplementary characters, and, for an
    `exact` column (unique, indexed or keyed), the binary `MSSQL_EXACT_COLLATION`.
    """
    base: TypeEngine[str] = Text() if length is None else String(length)
    return base.with_variant(
        mysql.TEXT(charset="utf8mb4", collation=MYSQL_COLLATION)
        if length is None
        else mysql.VARCHAR(length, charset="utf8mb4", collation=MYSQL_COLLATION),
        "mysql",
        "mariadb",
    ).with_variant(mssql.NVARCHAR(length, collation=MSSQL_EXACT_COLLATION if exact else MSSQL_COLLATION), "mssql")


def string_type(
    *, max_length: int | None, indexed: bool, model: str, field: str, tenant_unique: bool = False
) -> TypeEngine[str]:
    """`Text` for a free-text `str`, `String(max_length)` for a bounded one (see `_portable_string`).

    A `str` that is unique, indexed or part of a key must be bounded, and no longer than
    `MAX_KEY_LENGTH` (`TENANT_KEY_LENGTH` when `tenant_unique`: the key also holds the 8-byte
    `organization_id`): MySQL and SQL Server cannot index unbounded or very long text, so the model
    is refused up front on every database.
    """
    if indexed:
        if max_length is None:
            raise ConfigurationError(f"{model}.{field}: a unique or indexed str field needs a length: add max_length")
        limit = TENANT_KEY_LENGTH if tenant_unique else MAX_KEY_LENGTH
        if max_length > limit:
            raise ConfigurationError(
                f"{model}.{field}: a unique or indexed str field can be at most {limit} characters "
                f"(MySQL's key length limit{', less the organization_id in a tenant model' if tenant_unique else ''}); "
                f"lower max_length"
            )
    return _portable_string(max_length, exact=indexed)


class server_utc_now(expression.FunctionElement[datetime]):  # noqa: N801
    """The database's current UTC time, for `server_default`: `now()` where that is UTC (it is not
    on MySQL, MariaDB and SQL Server, whose own clocks follow the server's time zone)."""

    type = DateTime()
    inherit_cache = True


@compiles(server_utc_now)
def _utc_now_default(element: Any, compiler: Any, **kw: Any) -> str:
    return compiler.process(func.now(), **kw)


@compiles(server_utc_now, "mysql")
@compiles(server_utc_now, "mariadb")
def _utc_now_mysql(element: Any, compiler: Any, **kw: Any) -> str:
    return "UTC_TIMESTAMP(6)"


@compiles(server_utc_now, "mssql")
def _utc_now_mssql(element: Any, compiler: Any, **kw: Any) -> str:
    return "SYSUTCDATETIME()"
