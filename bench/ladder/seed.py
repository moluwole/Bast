"""Seed the schema of one rung (created by `panther migration:*` from `bast_app` at that rung).

    python -m bench.ladder.seed --rung 4 --database-url postgresql+asyncpg://... (APP_KEY in the environment)

Rung 1 has no database. From rung 2 the shop has customers and orders: pending orders
1..LIST_ORDERS (and one order too large for a clerk) in the first organization, and
APPROVE_ORDERS pending orders from APPROVE_FIRST_ID in the second (rung 2 and 3 have no
organizations: the same rows, in one table). From rung 3 there are three users (owner, manager,
clerk) and the roles they hold: app-wide at rung 3, as memberships from rung 4. At rung 7 the manager
and the clerk each have a signed-in browser session in the first organization, under the fixed ids
of `common.MANAGER_SESSION` and `common.CLERK_SESSION` (the table holds their sha256), last seen now
and expiring `common.SESSION_DAYS` from now.

Prints one line of JSON: the tokens of the owner, manager and clerk (from rung 3, signed with
APP_KEY) and the organization ids (from rung 4). Seeding again starts from empty tables, so every
run begins with every order pending and no audit rows.
"""

import argparse
import asyncio
import json
import os
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt
from sqlalchemy import inspect, text
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from bench.ladder import common

ACCESS_TOKEN_TYPE = "access"


def mint_token(user_id: int, app_key: str, *, ttl: int = 24 * 3600) -> str:
    """An HS256 access token for `user_id`, with the claims Bast's own access tokens carry."""
    now = int(time.time())
    # "gen": the user's session generation (seeded users are in generation 0).
    claims = {"sub": str(user_id), "iat": now, "exp": now + ttl, "typ": ACCESS_TOKEN_TYPE, "gen": 0}
    return jwt.encode(claims, common.auth_key(app_key), algorithm="HS256")  # pyright: ignore[reportUnknownMemberType]


async def seed(
    database_url: str,
    rung: int,
    *,
    app_key: str | None = None,
    list_orders: int = common.LIST_ORDERS,
    approve_orders: int = common.APPROVE_ORDERS,
) -> dict[str, Any]:
    """Empty and fill the tables of `rung`; returns what the CLI prints."""
    result: dict[str, Any] = {}
    if rung >= 3:
        if not app_key:
            raise ValueError("Seeding rung 3 and up mints access tokens: pass app_key (APP_KEY)")
        result["owner_token"] = mint_token(common.OWNER_ID, app_key)
        result["manager_token"] = mint_token(common.MANAGER_ID, app_key)
        result["clerk_token"] = mint_token(common.CLERK_ID, app_key)
    if rung >= 4:
        result |= {"list_org": common.LIST_ORG, "approve_org": common.APPROVE_ORG}
    if rung < 2:
        return result
    engine = create_async_engine(database_url)
    try:
        async with engine.begin() as conn:
            postgres = conn.dialect.name == "postgresql"
            await _empty(conn, rung, postgres)
            await _fill(conn, rung, postgres, list_orders, approve_orders)
    finally:
        await engine.dispose()
    return result


async def _empty(conn: AsyncConnection, rung: int, postgres: bool) -> None:
    present = await conn.run_sync(lambda sync: set(inspect(sync).get_table_names()))
    tables = [name for name in reversed(common.tables_of(rung)) if name in present]
    if postgres:
        await conn.execute(text(f"TRUNCATE {', '.join(tables)} RESTART IDENTITY CASCADE"))
    else:
        for name in tables:
            await conn.execute(text(f"DELETE FROM {name}"))


