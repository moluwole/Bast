"""The hand-tuned "stretch" FastAPI app: the shop's order list and approve at rung 5, hand-written on FastAPI
with SQLAlchemy Core and no Pydantic (the ladder in bench/ladder has the typical-team parity apps).

It does the same work per request as Bast's pipeline does for these two calls (see
bench/RESULTS.md for the full comparison and what each side does and does not do):

  every request   decode an HS256 access token, load the user, check `X-Organization` membership
                  (the same two queries Bast's request resolution runs)
  list            role check, then an organization-scoped keyset page (first + 1 rows)
  approve         role check, load the order inside the organization, "pending" check, then one
                  transaction updating the status; afterwards one audit row in its own transaction

It reads the same tables Bast migrated (organizations, users, memberships, orders,
bast_audit_entries), through SQLAlchemy Core on asyncpg with SQLAlchemy's default pool, exactly as
Bast does. Run: granian --interface asgi --workers 1 bench.fastapi_shop:app

Environment: DATABASE_URL (postgresql+asyncpg://...) and APP_KEY, as for Bast.
"""

import base64
import hashlib
import hmac
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import jwt
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import Response
from pydantic_core import from_json, to_json
from sqlalchemy import MetaData, Table, func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

# Access tokens are signed with a key derived from APP_KEY for "bast.auth", as Bast derives it.
SECRET = hmac.new(os.environ["APP_KEY"].encode(), b"bast.auth", hashlib.sha256).digest()
STAFF = {"owner", "admin", "manager", "clerk"}
CLERK_ORDER_LIMIT = 1000

engine: AsyncEngine = create_async_engine(os.environ["DATABASE_URL"])
metadata = MetaData()
users: Table
memberships: Table
orders: Table
audit: Table


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    global users, memberships, orders, audit
    async with engine.connect() as conn:
        await conn.run_sync(metadata.reflect)
    users, memberships = metadata.tables["users"], metadata.tables["memberships"]
    orders, audit = metadata.tables["orders"], metadata.tables["bast_audit_entries"]
    yield


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


def error(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status, detail={"error": {"code": code, "message": message, "details": None}})


@app.exception_handler(HTTPException)
async def http_error(request: Request, exc: HTTPException) -> Response:
    return Response(to_json(exc.detail), status_code=exc.status_code, media_type="application/json")


async def authenticate(authorization: str | None, organization: str | None) -> tuple[int, int, str]:
    """(user id, organization id, role) for a bearer token and an `X-Organization` header."""
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not token or organization is None or not organization.isdigit():
        raise error(401, "unauthenticated", "Authentication is required")
    try:
        claims = jwt.decode(token, SECRET, algorithms=["HS256"], options={"require": ["exp", "iat", "sub"]})
    except jwt.PyJWTError:
        raise error(401, "unauthenticated", "Invalid or expired access token") from None
    user_id, org_id = int(claims["sub"]), int(organization)
    async with engine.connect() as conn:
        active = (await conn.execute(select(users.c.is_active).where(users.c.id == user_id))).scalar_one_or_none()
        if not active:
            raise error(401, "unauthenticated", "Invalid or expired access token")
        role = (
            await conn.execute(
                select(memberships.c.role).where(memberships.c.user_id == user_id, memberships.c.organization_id == org_id)
            )
        ).scalar_one_or_none()
    if role is None:
        raise error(403, "forbidden", "You are not a member of this organization")
    return user_id, org_id, role


def serialise(row: Any) -> dict[str, Any]:
    return {
        "id": row.id,
        "customer_id": row.customer_id,
        "total": str(row.total),
        "status": row.status,
        "organization_id": row.organization_id,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


def ok(body: Any) -> Response:
    return Response(to_json(body), media_type="application/json")


@app.get("/api/orders")
async def list_orders(
    first: int = 25,
    after: str | None = None,
    authorization: str | None = Header(None),
    x_organization: str | None = Header(None),
) -> Response:
    _, org_id, role = await authenticate(authorization, x_organization)
    if role not in STAFF:
        raise error(403, "forbidden", "You are not allowed to do this")
    size = max(1, min(first, 100))
    query = select(orders).where(orders.c.organization_id == org_id)
    if role == "clerk":  # the shop's scope: clerks see only small orders
        query = query.where(orders.c.total < CLERK_ORDER_LIMIT)
    if after is not None:
        query = query.where(orders.c.id > from_json(base64.urlsafe_b64decode(after + "=" * (-len(after) % 4)))[0])
    async with engine.connect() as conn:
        rows = (await conn.execute(query.order_by(orders.c.id).limit(size + 1))).all()
    page = rows[:size]
    cursor = None
    if len(rows) > size:
        cursor = base64.urlsafe_b64encode(to_json([page[-1].id])).decode().rstrip("=")
    return ok({"items": [serialise(row) for row in page], "next_cursor": cursor})


async def write_audit(org_id: int, user_id: int, order_id: int, outcome: str, error_name: str | None) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            insert(audit).values(
                organization_id=org_id,
                actor_type="user",
                actor_id=str(user_id),
                action="approve_order",
                via="rest",
                record_id=order_id,
                inputs={"order_id": order_id},
                outcome=outcome,
                error=error_name,
            )
        )


@app.post("/api/orders/{order_id}/approve")
async def approve_order(
    order_id: int,
    authorization: str | None = Header(None),
    x_organization: str | None = Header(None),
) -> Response:
    user_id, org_id, role = await authenticate(authorization, x_organization)
    async with engine.connect() as conn:
        query = select(orders).where(orders.c.id == order_id, orders.c.organization_id == org_id)
        if role == "clerk":
            query = query.where(orders.c.total < CLERK_ORDER_LIMIT)
        order = (await conn.execute(query)).first()
    if order is None:
        raise error(404, "not_found", "Not found")  # not found while loading: no audit row, as in Bast
    if role != "manager" or order.status != "pending":  # the policy
        await write_audit(org_id, user_id, order_id, "denied", "PolicyDenied")
        raise error(403, "forbidden", "You are not allowed to do this")
    async with engine.begin() as conn:
        result = await conn.execute(
            update(orders)
            .where(orders.c.id == order_id, orders.c.organization_id == org_id)
            .values(status="approved", updated_at=func.now())
            .returning(*orders.c)
        )
        approved = result.one()
    await write_audit(org_id, user_id, order_id, "succeeded", None)
    return ok(serialise(approved))
