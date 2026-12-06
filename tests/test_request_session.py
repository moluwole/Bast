"""One database session per REST request.

A REST request checks out one connection: the caller lookups and the action share one transaction,
and the audit entry is written in a second transaction on the same session, after the action's
transaction has ended (ruling R11). Counts are over the whole request (every checkout, BEGIN and
statement on the engine, see `tests.support.caller_counts.count_request_queries`).

Outside the REST door nothing changes: `bast.context()`, contexts opened inside an action's
`handle`, a `run_action` inside `handle`, and GraphQL keep a session of their own.
"""

import asyncio
import json
import os
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import event, inspect, text

from bast import Action, Bast, Context, Settings
from bast._context import context, current_context, system
from bast.actions import registry as action_registry
from bast.audit import AuditEntry
from bast.auth import ApiKey, User
from bast.auth.request import lookup
from bast.database import engine as bast_db
from bast.database.engine import get_database
from bast.database import session as session_module
from bast.database.session import _RequestSession  # pyright: ignore[reportPrivateUsage]
from bast.errors import ConfigurationError
from bast.events import on
from bast.hooks import Caller, get_hooks
from bast.models import registry
from bast.organizations import Organization
from bast.pipeline import run_action
from bast.serialization import dumps
from tests.conftest import ALL_FEATURES
from tests.support import shop_actions as _shop_actions  # noqa: F401  # registers once, outside any snapshot
from tests.support.caller_counts import RequestCounts, count_caller_queries, count_request_queries
from tests.support.shop_models import Customer
from tests.test_caller_queries import World, bearer, make_user, make_world

SYSTEM = system("test")
SECRET = SecretStr("request-session-tests-secret-key-at-least-32-bytes")


def _url(tmp_path: Path, name: str) -> str:
    return os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/{name}.db"


class Probe:
    """What the test actions report back, and the switch that holds `Stall` open."""

    def __init__(self) -> None:
        self.stalled = asyncio.Event()
        self.sessions: dict[str, Any] = {}
        self.handled: list[str] = []
        self.checked_out: list[int] = []
        self.handler_waiting = asyncio.Event()
        self.handler_release = asyncio.Event()


