"""The FastAPI side of the ladder: `create_app(rung)` builds the app of one rung.

    LADDER_RUNG=3 DATABASE_URL=... APP_KEY=... granian --interface asgi --factory bench.ladder.fastapi_app:from_env

Each rung is written the way a typical team writes FastAPI, and does the work its Bast twin does,
no more and no less:

  rung 1  a Pydantic body, `response_model`, no database
  rung 2  an async SQLAlchemy ORM session per request (`Depends(get_session)`), Pydantic
          `response_model`s built from the ORM rows
  rung 3  `Depends(current_user)`: decode the bearer token, load the user and its app-wide roles
  rung 4  `Depends(current_membership)`: the `X-Organization` membership and its role; every query
          filters on the organization; the clerk scope
  rung 5  an audit row after the commit (its own session and transaction), redacted with the same
          pattern as `bast.audit` (copied, see `common.redact`), then the `order.approved` handler
  rung 6  rung 5's approve (the list is rung 5's), and a `notify_customer` Celery task queued for the
          order once it is approved: the order is loaded again and the job's policy (manager role)
          checked before the commit, as Bast's `dispatch` does; `.delay()` is called after the
          audit row and the event, straight from the async endpoint, as typical code does. With
          the Redis result backend on (Celery's default once a team wants job status), each
          `.delay()` is three blocking Redis commands on the event loop: the LPUSH of the
          message, then a SUBSCRIBE and an UNSUBSCRIBE on the task's result channel, the two
          from the result backend's producer side (the discarded AsyncResult unsubscribes).
          Bast's enqueue is one Lua call. Kept as Celery's default on purpose (the typical-team
          target); the task is `bench.ladder.celery_app`'s.

Bast's error envelope (`{"error": {"code", "message", "details"}}`) is what this app answers too:
exception handlers turn `ApiError`, request validation errors and Starlette's 404/405 into it, as
a team with its own envelope would.

Nothing is built at import. DATABASE_URL, APP_KEY and (rung 6) REDIS_URL come from the arguments or
the environment.
"""

import base64
import json
import os
import re
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from decimal import Decimal
from typing import Annotated, Any, Final

import jwt
from fastapi import Depends, FastAPI, Header, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from starlette.exceptions import HTTPException as StarletteHTTPException

from bench.ladder import common
from bench.ladder.common import redact
from bench.ladder.models import AuditEntry, Membership, Order, TenantOrder, User, UserRole

Sessions = async_sessionmaker[AsyncSession]
Enqueue = Callable[[int, int, int], object]
"""Queues `notify_customer(order_id, user_id, organization_id)` (rung 6): the Celery task's `delay`."""

DEFAULT_PAGE_SIZE: Final = 25
MAX_PAGE_SIZE: Final = 100
ORGANIZATION_HEADER: Final = "X-Organization"
_USER_ID: Final = re.compile(r"[1-9][0-9]{0,17}")
_ORGANIZATION_ID: Final = re.compile(r"[0-9]{1,18}")

# --- the error envelope ------------------------------------------------------------------------------


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, details: Any = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details


def envelope(code: str, message: str, details: Any = None) -> dict[str, Any]:
    return {"error": {"code": code, "message": message, "details": details}}


class NotAMember(ApiError):
    """A signed-in user named an organization they do not belong to (`user_id` is who, for the audit row)."""

    def __init__(self, user_id: int) -> None:
        super().__init__(403, "forbidden", "You are not a member of this organization")
        self.user_id = user_id


def unauthenticated(message: str) -> ApiError:
    return ApiError(401, "unauthenticated", message)


def forbidden(message: str = "You are not allowed to do this") -> ApiError:
    return ApiError(403, "forbidden", message)


def not_found(message: str = "Not found") -> ApiError:
    return ApiError(404, "not_found", message)


async def api_error_handler(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, ApiError)
    return JSONResponse(envelope(exc.code, exc.message, exc.details), exc.status)


async def validation_error_handler(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, RequestValidationError)
    details = [{"type": e["type"], "loc": e["loc"][1:], "msg": e["msg"]} for e in exc.errors()]  # no "body" prefix
    return JSONResponse(envelope("validation_error", "Invalid input", details), 422)