async def _fill(conn: AsyncConnection, rung: int, postgres: bool, list_orders: int, approve_orders: int) -> None:
    tenant = rung >= 4
    stamp = common.SEED_TIME
    # A bound timestamp: asyncpg wants a datetime for a timestamptz, SQLite stores the text it is given.
    now_sql, now = ("CAST(:now AS timestamptz)", stamp) if postgres else (":now", stamp.strftime("%Y-%m-%d %H:%M:%S.%f"))

    async def run(sql: str, **params: Any) -> None:
        await conn.execute(text(sql), params)

    if tenant:
        await run("INSERT INTO organizations (id, name, slug) VALUES (1, 'first', 'first'), (2, 'second', 'second')")
    if rung >= 3:
        # password_hash is a placeholder: the benchmark mints tokens directly and never logs in
        await run(
            "INSERT INTO users (id, email, password_hash, name, is_active) VALUES "
            "(1, 'owner@ladder.test', 'x', 'Owner', true), (2, 'manager@ladder.test', 'x', 'Manager', true), "
            "(3, 'clerk@ladder.test', 'x', 'Clerk', true)"
        )
        if tenant:
            await run(
                "INSERT INTO memberships (user_id, organization_id, role) VALUES "
                "(1, 1, 'owner'), (2, 1, 'manager'), (2, 2, 'manager'), (3, 1, 'clerk'), (3, 2, 'clerk')"
            )
        else:
            await run("INSERT INTO user_roles (user_id, role) VALUES (1, 'owner'), (2, 'manager'), (3, 'clerk')")
    org_columns, org_one, org_two = ("organization_id, ", "1, ", "2, ") if tenant else ("", "", "")
    await run(
        f"INSERT INTO customers (id, {org_columns}name, email) VALUES "
        f"(1, {org_one}'Grace', 'grace@ladder.test'), (2, {org_two}'Ada', 'ada@ladder.test')"
    )

    async def orders(first: int, last: int, org: str, customer: int, total: str) -> None:
        columns = f"id, {org_columns}customer_id, total, status, created_at, updated_at"
        row = f"{org}{customer}, {total}, 'pending', {now_sql}, {now_sql}"
        if postgres:
            await run(f"INSERT INTO orders ({columns}) SELECT g, {row} FROM generate_series({first}, {last}) g", now=now)
        else:
            await run(
                f"WITH RECURSIVE seq(g) AS (SELECT {first} UNION ALL SELECT g + 1 FROM seq WHERE g < {last}) "
                f"INSERT INTO orders ({columns}) SELECT g, {row} FROM seq",
                now=now,
            )

    if list_orders > 0:
        await orders(1, list_orders, org_one, 1, "(g % 900) + 10.50")
    await orders(list_orders + 1, list_orders + 1, org_one, 1, str(common.BIG_ORDER_TOTAL))
    if approve_orders > 0:
        first = common.APPROVE_FIRST_ID
        await orders(first, first + approve_orders - 1, org_two, 2, "(g % 900) + 10.50")
    if rung >= 7:
        await _sessions(conn, postgres)
    if postgres:
        for table in common.tables_of(rung):
            if table not in ("memberships", "user_roles"):
                await run(f"SELECT setval(pg_get_serial_sequence('{table}', 'id'), (SELECT max(id) FROM {table}))")
        await run("ANALYZE")


async def _sessions(conn: AsyncConnection, postgres: bool) -> None:
    """The manager's and the clerk's browser sessions (rung 7), timed from now: Bast checks them against the clock."""
    now = datetime.now(UTC)
    expires = now + timedelta(days=common.SESSION_DAYS)

    def stamp(value: datetime) -> datetime | str:
        return value if postgres else value.strftime("%Y-%m-%d %H:%M:%S.%f")

    cast = "CAST({} AS timestamptz)" if postgres else "{}"
    now_sql, expires_sql = cast.format(":now"), cast.format(":expires")
    for number, (user_id, session_id) in enumerate(
        ((common.MANAGER_ID, common.MANAGER_SESSION), (common.CLERK_ID, common.CLERK_SESSION)), start=1
    ):
        await conn.execute(
            text(
                "INSERT INTO browser_sessions (id, user_id, token_hash, generation, selected_organization_id, "
                "csrf_secret, last_seen_at, expires_at, created_at, updated_at) VALUES "
                f"(:id, :user_id, :token_hash, 0, :org, :csrf, {now_sql}, {expires_sql}, {now_sql}, {now_sql})"
            ),
            {
                "id": number,
                "user_id": user_id,
                "token_hash": common.session_hash(session_id),
                "org": common.LIST_ORG,
                "csrf": common.SESSION_CSRF_SECRET,
                "now": stamp(now),
                "expires": stamp(expires),
            },
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0] if __doc__ else None)
    parser.add_argument("--rung", type=int, required=True, choices=common.RUNGS)
    parser.add_argument("--database-url", default=os.environ.get("DATABASE_URL"))
    parser.add_argument("--list-orders", type=int, default=common.LIST_ORDERS)
    parser.add_argument("--approve-orders", type=int, default=common.APPROVE_ORDERS)
    args = parser.parse_args()
    if args.rung >= 2 and not args.database_url:
        parser.error("--database-url (or DATABASE_URL) is required from rung 2")
    result = asyncio.run(
        seed(
            args.database_url,
            args.rung,
            app_key=os.environ.get("APP_KEY"),
            list_orders=args.list_orders,
            approve_orders=args.approve_orders,
        )
    )
    print(json.dumps(result))


if __name__ == "__main__":
    main()