def _define_shop_actions(probe: Probe) -> None:
    """Test-only actions for the minishop app, registered inside the test's registry snapshot."""

    class WriteThenFail(Action):
        """Save a customer, then fail."""

        policy = "orders.create"

        async def handle(self, ctx: Context, name: str) -> None:
            await Customer(name=name, email=f"{name}@x.io").save()
            raise RuntimeError("after the write")

    class WriteThenUnrenderable(Action):
        """Save a customer, then return something the REST door cannot write as JSON."""

        policy = "orders.create"

        async def handle(self, ctx: Context, name: str) -> object:
            await Customer(name=name, email=f"{name}@x.io").save()
            return object()

    class RenameWithoutSave(Action):
        """Change a loaded customer without saving it, and return it (the commit's flush writes it)."""

        policy = "orders.create"
        path = "/test/rename-without-save"

        async def handle(self, ctx: Context, customer: Customer, name: str) -> Customer:
            customer.name = name
            return customer

    class AddWithoutSave(Action):
        """Create a customer with `session.add` alone, and return it."""

        policy = "orders.create"
        path = "/test/add-without-save"

        async def handle(self, ctx: Context, name: str) -> Customer:
            customer = Customer(name=name, email=f"{name}@x.io")
            ctx.session.add(customer)
            return customer

    class InnerContext(Action):
        """Save a customer in a context of its own, one through a nested action, then one in the
        action itself; fail if asked."""

        policy = "orders.create"

        async def handle(self, ctx: Context, fail: bool = False) -> dict[str, Any]:
            probe.sessions["action"] = ctx.session
            async with context(actor=SYSTEM, org=ctx.organization_id, label="inner") as inner:
                probe.sessions["inner"] = inner.session
                await Customer(name="inner", email="inner@x.io").save()
            await run_action(
                action_registry["create_customer"],
                {"name": "nested", "email": "nested@x.io"},
                actor=ctx.actor,
                organization_id=ctx.organization_id,
                via="internal",
            )
            # Written last: SQLite allows one writer, so the inner ones must commit first.
            await Customer(name="outer", email="outer@x.io").save()
            if fail:
                raise RuntimeError("after the inner context committed")
            return {"ok": True}

    class Stall(Action):
        """Save a customer, then wait forever (until cancelled)."""

        policy = "orders.create"

        async def handle(self, ctx: Context) -> None:
            await Customer(name="stalled", email="stalled@x.io").save()
            probe.stalled.set()
            await asyncio.Event().wait()

    class Collide(Action):
        """Save a customer, then an organization whose slug is taken."""

        policy = "orders.create"

        async def handle(self, ctx: Context, name: str) -> None:
            await Customer(name=name, email=f"{name}@x.io").save()
            await Organization(name="Again", slug="a").save()

    class EmitCustomer(Action):
        """Save a customer and emit it."""

        policy = "orders.create"

        async def handle(self, ctx: Context, name: str) -> None:
            customer = Customer(name=name, email=f"{name}@x.io")
            await customer.save()
            ctx.emit("test.customer_saved", customer)

    @on("test.customer_saved")
    async def rename(customer: Any) -> None:
        try:
            async with context(actor=SYSTEM, org=customer.organization_id, label="rename"):
                customer.name = f"{customer.name}-renamed"
                await customer.save()
        except Exception as exc:
            probe.handled.append(type(exc).__name__)
            raise
        probe.handled.append("saved")

    class EmitPoolProbe(Action):
        """Emit an event whose handler opens a context of its own (or, `slow`, one that waits)."""

        policy = "orders.create"

        async def handle(self, ctx: Context, slow: bool = False) -> None:
            ctx.emit("test.slow_handler" if slow else "test.pool_probe", None)

    @on("test.pool_probe")
    async def pool_probe(_: Any) -> None:
        async with context(actor=SYSTEM, org=None, label="probe") as own:
            await own.session.connection()  # the session checks out its connection on first use
            probe.checked_out.append(get_database().engine.pool.checkedout())  # pyright: ignore[reportAttributeAccessIssue]

    @on("test.slow_handler")
    async def slow_handler(_: Any) -> None:
        probe.checked_out.append(get_database().engine.pool.checkedout())  # pyright: ignore[reportAttributeAccessIssue]
        probe.handler_waiting.set()
        await probe.handler_release.wait()

    class ReloadMyKey(Action):
        """Load the calling API key."""

        policy = "authenticated"

        async def handle(self, ctx: Context) -> None:
            assert ctx.actor.id is not None
            probe.sessions["action_session"] = ctx.session
            probe.sessions["action_key"] = await ApiKey.find_or_fail(int(ctx.actor.id))

    del WriteThenFail, WriteThenUnrenderable, RenameWithoutSave, AddWithoutSave, InnerContext, Stall, Collide, EmitCustomer, rename, EmitPoolProbe, pool_probe, slow_handler
    class ReadOnlyProbe(Action):
        """Say whether the transaction is read-only (PostgreSQL), then write if asked: refused."""

        policy = "authenticated"
        mutates = False
        path = "/test/read-only-probe"

        async def handle(self, ctx: Context, write: str = "", catch: bool = False) -> dict[str, str | None]:
            postgres = ctx.session.get_bind().dialect.name == "postgresql"
            state = (await ctx.session.execute(text("SHOW transaction_read_only"))).scalar_one() if postgres else None
            if write:
                try:
                    await ctx.session.execute(text(write))
                except ConfigurationError:
                    if not catch:
                        raise
            return {"read_only": state}

    del ReloadMyKey, ReadOnlyProbe


def _define_role_actions() -> None:
    class RenameMe(Action):
        """Rename the calling user."""

        policy = "authenticated"

        async def handle(self, ctx: Context, name: str) -> dict[str, str]:
            assert ctx.actor.id is not None
            user = await User.find_or_fail(int(ctx.actor.id))
            user.name = name
            await user.save()
            return {"name": user.name}

    class Noop(Action):
        """Answer without touching the database."""

        policy = "public"
        mutates = False

        async def handle(self, ctx: Context) -> dict[str, bool]:
            return {"ok": True}

    del RenameMe, Noop


async def _built(app: Bast) -> AsyncIterator[Bast]:
    engine = app.database.engine
    try:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.create_all)
        yield app
    finally:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.drop_all)
        await engine.dispose()
        bast_db.reset()


@pytest.fixture
def probe() -> Probe:
    return Probe()


@pytest.fixture
async def app_all(tmp_path: Path, probe: Probe) -> AsyncIterator[Bast]:
    """tests/apps/minishop.py with every feature on, plus the test actions above."""
    sys.modules.pop("tests.apps.minishop", None)
    _define_shop_actions(probe)
    settings = Settings(database_url=_url(tmp_path, "all"), app_key=SECRET)
    app = Bast(modules=["tests.apps.minishop"], features=ALL_FEATURES, settings=settings)
    async for built in _built(app):
        yield built