async def http_error_handler(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, StarletteHTTPException)
    if exc.status_code == 404:
        return JSONResponse(envelope("not_found", "Not found"), 404)
    if exc.status_code == 405:
        return JSONResponse(envelope("method_not_allowed", "Method not allowed"), 405, dict(exc.headers or {}))
    return JSONResponse(envelope("bad_request", "Bad request"), exc.status_code)


# --- rung 1 ------------------------------------------------------------------------------------------


class QuoteIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    symbol: str
    quantity: Annotated[int, Field(gt=0)]


class QuoteOut(BaseModel):
    symbol: str
    quantity: int
    unit_price: Decimal
    total: Decimal


def add_quote(app: FastAPI) -> None:
    @app.post("/api/quote", response_model=QuoteOut)
    async def quote(body: QuoteIn) -> QuoteOut:
        return QuoteOut(
            symbol=body.symbol,
            quantity=body.quantity,
            unit_price=common.UNIT_PRICE,
            total=common.UNIT_PRICE * body.quantity,
        )


# --- the orders (rungs 2-5) --------------------------------------------------------------------------


class OrderOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    customer_id: int
    total: Decimal
    status: str
    created_at: Any
    updated_at: Any


class TenantOrderOut(OrderOut):
    organization_id: int


class Page[T](BaseModel):
    items: list[T]
    next_cursor: str | None


def after_id(cursor: str | None) -> int | None:
    """The id a keyset cursor carries (`{"id": 7}`, URL-safe base64), the one Bast hands out."""
    if cursor is None:
        return None
    try:
        payload = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        last = payload["id"]
    except (ValueError, KeyError, TypeError):
        raise ApiError(422, "validation_error", "Invalid cursor", {"after": "Invalid cursor"}) from None
    if not isinstance(last, int) or isinstance(last, bool):
        raise ApiError(422, "validation_error", "Invalid cursor", {"after": "Invalid cursor"})
    return last


def next_cursor(last_id: int) -> str:
    return base64.urlsafe_b64encode(json.dumps({"id": last_id}, separators=(",", ":")).encode()).decode().rstrip("=")


def page_size(first: int | None) -> int:
    return min(DEFAULT_PAGE_SIZE if first is None else first, MAX_PAGE_SIZE)


async def get_session_from(sessions: Sessions) -> AsyncIterator[AsyncSession]:
    async with sessions() as session:
        yield session


def add_orders_rung_2(app: FastAPI, sessions: Sessions) -> None:
    async def get_session() -> AsyncIterator[AsyncSession]:
        async for session in get_session_from(sessions):
            yield session

    @app.get("/api/orders", response_model=Page[OrderOut])
    async def list_orders(
        first: Annotated[int | None, Query(ge=1)] = None,
        after: str | None = None,
        session: AsyncSession = Depends(get_session),
    ) -> dict[str, Any]:
        size = page_size(first)
        query = select(Order).order_by(Order.id).limit(size + 1)
        if (last := after_id(after)) is not None:
            query = query.where(Order.id > last)
        rows = list((await session.scalars(query)).all())
        items = rows[:size]
        return {"items": items, "next_cursor": next_cursor(items[-1].id) if len(rows) > size else None}

    @app.post("/api/orders/{order_id}/approve", response_model=OrderOut)
    async def approve_order(order_id: int, session: AsyncSession = Depends(get_session)) -> Order:
        order = (await session.scalars(select(Order).where(Order.id == order_id).limit(1))).first()
        if order is None:
            raise not_found("Order not found")
        order.status = "approved"
        await session.commit()
        return order


# --- the caller (rungs 3-5) --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Caller:
    """Who is calling: nobody (no credentials), a user with their app-wide roles (rung 3), or a user
    in one organization with that membership's role (rungs 4 and 5)."""

    user_id: int | None = None
    organization_id: int | None = None
    roles: frozenset[str] = frozenset()


def is_staff(caller: Caller) -> bool:
    return any(role in caller.roles for role in common.STAFF_ROLES)


def can_approve(caller: Caller, order: Order | TenantOrder) -> bool:
    return common.MANAGER_ROLE in caller.roles and order.status == "pending"


