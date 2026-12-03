"""Seed the benchmark database (run after `bast migrate`).

Organization 1 ("bench"): one customer, one owner and one manager (both members), 10 000 pending
orders (ids 1..10000) for the list benchmark.
Organization 2 ("bench-approve"): the same manager as a member, and 2 000 000 pending orders with
ids 1 000 000..2 999 999, the pool the approve benchmark picks from at random (oha cannot walk ids
in order, so a large pool keeps repeat picks, which find the order already approved, rare).

Prints one line of JSON: the manager's access token and the organization ids.

    python bench/seed.py            (BAST_DATABASE_URL and BAST_SECRET_KEY in the environment)
"""

import asyncio
import json
import os

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from bast.auth import issue_access_token
from bast.settings import Settings, configure_settings

APPROVE_POOL = (1_000_000, 2_999_999)

SQL = [
    "TRUNCATE organizations, users, memberships, customers, orders, order_items, bast_audit_entries RESTART IDENTITY CASCADE",
    "INSERT INTO organizations (id, name, slug) VALUES (1, 'bench', 'bench'), (2, 'bench-approve', 'bench-approve')",
    # password_hash is a placeholder: the benchmark mints tokens directly and never logs in
    "INSERT INTO users (id, email, password_hash, name, is_active) VALUES "
    "(1, 'owner@bench.test', 'x', 'Owner', true), (2, 'manager@bench.test', 'x', 'Manager', true)",
    "INSERT INTO memberships (user_id, organization_id, role) VALUES (1, 1, 'owner'), (2, 1, 'manager'), (2, 2, 'manager')",
    "INSERT INTO customers (id, organization_id, name, email) VALUES (1, 1, 'Grace', 'grace@bench.test'), (2, 2, 'Ada', 'ada@bench.test')",
    "INSERT INTO orders (id, organization_id, customer_id, total, status) "
    "SELECT g, 1, 1, (g % 900) + 10.50, 'pending' FROM generate_series(1, 10000) g",
    "INSERT INTO orders (id, organization_id, customer_id, total, status) "
    f"SELECT g, 2, 2, (g % 900) + 10.50, 'pending' FROM generate_series({APPROVE_POOL[0]}, {APPROVE_POOL[1]}) g",
    "SELECT setval('orders_id_seq', 3000000)",
    "SELECT setval('users_id_seq', 2)",
    "SELECT setval('organizations_id_seq', 2)",
    "SELECT setval('customers_id_seq', 2)",
    "ANALYZE",
]


async def main() -> None:
    url = os.environ["BAST_DATABASE_URL"]
    engine = create_async_engine(url)
    async with engine.begin() as conn:
        for statement in SQL:
            await conn.execute(text(statement))
    await engine.dispose()
    configure_settings(Settings())
    print(json.dumps({"manager_token": issue_access_token(2, ttl=24 * 3600), "list_org": 1, "approve_org": 2}))


asyncio.run(main())