@pytest.fixture(params=[("database", "auth", "audit"), ("database", "auth")], ids=["audit", "no_audit"])
async def app_roles(request: pytest.FixtureRequest, tmp_path: Path, fresh_process: None) -> AsyncIterator[Bast]:
    """tests/apps/roleshop.py (no organizations) with `RenameMe`, with and without the audit log."""
    sys.modules.pop("tests.apps.roleshop", None)
    _define_role_actions()
    features: tuple[str, ...] = request.param
    app = Bast(
        modules=["tests.apps.roleshop"],
        features=list(features),
        settings=Settings(database_url=_url(tmp_path, "roles"), app_key=SECRET),
    )
    async for built in _built(app):
        yield built


@pytest.fixture
async def world(app_all: Bast) -> World:
    return await make_world()


def _client(app: Bast) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def count_request(
    app: Bast, request: Callable[[], Awaitable[httpx.Response]]
) -> tuple[httpx.Response, RequestCounts]:
    with count_request_queries(app.database.engine) as counts:
        response = await request()
    return response, counts


def checked_out(app: Bast) -> int:
    return app.database.engine.pool.checkedout()  # pyright: ignore[reportAttributeAccessIssue]


async def audit_entries(action: str) -> list[AuditEntry]:
    async with context(actor=SYSTEM, org=None):
        return await AuditEntry.where(action=action).order_by("id").get()


async def customer_names(org: int) -> set[str]:
    async with context(actor=SYSTEM, org=org):
        return {customer.name for customer in await Customer.query().get()}


def member_headers(world: World) -> dict[str, str]:
    return {**bearer(world.member), "X-Organization": str(world.org)}


# --- one checkout per request ---------------------------------------------------------------------


async def test_rest_request_uses_one_checkout(app_all: Bast, world: World) -> None:
    """Bearer token and organization header, mutating action: the caller lookup and the action in
    one transaction, then the audit entry in a second, all on one connection."""
    async with _client(app_all) as client:
        response, counts = await count_request(
            app_all,
            lambda: client.post("/api/customers", json={"name": "Ada", "email": "ada@x.io"}, headers=member_headers(world)),
        )
    assert response.status_code == 201, response.text
    assert counts.checkouts == 1 and counts.transactions == 2
    assert checked_out(app_all) == 0
    assert await customer_names(world.org) == {"Ada"}
    [entry] = await audit_entries("create_customer")
    assert (entry.outcome, entry.actor_id, entry.organization_id) == ("succeeded", str(world.member), world.org)


async def test_rest_request_uses_one_checkout_without_organizations(app_roles: Bast) -> None:
    """Features database+auth(+audit): one connection; one transaction, plus one for the audit entry."""
    audited = "audit" in app_roles.features
    user = await make_user("renamed@x.io")
    async with _client(app_roles) as client:
        response, counts = await count_request(
            app_roles, lambda: client.post("/api/rename-me", json={"name": "New"}, headers=bearer(user))
        )
    assert response.status_code == 200, response.text
    assert counts.checkouts == 1
    assert counts.transactions == (2 if audited else 1)
    assert checked_out(app_roles) == 0
    async with context(actor=SYSTEM, org=None):
        assert (await User.find_or_fail(user)).name == "New"
    if audited:
        [entry] = await audit_entries("rename_me")
        assert entry.outcome == "succeeded"


@pytest.mark.parametrize("app_roles", [("database", "auth")], indirect=True, ids=["no_audit"])
async def test_rest_request_without_audit_is_one_transaction(app_roles: Bast) -> None:
    user = await make_user("plain@x.io")
    async with _client(app_roles) as client:
        response, counts = await count_request(
            app_roles, lambda: client.post("/api/rename-me", json={"name": "Solo"}, headers=bearer(user))
        )
    assert response.status_code == 200, response.text
    assert counts.checkouts == 1 and counts.transactions == 1


async def test_action_without_sql_opens_no_transaction(app_roles: Bast) -> None:
    """The session begins with its first statement: an action that runs none opens no transaction,
    and, with no audit hook (nothing to pin a connection for), checks out no connection either."""
    audited = "audit" in app_roles.features
    async with _client(app_roles) as client:
        response, counts = await count_request(app_roles, lambda: client.post("/api/noop"))
    assert response.status_code == 200, response.text
    assert (counts.checkouts, counts.transactions, counts.statements) == (1 if audited else 0, 0, 0)
    assert checked_out(app_roles) == 0


async def test_request_session_is_pinned_only_with_an_audit_hook(app_roles: Bast) -> None:
    """With an audit hook the request session holds one connection (the audit entry follows the
    action's transaction on it); without one it takes a connection only inside a transaction."""
    audited = "audit" in app_roles.features
    state = _RequestSession()
    token = session_module._request.set(state)  # pyright: ignore[reportPrivateUsage]
    try:
        session = await state.open()
        assert (state.connection is not None) == audited
        assert checked_out(app_roles) == (1 if audited else 0)
        async with session.begin():
            await session.connection()
            assert checked_out(app_roles) == 1
        assert checked_out(app_roles) == (1 if audited else 0)
    finally:
        session_module._request.reset(token)  # pyright: ignore[reportPrivateUsage]
        await state.close()
    assert checked_out(app_roles) == 0