def sees_only_small_orders(caller: Caller) -> bool:
    """The clerk scope (rungs 4 and 5)."""
    return common.CLERK_ROLE in caller.roles and not any(role in caller.roles for role in common.CLERK_SEES_ALL_ROLES)


def bearer_token(authorization: str) -> str:
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token or " " in token:
        raise unauthenticated("Authorization must be `Bearer <access token>`")
    return token


def decode_token(token: str, key: bytes) -> int:
    """The user id of a valid access token (HS256, `exp`, `iat`, `sub` and `typ: access` required)."""
    try:
        claims: dict[str, Any] = jwt.decode(  # pyright: ignore[reportUnknownMemberType]
            token, key, algorithms=["HS256"], options={"require": ["exp", "iat", "sub"]}, leeway=0
        )
    except jwt.PyJWTError:
        raise unauthenticated("Invalid or expired access token") from None
    sub = claims.get("sub")
    if claims.get("typ") != "access" or not isinstance(sub, str) or not _USER_ID.fullmatch(sub):
        raise unauthenticated("Invalid or expired access token")
    return int(sub)



async def active_user_id(session: AsyncSession, authorization: str, key: bytes) -> int:
    user_id = decode_token(bearer_token(authorization), key)
    user = await session.get(User, user_id)
    if user is None or not user.is_active:
        raise unauthenticated("Invalid or expired access token")
    return user_id


def add_orders_rung_3(app: FastAPI, sessions: Sessions, key: bytes) -> None:
    async def get_session() -> AsyncIterator[AsyncSession]:
        async for session in get_session_from(sessions):
            yield session

    async def current_user(
        authorization: Annotated[str | None, Header()] = None, session: AsyncSession = Depends(get_session)
    ) -> Caller:
        if authorization is None:
            return Caller()
        user_id = await active_user_id(session, authorization, key)
        roles = (await session.scalars(select(UserRole.role).where(UserRole.user_id == user_id))).all()
        return Caller(user_id=user_id, roles=frozenset(roles))

    @app.get("/api/orders", response_model=Page[OrderOut])
    async def list_orders(
        first: Annotated[int | None, Query(ge=1)] = None,
        after: str | None = None,
        caller: Caller = Depends(current_user),
        session: AsyncSession = Depends(get_session),
    ) -> dict[str, Any]:
        if not is_staff(caller):
            raise forbidden()
        size = page_size(first)
        query = select(Order).order_by(Order.id).limit(size + 1)
        if (last := after_id(after)) is not None:
            query = query.where(Order.id > last)
        rows = list((await session.scalars(query)).all())
        items = rows[:size]
        return {"items": items, "next_cursor": next_cursor(items[-1].id) if len(rows) > size else None}

    @app.post("/api/orders/{order_id}/approve", response_model=OrderOut)
    async def approve_order(
        order_id: int, caller: Caller = Depends(current_user), session: AsyncSession = Depends(get_session)
    ) -> Order:
        order = (await session.scalars(select(Order).where(Order.id == order_id).limit(1))).first()
        if order is None:
            raise not_found("Order not found")
        if not can_approve(caller, order):
            raise forbidden()
        order.status = "approved"
        await session.commit()
        return order


# --- organizations (rungs 4 and 5) -------------------------------------------------------------------


def organization_id_of(header: str | None) -> int | None:
    if header is None:
        return None
    if not _ORGANIZATION_ID.fullmatch(header):
        raise ApiError(
            422,
            "validation_error",
            f"{ORGANIZATION_HEADER} must be an organization id",
            {ORGANIZATION_HEADER: "Must be an integer"},
        )
    return int(header)


async def resolve_membership(
    session: AsyncSession, key: bytes, authorization: str | None, organization: str | None
) -> Caller:
    """The caller and, with `X-Organization`, the organization they act in and their role there."""
    org_id = organization_id_of(organization)
    if authorization is None:
        if org_id is not None:
            raise unauthenticated("Authentication is required to act in an organization")
        return Caller()
    user_id = await active_user_id(session, authorization, key)
    if org_id is None:
        return Caller(user_id=user_id)
    role = (
        await session.scalars(
            select(Membership.role).where(Membership.user_id == user_id, Membership.organization_id == org_id).limit(1)
        )
    ).first()
    if role is None:
        raise NotAMember(user_id)
    return Caller(user_id=user_id, organization_id=org_id, roles=frozenset({role}))


