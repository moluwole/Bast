"""Helpers for tests/public_ids: the shop app (`tests.apps.minishop`) built with `public_ids="uid"`, so every
model, Bast's own included, has a generated `uid` as its public id; members, orders, and the checks that no
primary key reaches a client."""

import os
import sys
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import httpx
from pydantic import SecretStr

from bast import Bast, Settings
from bast._context import context, system
from bast.auth import User, access_subject, hash_password, issue_access_token
from bast.database import engine as bast_db
from bast.models import registry
from bast.organizations import Membership, Organization
from tests.conftest import ALL_FEATURES
from tests.support import shop_actions as _shop_actions  # noqa: F401  # pyright: ignore[reportUnusedImport]  # registers once, outside any snapshot
from tests.support.shop_models import Customer, Order

SYSTEM = system("test")
SECRET = SecretStr("public-ids-tests-secret-key-at-least-32-bytes")
APP_MODULE = "tests.apps.minishop"


def settings_for(tmp_path: Path, **overrides: Any) -> Settings:
    url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/public-ids.db"
    return Settings(database_url=url, app_key=overrides.pop("app_key", SECRET), **overrides)


@asynccontextmanager
async def public_shop(
    tmp_path: Path, features: Sequence[str] = ALL_FEATURES, *, module: str = APP_MODULE, **settings: Any
) -> AsyncGenerator[Bast]:
    """The shop (or the app `module`) with public ids, its tables created; dropped, and the models
    configured without public ids again, after. `settings`: overrides."""
    sys.modules.pop(module, None)
    configured = settings_for(tmp_path, **settings)
    built = Bast(modules=[module], features=tuple(features), settings=configured, public_ids="uid")
    engine = built.database.engine
    try:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.create_all)
        yield built
    finally:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.drop_all)
        await engine.dispose()
        bast_db.reset()
        registry.configure(features=frozenset(ALL_FEATURES))  # the next test's models without public ids


@asynccontextmanager
async def http_client(app: Bast) -> AsyncGenerator[httpx.AsyncClient]:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        yield c


class Member:
    """A user who owns an organization: its pk and public id, and the headers that act in it."""

    def __init__(self, org: Organization, user: User, headers: dict[str, str]) -> None:
        self.org = org
        self.user = user
        self.headers = headers

    @property
    def org_uid(self) -> str:
        return uid(self.org)


async def make_member(email: str, role: str = "owner") -> Member:
    async with context(actor=SYSTEM, org=None):
        org = Organization(name=email, slug=email.split("@")[0])
        await org.save()
        user = User(email=email, password_hash=hash_password("correct horse battery"), name="Member")
        await user.save()
        await Membership(user_id=user.id, organization_id=org.id, role=role).save()
    token = issue_access_token(access_subject(user))
    return Member(org, user, {"Authorization": f"Bearer {token}", "X-Organization": uid(org)})


async def make_order(member: Member, total: str = "12.50") -> tuple[Customer, Order]:
    async with context(actor=SYSTEM, org=member.org.id):
        customer = Customer(name="Ada", email="ada@x.io")
        await customer.save()
        order = Order(customer_id=customer.id, total=Decimal(total))
        await order.save()
        return customer, order


def tampered(cursor: str) -> str:
    """A sealed `cursor` with one bit of its middle byte flipped. Changing the last base64 character instead
    may leave the decoded bytes the same (its unused low bits), so the cursor would still be valid."""
    import base64

    raw = bytearray(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
    raw[len(raw) // 2] ^= 0x01
    return base64.urlsafe_b64encode(bytes(raw)).decode().rstrip("=")


def uid(record: Any) -> str:
    """The public id the app-wide setting generated on `record`, as text."""
    value: object = getattr(record, "uid")
    return str(value)


async def every_pk() -> set[int]:
    """Every primary key in the shop's and Bast's tables: none may appear in a response."""
    found: set[int] = set()
    async with context(actor=SYSTEM, org=None) as ctx:
        for table in registry.metadata.sorted_tables:
            if "id" in table.c:
                rows = await ctx.session.execute(table.select().with_only_columns(table.c.id))
                found.update(int(row[0]) for row in rows)
    return found


def ints_in(value: Any) -> set[int]:
    """Every int (not bool) anywhere in a decoded JSON value, and every all-digit string."""
    if isinstance(value, bool):
        return set()
    if isinstance(value, int):
        return {value}
    if isinstance(value, str):
        return {int(value)} if value.isdigit() and len(value) <= 18 else set()
    found: set[int] = set()
    if isinstance(value, dict):
        for item in cast(dict[str, Any], value).values():
            found |= ints_in(item)
    elif isinstance(value, list):
        for item in cast(list[Any], value):
            found |= ints_in(item)
    return found