async def test_read_only_action_is_one_checkout_and_one_transaction(app_all: Bast, world: World) -> None:
    async with _client(app_all) as client:
        response, counts = await count_request(app_all, lambda: client.get("/api/orders", headers=member_headers(world)))
    assert response.status_code == 200, response.text
    assert counts.checkouts == 1 and counts.transactions == 1
    assert checked_out(app_all) == 0


# --- Review Focus 1: a context opened inside handle keeps its own session ------------------------


async def test_context_inside_handle_keeps_its_own_session(app_all: Bast, world: World, probe: Probe) -> None:
    async with _client(app_all) as client:
        response, counts = await count_request(
            app_all, lambda: client.post("/api/inner-context", json={"fail": True}, headers=member_headers(world))
        )
    assert response.status_code == 500
    assert probe.sessions["inner"] is not probe.sessions["action"]
    # The inner context and the nested action committed on their own; the outer action rolled back.
    assert await customer_names(world.org) == {"inner", "nested"}
    [inner_entry] = await audit_entries("inner")
    assert inner_entry.outcome == "succeeded"
    [nested_entry] = await audit_entries("create_customer")
    assert (nested_entry.outcome, nested_entry.via) == ("succeeded", "internal")
    [outer_entry] = await audit_entries("inner_context")
    assert (outer_entry.outcome, outer_entry.error) == ("failed", "RuntimeError")
    # request session + the inner context's + its audit entry's + the nested action's (+ its audit's)
    assert counts.checkouts == 5
    assert checked_out(app_all) == 0


async def test_context_inside_handle_commits_with_a_successful_action(
    app_all: Bast, world: World, probe: Probe
) -> None:
    async with _client(app_all) as client:
        response = await client.post("/api/inner-context", json={}, headers=member_headers(world))
    assert response.status_code == 200, response.text
    assert await customer_names(world.org) == {"outer", "inner", "nested"}
    [outer_entry] = await audit_entries("inner_context")
    assert outer_entry.outcome == "succeeded"
    assert checked_out(app_all) == 0


async def test_bast_context_outside_a_request_is_unchanged(app_all: Bast, world: World) -> None:
    with count_request_queries(app_all.database.engine) as counts:
        async with context(actor=SYSTEM, org=world.org, label="seed"):
            await Customer(name="Seed", email="seed@x.io").save()
    # one session for the context, one for its audit entry (step 1's numbers)
    assert (counts.checkouts, counts.transactions) == (2, 2)
    [entry] = await audit_entries("seed")
    assert entry.outcome == "succeeded"


async def test_code_level_run_action_is_unchanged(app_all: Bast, world: World) -> None:
    with count_request_queries(app_all.database.engine) as counts:
        await run_action(
            action_registry["create_customer"],
            {"name": "Code", "email": "code@x.io"},
            actor=system("script"),
            organization_id=world.org,
            via="internal",
        )
    assert (counts.checkouts, counts.transactions) == (2, 2)  # the action's session, then the audit's


# --- Review Focus 2: an action that raises after writing ------------------------------------------


async def test_failed_action_rolls_back_and_is_audited(app_all: Bast, world: World) -> None:
    async with _client(app_all) as client:
        response, counts = await count_request(
            app_all,
            lambda: client.post("/api/write-then-fail", json={"name": "Lost"}, headers=member_headers(world)),
        )
    assert response.status_code == 500
    assert response.json() == {"error": {"code": "internal_error", "message": "Internal server error", "details": None}}
    assert await customer_names(world.org) == set()
    [entry] = await audit_entries("write_then_fail")
    assert (entry.outcome, entry.error, entry.organization_id) == ("failed", "RuntimeError", world.org)
    assert counts.checkouts == 1 and counts.transactions == 2
    assert checked_out(app_all) == 0


async def test_result_is_rendered_before_the_commit(app_all: Bast, world: World) -> None:
    """The REST door writes the JSON inside the action's context, so a result it cannot write fails
    the action: rolled back and audited "failed", like any other error in it (nothing is
    committed behind a 500)."""
    async with _client(app_all) as client:
        response = await client.post("/api/write-then-unrenderable", json={"name": "Ghost"}, headers=member_headers(world))
    assert response.status_code == 500
    assert await customer_names(world.org) == set()
    [entry] = await audit_entries("write_then_unrenderable")
    assert (entry.outcome, entry.error) == ("failed", "TypeError")
    assert checked_out(app_all) == 0