# --- the audit row and the event (rung 5) ------------------------------------------------------------

async def write_audit(
    sessions: Sessions,
    *,
    caller: Caller,
    organization_id: int | None,
    record_id: int | None,
    inputs: dict[str, Any],
    outcome: str,
    error: str | None,
) -> None:
    """One audit row, in its own session and transaction, committed at once."""
    async with sessions() as session:
        session.add(
            AuditEntry(
                organization_id=organization_id,
                actor_type="user" if caller.user_id is not None else "anonymous",
                actor_id=None if caller.user_id is None else str(caller.user_id),
                action="approve_order",
                via="rest",
                record_id=record_id,
                inputs=redact(inputs),
                outcome=outcome,
                error=error,
            )
        )
        await session.commit()


def add_orders_rung_4(
    app: FastAPI, sessions: Sessions, key: bytes, *, audit: bool, enqueue: Enqueue | None = None
) -> None:
    """Rungs 4, 5 (`audit`) and 6 (`enqueue`): the same routes, every query in the caller's organization."""

    async def get_session() -> AsyncIterator[AsyncSession]:
        async for session in get_session_from(sessions):
            yield session

    async def current_membership(
        x_organization: Annotated[str | None, Header()] = None,
        authorization: Annotated[str | None, Header()] = None,
        session: AsyncSession = Depends(get_session),
    ) -> Caller:
        return await resolve_membership(session, key, authorization, x_organization)

    async def approving_membership(
        x_organization: Annotated[str | None, Header()] = None,
        authorization: Annotated[str | None, Header()] = None,
        session: AsyncSession = Depends(get_session),
    ) -> Caller:
        """`current_membership` for the approve route: a refused caller is audited (rung 5)."""
        try:
            return await resolve_membership(session, key, authorization, x_organization)
        except ApiError as exc:
            # Bast audits a refusal only when credentials were presented: a bad token, or a non-member.
            if audit and isinstance(exc, NotAMember):
                await write_refused(exc, Caller(user_id=exc.user_id), "PolicyDenied", x_organization)
            elif audit and authorization is not None and exc.status == 401:
                await write_refused(exc, Caller(), "Unauthenticated", x_organization)
            raise

    async def write_refused(exc: ApiError, who: Caller, error: str, claimed: str | None) -> None:
        await write_audit(
            sessions,
            caller=who,
            organization_id=None,
            record_id=None,
            inputs={"claimed_organization": claimed},
            outcome="denied",
            error=error,
        )

    @app.get("/api/orders", response_model=Page[TenantOrderOut])
    async def list_orders(
        first: Annotated[int | None, Query(ge=1)] = None,
        after: str | None = None,
        caller: Caller = Depends(current_membership),
        session: AsyncSession = Depends(get_session),
    ) -> dict[str, Any]:
        if not is_staff(caller):
            raise forbidden()
        size = page_size(first)
        query = select(TenantOrder).where(TenantOrder.organization_id == caller.organization_id)
        if sees_only_small_orders(caller):
            query = query.where(TenantOrder.total < common.CLERK_ORDER_LIMIT)
        if (last := after_id(after)) is not None:
            query = query.where(TenantOrder.id > last)
        rows = list((await session.scalars(query.order_by(TenantOrder.id).limit(size + 1))).all())
        items = rows[:size]
        return {"items": items, "next_cursor": next_cursor(items[-1].id) if len(rows) > size else None}

    async def refuse(session: AsyncSession, caller: Caller, order_id: int) -> ApiError:
        """Roll back and audit a policy refusal (rung 5 and up); the error to raise."""
        if audit:
            await session.rollback()
            await write_audit(
                sessions,
                caller=caller,
                organization_id=caller.organization_id,
                record_id=order_id,
                inputs={"order_id": order_id},
                outcome="denied",
                error="PolicyDenied",
            )
        return forbidden()

    @app.post("/api/orders/{order_id}/approve", response_model=TenantOrderOut)
    async def approve_order(
        order_id: int, caller: Caller = Depends(approving_membership), session: AsyncSession = Depends(get_session)
    ) -> TenantOrder:
        query = select(TenantOrder).where(TenantOrder.id == order_id, TenantOrder.organization_id == caller.organization_id)
        if sees_only_small_orders(caller):
            query = query.where(TenantOrder.total < common.CLERK_ORDER_LIMIT)
        order = (await session.scalars(query.limit(1))).first()
        if order is None:
            raise not_found("Order not found")  # not found while loading: no audit row, as in Bast
        if not can_approve(caller, order):
            raise await refuse(session, caller, order_id)
        order.status = "approved"
        if enqueue is not None:
            # Bast's `dispatch` loads the job's record again in the action's transaction and checks
            # the job's policy (manager role, record present) for the caller before queueing.
            again = (await session.scalars(query.limit(1))).first()
            if again is None or common.MANAGER_ROLE not in caller.roles:
                raise await refuse(session, caller, order_id)
        await session.commit()
        if audit:
            await write_audit(
                sessions,
                caller=caller,
                organization_id=caller.organization_id,
                record_id=order_id,
                inputs={"order_id": order_id},
                outcome="succeeded",
                error=None,
            )
            await common.order_approved(order.id)
        if enqueue is not None:
            assert caller.user_id is not None and caller.organization_id is not None
            enqueue(order.id, caller.user_id, caller.organization_id)
        return order


