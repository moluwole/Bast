"""Field options, field metadata, and the mapping from Python types to columns."""

import copy
import types
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, Final, Literal, Union, get_args, get_origin

from sqlalchemy import JSON, BigInteger, Boolean, Date, DateTime, Float, Integer, Numeric, String, Text
from sqlalchemy.dialects import mssql, mysql, oracle
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.engine import Dialect
from sqlalchemy.types import TypeDecorator, TypeEngine

from bast.errors import ConfigurationError

DECIMAL_PRECISION: Final = 18
DECIMAL_SCALE: Final = 2


class _Missing:
    """Sentinel for "no default given"."""

    def __repr__(self) -> str:
        return "MISSING"


MISSING: Final = _Missing()


@dataclass(frozen=True)
class FieldOptions:
    """Extra column options, produced by `field(...)`."""

    default: Any = MISSING
    unique: bool = False
    index: bool = False
    max_length: int | None = None
    read_only: bool = False
    hidden: bool = False
    requires: str | None = None


def field(
    *,
    default: Any = MISSING,
    unique: bool = False,
    index: bool = False,
    max_length: int | None = None,
    read_only: bool = False,
    hidden: bool = False,
    requires: str | None = None,
) -> Any:
    """Declare extra options for a model field: `email: str = field(unique=True)`.

    On a tenant model `unique` means unique within the organization.

    `read_only=True` (ruling R16) keeps the field out of every create and update input
    (`Model.input_model()`, and so the generated CRUD actions and both doors): clients cannot send
    it, and sending it is a validation error. It is still in the output. Its value comes from the
    default or from an action's code (`order.status = "approved"`), e.g. a status only a guarded
    action may change. Plain fields only, not belongs-to relations or their id columns.

    `hidden=True` keeps the field out of every output (`Model.output_model()`, REST responses,
    GraphQL types) and out of the generated list filters, so it can never be read or probed through a
    door; code still reads and writes it. Use it for secrets such as password and token hashes. It
    is still accepted as input wherever the model is (the built-in auth models are never CRUD-exposed).
    Plain fields only, not belongs-to relations or their id columns.

    `requires="organizations"` makes the field exist only in apps with that feature on: without it
    the field has no column and is in no input or output. On a belongs-to the relation and its
    foreign key go; its `<name>_id` column stays (a plain column, no foreign key) only if the model
    annotates it (`organization_id: int | None`).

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

    @property
    def has_default(self) -> bool:
        return self.default is not MISSING

    def make_default(self) -> Any:
        """A fresh copy of the default, so mutable defaults are never shared."""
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
        if dialect.name in _NAIVE_MYSQL:
            return dialect.type_descriptor(mysql.DATETIME(fsp=6))
        if dialect.name == "mssql":
            return dialect.type_descriptor(mssql.DATETIME2(precision=6))
        if dialect.name == "oracle":  # plain DateTime is DATE there: no fractional seconds
            return dialect.type_descriptor(oracle.TIMESTAMP(timezone=True))
        return dialect.type_descriptor(DateTime(timezone=True))

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        value = _as_utc(value)
        if value is not None and dialect.name in _NAIVE_DIALECTS:
            return value.replace(tzinfo=None)
        return value

    def process_result_value(self, value: Any, dialect: Dialect) -> datetime | None:
        return _as_utc(value)


_NAIVE_MYSQL: Final = ("mysql", "mariadb")
_NAIVE_DIALECTS: Final = (*_NAIVE_MYSQL, "mssql")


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


def is_json_dict(annotation: Any) -> bool:
    return get_origin(annotation) is dict and get_args(annotation) == (str, Any)


def literal_values(annotation: Any) -> tuple[str, ...] | None:
    if get_origin(annotation) is not Literal:
        return None
    values = get_args(annotation)
    if not values or not all(isinstance(value, str) for value in values):
        raise UnsupportedType
    return tuple(str(value) for value in values)


_SCALAR_TYPES: Final[dict[Any, TypeEngine[Any]]] = {
    int: BigInteger(),
    bool: Boolean(),
    float: Float(),
    Decimal: Numeric(DECIMAL_PRECISION, DECIMAL_SCALE, asdecimal=True),
    datetime: UTCDateTime(),
    date: Date(),
}


def column_type(python_type: Any, max_length: int | None) -> TypeEngine[Any]:
    """The column type for a (non-optional) field type, or UnsupportedType."""
    if python_type is str:
        return Text() if max_length is None else String(max_length)
    if max_length is not None:
        raise UnsupportedType
    choices = literal_values(python_type)
    if choices is not None:
        return String(max(len(choice) for choice in choices))
    if is_json_dict(python_type):
        return JSON().with_variant(JSONB(), "postgresql")
    if isinstance(python_type, type) and python_type in _SCALAR_TYPES:
        return _SCALAR_TYPES[python_type]
    raise UnsupportedType



def string_type(*, max_length: int | None, indexed: bool, model: str, field: str) -> TypeEngine[str]:
    """`Text` for a free-text `str`, `String(max_length)` for a bounded one.

    A `str` that is unique, indexed or part of a key must be bounded: MySQL and SQL Server cannot
    index unbounded text, so the model is refused up front on every database.
    """
    if max_length is not None:
        return String(max_length)
    if indexed:
        raise ConfigurationError(f"{model}.{field}: a unique or indexed str field needs a length: add max_length")
    return Text()