async def test_unsaved_change_is_flushed_before_the_result_is_rendered(app_all: Bast, world: World) -> None:
    """A record changed without `save()` is flushed before the JSON is written: the answer shows
    the stored row, `updated_at` included (onupdate fires at the flush)."""
    async with context(actor=SYSTEM, org=world.org):
        customer = Customer(name="Old", email="old@x.io")
        await customer.save()
        before = customer.updated_at
    async with _client(app_all) as client:
        response = await client.post(
            "/api/test/rename-without-save", json={"customer_id": customer.id, "name": "New"}, headers=member_headers(world)
        )
    assert response.status_code == 200, response.text
    async with context(actor=SYSTEM, org=world.org):
        stored = await Customer.find_or_fail(customer.id)
    body = response.json()
    assert body["name"] == stored.name == "New"
    assert stored.updated_at != before
    assert body["updated_at"] == json.loads(dumps(stored))["updated_at"]


async def test_record_added_without_save_is_flushed_before_the_result_is_rendered(app_all: Bast, world: World) -> None:
    """`session.add` alone: the flush before rendering assigns the id, the organization and the
    timestamps, so the answer is the stored record and the audit entry names it."""
    async with _client(app_all) as client:
        response = await client.post("/api/test/add-without-save", json={"name": "Added"}, headers=member_headers(world))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["id"] is not None and body["organization_id"] == world.org and body["created_at"]
    async with context(actor=SYSTEM, org=world.org):
        stored = await Customer.find_or_fail(body["id"])
    assert body == json.loads(dumps(stored))
    [entry] = await audit_entries("add_without_save")
    assert (entry.outcome, entry.record_id) == ("succeeded", body["id"])


async def test_failed_render_audits_no_record(app_all: Bast, world: World) -> None:
    """A render that fails rolls the created row back, so the "failed" entry names no record."""

    def render(result: Any) -> bytes:
        raise TypeError("cannot render")

    with pytest.raises(TypeError):
        await run_action(
            action_registry["create_customer"],
            {"name": "Unrendered", "email": "unrendered@x.io"},
            actor=system("script"),
            organization_id=world.org,
            via="internal",
            render=render,
        )
    assert await customer_names(world.org) == set()
    [entry] = await audit_entries("create_customer")
    assert (entry.outcome, entry.error, entry.record_id) == ("failed", "TypeError", None)


async def test_render_runs_in_the_action_s_transaction(app_all: Bast, world: World) -> None:
    """`run_action(render=...)` renders inside the action's context, before its transaction ends,
    returns what `render` returns, and still audits the id of the record `handle` returned."""
    seen: list[tuple[str, bool]] = []

    def render(result: Any) -> str:
        ctx = current_context()
        seen.append((ctx.label, ctx.session.in_transaction()))
        return f"customer {result.id}"

    rendered = await run_action(
        action_registry["create_customer"],
        {"name": "Rendered", "email": "rendered@x.io"},
        actor=system("script"),
        organization_id=world.org,
        via="internal",
        render=render,
    )
    assert seen == [("create_customer", True)]
    [entry] = await audit_entries("create_customer")
    assert rendered == f"customer {entry.record_id}" and entry.outcome == "succeeded"


async def test_constraint_violation_rolls_back_and_is_audited(app_all: Bast, world: World) -> None:
    """A database error in the action (a unique violation on flush) rolls back the shared
    transaction (on Postgres, an aborted one), is still translated by the pipeline (R6), and the
    audit entry is written in a fresh transaction on the same connection."""
    async with _client(app_all) as client:
        response, counts = await count_request(
            app_all, lambda: client.post("/api/collide", json={"name": "Gone"}, headers=member_headers(world))
        )
    assert response.status_code == 422, response.text
    assert await customer_names(world.org) == set()
    [entry] = await audit_entries("collide")
    assert (entry.outcome, entry.error) == ("failed", "InvalidInput")
    assert counts.checkouts == 1 and counts.transactions == 2
    assert checked_out(app_all) == 0


# --- Review Focus 3: a refused caller --------------------------------------------------------------


async def test_refused_caller_is_one_checkout_and_audited(app_all: Bast, world: World) -> None:
    """A non-member: the lookup's transaction, then the "denied" entry's; no action transaction."""
    headers = {**bearer(world.outsider), "X-Organization": str(world.org)}
    async with _client(app_all) as client:
        response, counts = await count_request(
            app_all, lambda: client.post("/api/customers", json={"name": "No", "email": "no@x.io"}, headers=headers)
        )
    assert response.status_code == 403
    assert counts.checkouts == 1 and counts.transactions == 2
    assert checked_out(app_all) == 0
    [entry] = await audit_entries("create_customer")
    assert (entry.outcome, entry.error, entry.actor_id) == ("denied", "PolicyDenied", str(world.outsider))
    assert await customer_names(world.org) == set()