# --- the app -----------------------------------------------------------------------------------------


def create_app(
    rung: int,
    *,
    database_url: str | None = None,
    app_key: str | None = None,
    redis_url: str | None = None,
    enqueue: Enqueue | None = None,
) -> FastAPI:
    """The FastAPI app of `rung` (1-6); the database URL, signing key and (rung 6) Redis URL default
    to DATABASE_URL, APP_KEY and REDIS_URL. At rung 6 `enqueue` defaults to the Celery task's
    `delay` (the tests pass a recorder)."""
    if rung not in common.RUNGS:
        raise ValueError(f"The ladder has rungs {common.RUNGS[0]}-{common.RUNGS[-1]}, not {rung}")
    engine: AsyncEngine | None = None
    if rung >= 2:
        database_url = database_url or os.environ["DATABASE_URL"]
        engine = create_async_engine(database_url)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncGenerator[None]:
        try:
            yield
        finally:
            if engine is not None:
                await engine.dispose()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.engine = engine
    app.add_exception_handler(ApiError, api_error_handler)
    app.add_exception_handler(RequestValidationError, validation_error_handler)
    app.add_exception_handler(StarletteHTTPException, http_error_handler)
    if rung == 1:
        add_quote(app)
        return app
    assert engine is not None
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    if rung == 2:
        add_orders_rung_2(app, sessions)
        return app
    key = common.auth_key(app_key or os.environ["APP_KEY"])
    if rung == 3:
        add_orders_rung_3(app, sessions, key)
    elif rung < 6:
        add_orders_rung_4(app, sessions, key, audit=rung == 5)
    else:
        if enqueue is None:
            assert database_url is not None
            enqueue = default_enqueue(redis_url or os.environ["REDIS_URL"], database_url)
        add_orders_rung_4(app, sessions, key, audit=True, enqueue=enqueue)
        app.state.enqueue = enqueue
    return app


def default_enqueue(redis_url: str, database_url: str) -> Enqueue:
    """The Celery task's `delay` on a Celery app of its own (imported here: rungs 1-5 never load Celery).

    Each call is three Redis commands with the result backend on: LPUSH, then SUBSCRIBE and
    UNSUBSCRIBE on the result channel (the result backend's producer side)."""
    from bench.ladder import celery_app

    return celery_app.make_celery(redis_url, database_url).tasks[celery_app.NOTIFY_TASK].delay


def from_env() -> FastAPI:
    """`create_app` for the rung named by `LADDER_RUNG` (an app factory for Granian)."""
    return create_app(int(os.environ["LADDER_RUNG"]))
