"""The FastAPI side's SQLAlchemy ORM models, written by hand over the tables Bast's migrations create.

A typical team declares its models like this (`Mapped[...]` columns on a declarative base, a
foreign key and a `relationship()` for an order's customer, as Bast's `Order` has its `customer`
belongs-to). The schema itself is Bast's (`panther migration:*` at the rung), so these classes
only describe it (nothing here creates tables), and a column Bast adds only with a feature exists
only on the class of the rung that has it: `TenantOrder` is `Order` with the `organization_id` Bast
adds to every tenant model once `organizations` is on (rung 4 and up), and `TenantCustomer` the
same for customers. `BrowserSession` is the table of the `views` feature's signed-in browsers (rung 7).
"""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import JSON, BigInteger, Boolean, DateTime, ForeignKey, Integer, Numeric, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.engine import Dialect
from sqlalchemy.orm import DeclarativeBase, Mapped, deferred, mapped_column, relationship
from sqlalchemy.types import TypeDecorator


class UTCDateTime(TypeDecorator[datetime]):
    """Timezone-aware datetimes in UTC on every backend (SQLite hands back naive ones)."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        return None if value is None else _utc(value)

    def process_result_value(self, value: Any, dialect: Dialect) -> datetime | None:
        return None if value is None else _utc(value)


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def utcnow() -> datetime:
    return datetime.now(UTC)


ID = BigInteger().with_variant(Integer(), "sqlite")  # BIGINT on Postgres, INTEGER on SQLite (rowid)


class Base(DeclarativeBase):
    pass


class TenantBase(DeclarativeBase):
    """A second base, so `TenantOrder` can map the same table as `Order`."""


class Timestamps:
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, onupdate=utcnow)


class CustomerColumns(Timestamps):
    id: Mapped[int] = mapped_column(ID, primary_key=True)
    name: Mapped[str] = mapped_column(String)
    email: Mapped[str] = mapped_column(String)


class Customer(CustomerColumns, Base):
    """A customer before organizations exist (rungs 2 and 3)."""

    __tablename__ = "customers"


class TenantCustomer(CustomerColumns, TenantBase):
    """A customer of one organization (rungs 4 and 5)."""

    __tablename__ = "customers"
    organization_id: Mapped[int] = mapped_column(ID, index=True)


class OrderColumns(Timestamps):
    id: Mapped[int] = mapped_column(ID, primary_key=True)
    customer_id: Mapped[int] = mapped_column(ID, ForeignKey("customers.id"))
    total: Mapped[Decimal] = mapped_column(Numeric(18, 2))
    status: Mapped[str] = mapped_column(String)


class Order(OrderColumns, Base):
    """An order before organizations exist (rungs 2 and 3)."""

    __tablename__ = "orders"
    customer: Mapped[Customer] = relationship()


class TenantOrder(OrderColumns, TenantBase):
    """An order of one organization (rungs 4 and 5)."""

    __tablename__ = "orders"
    organization_id: Mapped[int] = mapped_column(ID, index=True)
    customer: Mapped[TenantCustomer] = relationship()


class User(Timestamps, Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(ID, primary_key=True)
    email: Mapped[str] = mapped_column(String, unique=True)
    password_hash: Mapped[str] = mapped_column(String)
    name: Mapped[str] = mapped_column(String)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    session_generation: Mapped[int | None] = deferred(mapped_column(Integer, default=0))
    """Bumped by a sign-out everywhere; only rung 7's session lookup reads it (deferred, so rungs 3-6
    load users exactly as before)."""


class UserRole(Timestamps, Base):
    """A role a user holds app-wide (rung 3, where there are no organizations)."""

    __tablename__ = "user_roles"

    id: Mapped[int] = mapped_column(ID, primary_key=True)
    user_id: Mapped[int] = mapped_column(ID)
    role: Mapped[str] = mapped_column(String)


class Membership(Timestamps, Base):
    """A user's role in one organization (rungs 4 and 5)."""

    __tablename__ = "memberships"

    id: Mapped[int] = mapped_column(ID, primary_key=True)
    user_id: Mapped[int] = mapped_column(ID)
    organization_id: Mapped[int] = mapped_column(ID)
    role: Mapped[str] = mapped_column(String)


class AuditEntry(Timestamps, Base):
    """One audit log row (rung 5)."""

    __tablename__ = "bast_audit_entries"

    id: Mapped[int] = mapped_column(ID, primary_key=True)
    organization_id: Mapped[int | None] = mapped_column(ID, default=None)
    actor_type: Mapped[str] = mapped_column(String)
    actor_id: Mapped[str | None] = mapped_column(String, default=None)
    action: Mapped[str] = mapped_column(String)
    via: Mapped[str] = mapped_column(String)
    record_id: Mapped[int | None] = mapped_column(ID, default=None)
    inputs: Mapped[dict[str, Any]] = mapped_column(JSON().with_variant(JSONB(), "postgresql"))
    outcome: Mapped[str] = mapped_column(String)
    error: Mapped[str | None] = mapped_column(String, default=None)


class BrowserSession(Timestamps, Base):
    """A signed-in browser (rung 7): the sha256 of its cookie's id, the user's session generation at sign-in,
    the organization its pages act in, and when it was last used and expires."""

    __tablename__ = "browser_sessions"

    id: Mapped[int] = mapped_column(ID, primary_key=True)
    user_id: Mapped[int] = mapped_column(ID, ForeignKey("users.id"))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    generation: Mapped[int] = mapped_column(Integer, default=0)
    selected_organization_id: Mapped[int | None] = mapped_column(ID, default=None)
    csrf_secret: Mapped[str] = mapped_column(String(64))
    last_seen_at: Mapped[datetime] = mapped_column(UTCDateTime())
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime())