async def test_bad_token_is_one_checkout_and_audited(app_all: Bast, world: World) -> None:
    """A token that does not decode never reaches the database: the only checkout is the entry's."""
    headers = {"Authorization": "Bearer not-a-token", "X-Organization": str(world.org)}
    async with _client(app_all) as client:
        response, counts = await count_request(
            app_all, lambda: client.post("/api/customers", json={"name": "No", "email": "no@x.io"}, headers=headers)
        )
    assert response.status_code == 401
    assert counts.checkouts == 1 and counts.transactions == 1
    assert checked_out(app_all) == 0
    [entry] = await audit_entries("create_customer")
    assert (entry.outcome, entry.error) == ("denied", "Unauthenticated")


async def test_inactive_user_is_one_checkout_and_audited(app_all: Bast, world: World) -> None:
    headers = {**bearer(world.inactive_member), "X-Organization": str(world.org)}
    async with _client(app_all) as client:
        response, counts = await count_request(
            app_all, lambda: client.post("/api/customers", json={"name": "No", "email": "no@x.io"}, headers=headers)
        )
    assert response.status_code == 401
    assert counts.checkouts == 1 and counts.transactions == 2
    assert checked_out(app_all) == 0
    [entry] = await audit_entries("create_customer")
    assert (entry.outcome, entry.error) == ("denied", "Unauthenticated")


# --- Review Focus 4: a cancelled request ----------------------------------------------------------


async def test_cancelled_request_returns_its_connection(app_all: Bast, world: World, probe: Probe) -> None:
    async with _client(app_all) as client:
        task = asyncio.create_task(client.post("/api/stall", json={}, headers=member_headers(world)))
        await asyncio.wait_for(probe.stalled.wait(), timeout=10)
        assert checked_out(app_all) == 1  # the request session holds the request's one connection
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert checked_out(app_all) == 0
    assert await customer_names(world.org) == set()
    [entry] = await audit_entries("stall")
    assert (entry.outcome, entry.error) == ("failed", "CancelledError")
    assert checked_out(app_all) == 0


# --- Review Focus 5: invalid input after a successful caller lookup -------------------------------


async def test_invalid_input_after_caller_closes_the_session(app_all: Bast, world: World) -> None:
    async with _client(app_all) as client:
        missing, counts = await count_request(
            app_all, lambda: client.post("/api/customers", json={"name": "No email"}, headers=member_headers(world))
        )
        assert missing.status_code == 422
        assert counts.checkouts == 1 and counts.transactions == 1
        assert checked_out(app_all) == 0
        not_json, counts = await count_request(
            app_all,
            lambda: client.post("/api/customers", content=b"{not json", headers=member_headers(world)),
        )
        assert not_json.status_code == 422
        assert counts.checkouts == 1 and counts.transactions == 1
        assert checked_out(app_all) == 0
    assert await audit_entries("create_customer") == []
    assert await customer_names(world.org) == set()


# --- the request session's records do not outlive the action -------------------------------------


async def test_event_handler_can_resave_a_payload(app_all: Bast, world: World, probe: Probe) -> None:
    """The action's records are detached once it ends (as when its own session closed), so an event
    handler can save an emitted record in a context of its own."""
    async with _client(app_all) as client:
        response = await client.post("/api/emit-customer", json={"name": "Ev"}, headers=member_headers(world))
    assert response.status_code == 200, response.text
    assert probe.handled == ["saved"]
    assert await customer_names(world.org) == {"Ev-renamed"}
    [entry] = await audit_entries("rename")
    assert entry.outcome == "succeeded"
    assert checked_out(app_all) == 0


# --- the request's connection is returned before the events are dispatched ------------------------


async def test_event_handler_context_is_the_only_checkout(app_all: Bast, world: World, probe: Probe) -> None:
    """A handler that opens `bast.context()` holds its own session's connection, not the request's too."""
    async with _client(app_all) as client:
        response = await client.post("/api/emit-pool-probe", json={}, headers=member_headers(world))
    assert response.status_code == 200, response.text
    assert probe.checked_out == [1]
    assert checked_out(app_all) == 0


async def test_slow_event_handler_holds_no_connection(app_all: Bast, world: World, probe: Probe) -> None:
    async with _client(app_all) as client:
        task = asyncio.create_task(client.post("/api/emit-pool-probe", json={"slow": True}, headers=member_headers(world)))
        await asyncio.wait_for(probe.handler_waiting.wait(), timeout=10)
        assert checked_out(app_all) == 0  # the request session was released once the action was audited
        probe.handler_release.set()
        response = await asyncio.wait_for(task, timeout=10)
    assert response.status_code == 200, response.text
    assert probe.checked_out == [0]
    [entry] = await audit_entries("emit_pool_probe")
    assert entry.outcome == "succeeded"
    assert checked_out(app_all) == 0


async def test_action_does_not_reuse_the_lookups_records(app_all: Bast, world: World, probe: Probe) -> None:
    """The lookup's records leave the session when it ends: an action that loads the caller's own
    API key gets a fresh instance, on the same (shared) session."""

    class KeepKey:
        async def resolve(self, spec: Any, headers: Any, caller: Caller) -> Caller:
            if caller.actor.type == "api_key":
                assert caller.actor.id is not None
                async with lookup("auth.resolve") as ctx:
                    probe.sessions["lookup_session"] = ctx.session
                    probe.sessions["lookup_key"] = await ApiKey.where(id=int(caller.actor.id)).first()
            return caller

    hooks = get_hooks()
    hooks.callers = (*hooks.callers, KeepKey())
    async with _client(app_all) as client:
        response, counts = await count_request(
            app_all, lambda: client.post("/api/reload-my-key", json={}, headers={"X-API-Key": world.key})
        )
    assert response.status_code == 200, response.text
    assert counts.checkouts == 1
    assert probe.sessions["action_session"] is probe.sessions["lookup_session"]
    lookup_key, action_key = probe.sessions["lookup_key"], probe.sessions["action_key"]
    assert lookup_key is not None and action_key.id == lookup_key.id
    assert action_key is not lookup_key
    assert inspect(lookup_key).detached


async def test_concurrent_first_use_opens_one_connection(app_all: Bast, monkeypatch: pytest.MonkeyPatch) -> None:
    """Two tasks using the request session first at once share one connection (checking one out
    yields to the event loop, so the second must not start another)."""
    database = get_database()

    class SlowConnect:
        engine = SimpleNamespace(connect=lambda: _slow(database.engine.connect()))
        session = staticmethod(database.session)

    async def _slow(connecting: Any) -> Any:
        await asyncio.sleep(0.01)
        return await connecting

    monkeypatch.setattr(session_module, "get_database", SlowConnect)
    state = _RequestSession()
    first, second = await asyncio.gather(state.open(), state.open())
    assert first is second
    assert checked_out(app_all) == 1
    await state.close()
    assert checked_out(app_all) == 0


async def test_unflushed_change_in_a_caller_lookup_is_refused(app_all: Bast, world: World) -> None:
    """A caller step that changes a record without saving it is refused when the lookup ends (as
    its own commit refused it), not flushed later as the action's write."""

    class Toucher:
        async def resolve(self, spec: Any, headers: Any, caller: Caller) -> Caller:
            async with lookup("auth.resolve"):
                user = await User.where(id=world.member).first()
                assert user is not None
                user.name = "touched-by-lookup"
            return caller

    hooks = get_hooks()
    hooks.callers = (*hooks.callers, Toucher())
    async with _client(app_all) as client:
        response = await client.post(
            "/api/customers", json={"name": "A", "email": "a@x.io"}, headers=member_headers(world)
        )
    assert response.status_code == 500
    async with context(actor=SYSTEM, org=None):
        assert (await User.find_or_fail(world.member)).name == "Member"
    assert await customer_names(world.org) == set()
    assert checked_out(app_all) == 0


# --- ruling R1: the body is read before a connection is taken -------------------------------------


async def test_slow_body_holds_no_connection(app_all: Bast, world: World) -> None:
    headers = [(name.lower().encode(), value.encode()) for name, value in member_headers(world).items()]
    scope: dict[str, Any] = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST",
        "scheme": "http", "path": "/api/customers", "raw_path": b"/api/customers", "query_string": b"",
        "root_path": "", "headers": [*headers, (b"content-type", b"application/json")],
        "server": ("test", 80), "client": ("127.0.0.1", 1234),
    }
    chunks = [b'{"name": "Slow", ', b'"email": "slow@x.io"}']
    waiting, release, done = asyncio.Event(), asyncio.Event(), asyncio.Event()
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        if chunks:
            if len(chunks) == 1:
                waiting.set()
                await release.wait()
            return {"type": "http.request", "body": chunks.pop(0), "more_body": bool(chunks)}
        await done.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)
        if message["type"] == "http.response.body" and not message.get("more_body"):
            done.set()

    with count_request_queries(app_all.database.engine) as counts:
        task = asyncio.create_task(app_all(scope, receive, send))
        await asyncio.wait_for(waiting.wait(), timeout=10)
        await asyncio.sleep(0.05)
        assert counts.checkouts == 0 and checked_out(app_all) == 0
        release.set()
        await asyncio.wait_for(task, timeout=10)
    assert sent[0]["status"] == 201
    assert counts.checkouts == 1
    assert checked_out(app_all) == 0
    assert await customer_names(world.org) == {"Slow"}


async def test_bad_token_with_invalid_body_is_still_401(app_all: Bast, world: World) -> None:
    headers = {"Authorization": "Bearer not-a-token", "X-Organization": str(world.org)}
    async with _client(app_all) as client:
        not_json = await client.post("/api/customers", content=b"{not json", headers=headers)
        invalid = await client.post("/api/customers", json={"name": 1}, headers=headers)
        outsider = await client.post(
            "/api/customers", content=b"{not json", headers={**bearer(world.outsider), "X-Organization": str(world.org)}
        )
    assert (not_json.status_code, invalid.status_code, outsider.status_code) == (401, 401, 403)
    assert checked_out(app_all) == 0


# --- GraphQL is unchanged ---------------------------------------------------------------------------


async def test_graphql_and_bast_context_unchanged(app_all: Bast, world: World) -> None:
    """GraphQL keeps one session per root field (root fields run concurrently): step 1's counts."""
    async with _client(app_all) as client:
        with count_request_queries(app_all.database.engine) as counts:
            response = await client.post(
                "/graphql",
                json={"query": 'mutation { createCustomer(name: "G", email: "g@x.io") { name } }'},
                headers=member_headers(world),
            )
        assert response.status_code == 200, response.text
        assert "errors" not in response.json(), response.text
        # the caller lookup, the action, the audit entry: one session each
        assert (counts.checkouts, counts.transactions) == (3, 3)
        with count_request_queries(app_all.database.engine) as counts:
            response = await client.post("/graphql", json={"query": "{ countOrders }"}, headers=member_headers(world))
        assert response.status_code == 200, response.text
        assert (counts.checkouts, counts.transactions) == (2, 2)
    assert checked_out(app_all) == 0
    with count_request_queries(app_all.database.engine) as counts:
        async with context(actor=SYSTEM, org=world.org):
            await Customer.query().count()
    assert (counts.checkouts, counts.transactions) == (1, 1)


# --- a read-only action's transaction (17tnw2bpq0n) ----------------------------------------------

POSTGRES = os.environ.get("TEST_DATABASE_URL", "").startswith("postgresql")


async def test_a_read_only_rest_action_runs_read_only_with_no_extra_statement(app_all: Bast, world: World) -> None:
    """The caller lookup's transaction begins read-only already: no `SET TRANSACTION` is sent."""
    sent: list[str] = []

    def record(conn: Any, cursor: Any, statement: str, *_: Any) -> None:
        sent.append(statement)

    engine = app_all.database.engine.sync_engine
    event.listen(engine, "before_cursor_execute", record)
    try:
        async with _client(app_all) as client:
            response = await client.post("/api/test/read-only-probe", json={}, headers=member_headers(world))
    finally:
        event.remove(engine, "before_cursor_execute", record)
    assert response.status_code == 200, response.text
    assert response.json() == {"read_only": "on" if POSTGRES else None}
    assert not [statement for statement in sent if "SET TRANSACTION" in statement.upper()]


@pytest.mark.parametrize(
    "write",
    [
        "WITH x AS (SELECT 1) INSERT INTO organizations (name, slug) SELECT 'X', 'x' FROM x",
        *(["SELECT nextval(pg_get_serial_sequence('organizations', 'id'))"] if POSTGRES else []),
    ],
)
async def test_a_read_only_rest_action_that_writes_is_refused_and_audited(app_all: Bast, world: World, write: str) -> None:
    """Refused by Bast or by the database alike; the audit entry after it is written on the same
    (pinned) connection, which is read-write again."""
    async with _client(app_all) as client:
        response = await client.post("/api/test/read-only-probe", json={"write": write}, headers=member_headers(world))
        assert response.status_code == 500, response.text
        after = await client.post("/api/customers", json={"name": "Ada", "email": "ada@x.io"}, headers=member_headers(world))
    assert after.status_code == 201, after.text
    [entry] = await audit_entries("read_only_probe")
    assert (entry.outcome, entry.error) == ("failed", "ConfigurationError")


async def test_a_read_only_action_that_catches_its_refused_write_is_still_audited(app_all: Bast, world: World) -> None:
    """The attempt is recorded even when the action swallows the refusal and answers normally."""
    write = "WITH x AS (SELECT 1) INSERT INTO organizations (name, slug) SELECT 'X', 'x' FROM x"
    async with _client(app_all) as client:
        response = await client.post(
            "/api/test/read-only-probe", json={"write": write, "catch": True}, headers=member_headers(world)
        )
    assert response.status_code == 200, response.text
    [entry] = await audit_entries("read_only_probe")
    assert (entry.outcome, entry.error) == ("failed", "ConfigurationError")
