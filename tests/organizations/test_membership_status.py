"""Membership status and the membership check (`Bast(membership_check=...)`): a suspended member, and one the
app's check refuses, get exactly the answer a non-member gets, on every door, through the organization header
and an organization argument.

The app is tests/apps/org_argument_app.py: `list_notes` and `add_note` take the organization from their
`organization_id` input; `header_notes` reads the organization header. Ada owns A. Bo is a member of A, and
is suspended there in most tests. Cy owns C, which Bo is not a member of: Bo in C is the non-member whose
answer a suspended Bo in A must match.
"""

import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import pytest

from bast import Bast, Settings
from bast._context import context, system
from bast.audit import AuditEntry
from bast.auth import issue_access_token
from bast.errors import ConfigurationError
from bast.mcp import actions as _mcp_actions  # noqa: F401  # registers the token model and actions once, outside any snapshot
from bast.testing import TestClient
from bast.testing.result import Result, Via
from tests.support.caller_counts import count_caller_queries

APP: Final = "tests.apps.org_argument_app"
FEATURES: Final = ("database", "auth", "organizations", "audit", "mcp", "realtime")
DOORS: Final[tuple[Via, ...]] = ("rest", "graphql", "tool", "websocket", "internal")
NOT_FOUND: Final = ("organization_not_found", "Organization not found", None)
FORBIDDEN: Final = ("forbidden", "You are not a member of this organization", None)

Check = Callable[[int, int, str], Awaitable[bool]]


@asynccontextmanager
async def _built(tmp_path: Path, settings: Settings, **options: Any) -> AsyncIterator[TestClient]:
    """The app built with `options` (`membership_check=...`), its tables created, dropped after."""
    from bast.database import engine as bast_db
    from bast.testing.database import create_tables, drop_tables, test_database_url

    sys.modules.pop(APP, None)
    built = Bast(
        modules=[APP],
        features=FEATURES,
        settings=settings.model_copy(update={"database_url": test_database_url(tmp_path)}),
        **options,
    )
    engine = built.database.engine
    try:
        await create_tables(engine)
        async with TestClient(built) as client:
            yield client
    finally:
        try:
            await drop_tables(engine)
        finally:
            await engine.dispose()
            bast_db.reset()


@pytest.fixture
async def client(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[TestClient]:
    async with _built(tmp_path, settings) as built:
        yield built


@pytest.fixture
async def hiding_client(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[TestClient]:
    async with _built(tmp_path, settings.model_copy(update={"organization_refusal": "not_found"})) as built:
        yield built


@dataclass
class World:
    a: int
    c: int
    ada: Any
    bo: Any
    cy: Any


async def _world(client: TestClient) -> World:
    a = await client.orgs.create("A")
    c = await client.orgs.create("C")
    ada = await client.users.create(email="ada@example.test", org=a, role="owner")
    bo = await client.users.create(email="bo@example.test", org=a, role="member")
    cy = await client.users.create(email="cy@example.test", org=c, role="owner")
    return World(a.id, c.id, ada, bo, cy)


@pytest.fixture
async def world(client: TestClient) -> World:
    return await _world(client)


async def _set_status(user_id: int, org_id: int, status: str) -> None:
    from bast.organizations import Membership

    async with context(actor=system("test"), org=None):
        membership = await Membership.where(user_id=user_id, organization_id=org_id).first()
        assert membership is not None
        membership.status = status
        await membership.save()


async def _suspend(world: World) -> None:
    await _set_status(world.bo.id, world.a, "suspended")


def bearer(client: TestClient, user: Any, **extra: str) -> TestClient:
    return client.with_headers({"Authorization": f"Bearer {issue_access_token(user.id)}", **extra})


def refusal(result: Result) -> tuple[str | None, str | None, Any]:
    assert result.error is not None, result
    return result.error, result.message, result.details


# --- the status ---------------------------------------------------------------------------------------------


async def test_a_membership_is_active_by_default(client: TestClient, world: World) -> None:
    from bast.organizations import Membership, MembershipStatus

    async with context(actor=system("test"), org=None):
        membership = await Membership.where(user_id=world.bo.id).first()
    assert membership is not None
    assert membership.status == MembershipStatus.ACTIVE == "active"
    assert MembershipStatus.SUSPENDED == "suspended"


def test_the_status_column_has_a_database_default_so_a_migration_can_add_it_to_rows() -> None:
    from bast.organizations import Membership

    column = Membership.__table__.c.status
    assert not column.nullable
    assert column.server_default is not None
    assert str(column.server_default.arg) == "active"


def test_a_migration_adds_the_status_to_existing_memberships_as_active() -> None:
    """Autogenerate against a database from before the column writes it with its default, and running that on a
    table with rows makes every membership active (a NOT NULL column without a default would fail there)."""
    import sqlalchemy as sa
    from alembic.autogenerate import produce_migrations, render_python_code
    from alembic.migration import MigrationContext
    from alembic.operations import Operations, ops

    from bast.models import registry
    from bast.models.migrate import compare_type, render_item
    from tests.conftest import ALL_FEATURES

    registry.configure(features=frozenset(ALL_FEATURES))
    memberships = registry.metadata.tables["memberships"]
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        registry.metadata.create_all(conn)
        conn.execute(sa.text("ALTER TABLE memberships DROP COLUMN status"))  # the table as it was before
        tables = registry.metadata.tables
        conn.execute(tables["organizations"].insert().values(name="A", slug="a"))
        conn.execute(tables["users"].insert().values(email="a@x.io", password_hash="x", name="A"))
        conn.execute(sa.text("INSERT INTO memberships (user_id, organization_id, role) VALUES (1, 1, 'member')"))
        context = MigrationContext.configure(
            conn, opts={"render_item": render_item, "compare_type": compare_type, "target_metadata": registry.metadata}
        )
        upgrade = produce_migrations(context, registry.metadata).upgrade_ops
        assert upgrade is not None
        [added] = [
            op for op in upgrade.ops
            if isinstance(op, ops.ModifyTableOps) and op.table_name == "memberships"
            for op in op.ops if isinstance(op, ops.AddColumnOp)
        ]
        code = render_python_code(ops.UpgradeOps(ops=[added]), render_item=render_item, migration_context=context)
        assert "server_default='active'" in code and "nullable=False" in code
        Operations(context).add_column("memberships", added.column)
        rows = conn.execute(sa.select(memberships.c.status)).scalars().all()
    assert rows == ["active"]


async def test_an_active_member_still_acts(client: TestClient, world: World) -> None:
    result = await bearer(client, world.bo).call("list_notes", {"organization_id": world.a})

    assert result.ok() == {"organization_id": world.a, "roles": ["member"], "notes": []}


# --- a suspended member: the non-member's answer, on every door ---------------------------------------------


@pytest.mark.parametrize("via", DOORS)
async def test_a_suspended_member_gets_the_non_members_not_found_through_the_argument(
    client: TestClient, world: World, via: Via
) -> None:
    await _suspend(world)
    bo = bearer(client, world.bo)

    suspended = await bo.call("list_notes", {"organization_id": world.a}, via=via)
    not_member = await bo.call("list_notes", {"organization_id": world.c}, via=via)

    assert refusal(suspended) == refusal(not_member) == NOT_FOUND
    assert suspended.status == not_member.status


@pytest.mark.parametrize("via", DOORS)
async def test_a_suspended_member_gets_the_non_members_403_through_the_header(
    client: TestClient, world: World, via: Via
) -> None:
    await _suspend(world)

    suspended = await bearer(client, world.bo, **{"X-Organization": str(world.a)}).call("header_notes", via=via)
    not_member = await bearer(client, world.bo, **{"X-Organization": str(world.c)}).call("header_notes", via=via)

    assert refusal(suspended) == refusal(not_member) == FORBIDDEN
    assert suspended.status == not_member.status


@pytest.mark.parametrize("via", DOORS)
async def test_with_not_found_refusals_the_header_answers_a_suspended_member_not_found(
    hiding_client: TestClient, via: Via
) -> None:
    world = await _world(hiding_client)
    await _suspend(world)

    suspended = await bearer(hiding_client, world.bo, **{"X-Organization": str(world.a)}).call("header_notes", via=via)
    not_member = await bearer(hiding_client, world.bo, **{"X-Organization": str(world.c)}).call("header_notes", via=via)

    assert refusal(suspended) == refusal(not_member) == NOT_FOUND


@pytest.mark.parametrize(("path", "header"), [("/api/list-notes", False), ("/api/header-notes", True)])
async def test_the_rest_responses_are_byte_for_byte_the_same(client: TestClient, world: World, path: str, header: bool) -> None:
    await _suspend(world)

    async def post(org: int) -> Any:
        extra = {"X-Organization": str(org)} if header else {}
        body = {} if header else {"organization_id": org}
        return await bearer(client, world.bo, **extra).rest.post(path, json=body)

    suspended, not_member = await post(world.a), await post(world.c)

    assert suspended.status_code == not_member.status_code
    assert suspended.content == not_member.content


async def test_the_graphql_answers_are_the_same(client: TestClient, world: World) -> None:
    await _suspend(world)
    document = "query($org: Int!) { listNotes(organizationId: $org) }"
    bo = bearer(client, world.bo)

    suspended = await bo.graphql(document, {"org": world.a})
    not_member = await bo.graphql(document, {"org": world.c})

    assert suspended == not_member
    assert suspended["errors"][0]["extensions"]["code"] == "organization_not_found"


async def test_a_suspended_member_costs_the_same_queries_as_a_non_member(client: TestClient, world: World) -> None:
    await _suspend(world)
    bo = bearer(client, world.bo)
    engine = client.app.database.engine
    with count_caller_queries(engine) as suspended:
        await bo.call("list_notes", {"organization_id": world.a})
    with count_caller_queries(engine) as not_member:
        await bo.call("list_notes", {"organization_id": world.c})

    assert suspended.caller_statements == not_member.caller_statements == 1


async def _entries(action: str) -> list[AuditEntry]:
    async with context(actor=system("test"), org=None):
        return await AuditEntry.where(action=action).order_by("id").get()


def _audited(entry: AuditEntry) -> tuple[Any, ...]:
    return (entry.outcome, entry.error, entry.organization_id, entry.actor_id, entry.via)


async def test_a_suspended_members_refusal_is_audited_as_a_non_members(client: TestClient, world: World) -> None:
    await _suspend(world)
    bo = bearer(client, world.bo)
    await bo.call("add_note", {"organization_id": world.a, "text": "x"})
    await bo.call("add_note", {"organization_id": world.c, "text": "x"})

    suspended, not_member = await _entries("add_note")
    assert _audited(suspended) == _audited(not_member) == ("denied", "PolicyDenied", None, str(world.bo.id), "rest")
    assert suspended.inputs == {"claimed_organization": str(world.a)}
    assert not_member.inputs == {"claimed_organization": str(world.c)}


async def test_a_reinstated_member_acts_again(client: TestClient, world: World) -> None:
    await _suspend(world)
    await _set_status(world.bo.id, world.a, "active")

    result = await bearer(client, world.bo).call("list_notes", {"organization_id": world.a})

    assert result.ok()["organization_id"] == world.a


@pytest.mark.parametrize("via", ["rest", "graphql", "websocket"])  # not a tool, as removing a member is not
async def test_suspending_and_reinstating_through_each_door(client: TestClient, world: World, via: Via) -> None:
    owner = client.as_user(world.ada, world.a)
    bo = bearer(client, world.bo)

    suspended = await owner.call("suspend_member", {"user_id": world.bo.id}, via=via)
    refused = await bo.call("list_notes", {"organization_id": world.a}, via=via)
    reinstated = await owner.call("reinstate_member", {"user_id": world.bo.id}, via=via)
    back = await bo.call("list_notes", {"organization_id": world.a}, via=via)

    assert suspended.ok() == {"ok": True, "user_id": world.bo.id, "status": "suspended"}
    assert refusal(refused) == NOT_FOUND
    assert reinstated.ok()["status"] == "active"
    assert back.ok()["organization_id"] == world.a


@pytest.mark.parametrize("status", ["invited", "Active", ""])
async def test_any_status_but_active_is_refused(client: TestClient, world: World, status: str) -> None:
    await _set_status(world.bo.id, world.a, status)

    result = await bearer(client, world.bo).call("list_notes", {"organization_id": world.a})

    assert refusal(result) == NOT_FOUND


async def test_an_api_key_is_not_a_membership_and_is_untouched(client: TestClient, world: World) -> None:
    await _set_status(world.ada.id, world.a, "suspended")  # the owner who would make a key: keys are the org's
    key = await client.api_keys.create(org=world.a, role="agent")

    result = await client.as_api_key(key).call("list_notes", {"organization_id": world.a})

    assert result.ok()["organization_id"] == world.a


# --- personal MCP tokens --------------------------------------------------------------------------------------


async def _token(client: TestClient, user: Any, org: int) -> str:
    created = await client.as_user(user, org).call("create_mcp_token", {"name": "laptop"})
    return created.ok()["token"]


async def test_a_suspended_members_personal_token_is_refused_until_reinstated(client: TestClient, world: World) -> None:
    token = await _token(client, world.bo, world.a)
    view = client.with_headers({"Authorization": f"Bearer {token}"})
    await _suspend(world)

    suspended = await view.call("list_notes", {"organization_id": world.a}, via="tool")
    header = await client.with_headers({"Authorization": f"Bearer {token}", "X-Organization": str(world.a)}).call(
        "header_notes", via="tool"
    )
    await _set_status(world.bo.id, world.a, "active")
    reinstated = await view.call("list_notes", {"organization_id": world.a}, via="tool")

    assert refusal(suspended) == NOT_FOUND
    assert refusal(header) == FORBIDDEN
    assert reinstated.ok()["organization_id"] == world.a


# --- custom MCP caller steps: REST's organization rules apply the status too ---------------------------------


class _HeaderIdentity:
    """A custom MCP caller step that trusts `X-Test-User` and claims the organization header's organization."""

    async def resolve(self, spec: Any, headers: Any, caller: Any) -> Any:
        from bast._context import Actor
        from bast.hooks import Caller

        user = headers.get("x-test-user")
        if user is None:
            return caller
        org = headers.get("x-organization")
        return Caller(Actor(type="user", id=user), None if org is None else int(org))


async def test_with_custom_mcp_steps_a_suspended_member_is_the_non_members_not_found(
    tmp_path: Path, settings: Settings, fresh_process: None
) -> None:
    async with _built(tmp_path, settings, mcp_caller_steps=[_HeaderIdentity()]) as client:
        world = await _world(client)
        await _suspend(world)
        view = client.with_headers({"X-Test-User": str(world.bo.id)})

        suspended = await view.call("list_notes", {"organization_id": world.a}, via="tool")
        not_member = await view.call("list_notes", {"organization_id": world.c}, via="tool")

    assert refusal(suspended) == refusal(not_member) == NOT_FOUND


# --- jobs: a stored actor ----------------------------------------------------------------------------------


async def test_a_queued_job_of_a_suspended_member_is_refused_as_a_non_members(client: TestClient, world: World) -> None:
    from bast.hooks import CallerDenied
    from bast.organizations.request import resolve_stored_member

    await _suspend(world)

    with pytest.raises(CallerDenied) as suspended:
        await resolve_stored_member(world.bo.id, world.a)
    with pytest.raises(CallerDenied) as not_member:
        await resolve_stored_member(world.bo.id, world.c)

    assert str(suspended.value) == str(not_member.value)
    assert (await resolve_stored_member(world.ada.id, world.a)).roles == frozenset({"owner"})


# --- the membership check -------------------------------------------------------------------------------------


class Recorder:
    """A membership check refusing the users in `refused`, recording every call."""

    def __init__(self, refused: set[int] | None = None, answer: Any = None) -> None:
        self.refused = refused or set()
        self.answer = answer
        self.calls: list[tuple[int, int, str]] = []

    async def __call__(self, user_id: int, organization_id: int, role: str) -> Any:
        self.calls.append((user_id, organization_id, role))
        if self.answer is not None:
            return self.answer
        return user_id not in self.refused


@pytest.fixture
def recorder() -> Recorder:
    return Recorder()


@pytest.fixture
async def checked(tmp_path: Path, settings: Settings, fresh_process: None, recorder: Recorder) -> AsyncIterator[TestClient]:
    async with _built(tmp_path, settings, membership_check=recorder) as built:
        yield built


@pytest.mark.parametrize("via", DOORS)
async def test_a_member_the_check_refuses_gets_the_non_members_answer(
    checked: TestClient, recorder: Recorder, via: Via
) -> None:
    world = await _world(checked)
    recorder.refused.add(world.bo.id)
    bo = bearer(checked, world.bo)

    refused = await bo.call("list_notes", {"organization_id": world.a}, via=via)
    not_member = await bo.call("list_notes", {"organization_id": world.c}, via=via)
    header = await bearer(checked, world.bo, **{"X-Organization": str(world.a)}).call("header_notes", via=via)

    assert refusal(refused) == refusal(not_member) == NOT_FOUND
    assert refusal(header) == FORBIDDEN


async def test_the_check_is_given_the_user_the_organization_and_the_role(checked: TestClient, recorder: Recorder) -> None:
    world = await _world(checked)
    recorder.calls.clear()

    result = await bearer(checked, world.bo).call("list_notes", {"organization_id": world.a})

    assert result.ok()["roles"] == ["member"]
    assert recorder.calls == [(world.bo.id, world.a, "member")]


async def test_the_check_is_not_asked_about_a_non_member_or_a_suspended_member(
    checked: TestClient, recorder: Recorder
) -> None:
    world = await _world(checked)
    await _suspend(world)
    recorder.calls.clear()
    bo = bearer(checked, world.bo)

    await bo.call("list_notes", {"organization_id": world.a})
    await bo.call("list_notes", {"organization_id": world.c})

    assert recorder.calls == []


@pytest.mark.parametrize("answer", [1, "yes", object()])
async def test_only_true_lets_a_member_act(
    tmp_path: Path, settings: Settings, fresh_process: None, answer: Any
) -> None:
    async with _built(tmp_path, settings, membership_check=Recorder(answer=answer)) as client:
        world = await _world(client)
        result = await bearer(client, world.bo).call("list_notes", {"organization_id": world.a})

    assert refusal(result) == NOT_FOUND


async def test_a_check_that_raises_is_an_error_never_a_pass(tmp_path: Path, settings: Settings, fresh_process: None) -> None:
    async def broken(user_id: int, organization_id: int, role: str) -> bool:
        raise RuntimeError("the check's own store is down")

    async with _built(tmp_path, settings, membership_check=broken) as client:
        world = await _world(client)
        response = await bearer(client, world.bo).rest.post("/api/list-notes", json={"organization_id": world.a})

    assert response.status_code == 500
    assert response.json()["error"]["code"] == "internal_error"


async def test_the_check_refuses_a_personal_token_and_a_queued_job(checked: TestClient, recorder: Recorder) -> None:
    from bast.hooks import CallerDenied
    from bast.organizations.request import resolve_stored_member

    world = await _world(checked)
    token = await _token(checked, world.bo, world.a)
    recorder.refused.add(world.bo.id)

    tool = await checked.with_headers({"Authorization": f"Bearer {token}"}).call(
        "list_notes", {"organization_id": world.a}, via="tool"
    )
    with pytest.raises(CallerDenied):
        await resolve_stored_member(world.bo.id, world.a)

    assert refusal(tool) == NOT_FOUND


async def test_the_check_can_read_models(tmp_path: Path, settings: Settings, fresh_process: None) -> None:
    from bast.organizations import Organization

    async def only_in_a(user_id: int, organization_id: int, role: str) -> bool:
        organization = await Organization.find(organization_id)
        return organization is not None and organization.name == "A"

    async with _built(tmp_path, settings, membership_check=only_in_a) as client:
        world = await _world(client)
        in_a = await bearer(client, world.ada).call("list_notes", {"organization_id": world.a})
        in_c = await bearer(client, world.cy).call("list_notes", {"organization_id": world.c})

    assert in_a.ok()["organization_id"] == world.a
    assert refusal(in_c) == NOT_FOUND


def test_the_check_needs_the_organizations_feature(settings: Settings) -> None:
    async def check(user_id: int, organization_id: int, role: str) -> bool:
        return True

    with pytest.raises(ConfigurationError, match="membership_check needs the 'organizations' feature"):
        Bast(features=("database", "auth"), settings=settings, membership_check=check)


def test_the_check_must_be_async(settings: Settings) -> None:
    def check(user_id: int, organization_id: int, role: str) -> bool:
        return True

    with pytest.raises(ConfigurationError, match="membership_check must be an async function"):
        Bast(features=("database", "auth", "organizations"), settings=settings, membership_check=check)  # type: ignore[arg-type]


async def test_a_member_the_check_refuses_is_audited_and_costs_queries_as_a_non_member(
    checked: TestClient, recorder: Recorder
) -> None:
    world = await _world(checked)
    recorder.refused.add(world.bo.id)
    bo = bearer(checked, world.bo)
    engine = checked.app.database.engine
    with count_caller_queries(engine) as refused:
        await bo.call("add_note", {"organization_id": world.a, "text": "x"})
    with count_caller_queries(engine) as not_member:
        await bo.call("add_note", {"organization_id": world.c, "text": "x"})

    first, second = await _entries("add_note")
    assert _audited(first) == _audited(second) == ("denied", "PolicyDenied", None, str(world.bo.id), "rest")
    assert refused.caller_statements == not_member.caller_statements == 1  # the check adds no round trip of Bast's


async def test_a_check_that_starts_refusing_closes_an_open_connection_at_the_next_re_check(
    tmp_path: Path, settings: Settings, fresh_process: None
) -> None:
    from bast.realtime import CloseCode

    recorder = Recorder()
    rechecking = settings.model_copy(update={"realtime_recheck_interval": 0.2})
    async with _built(tmp_path, rechecking, membership_check=recorder) as client:
        world = await _world(client)
        async with client.as_user(world.bo, world.a).websocket() as ws:
            recorder.refused.add(world.bo.id)
            assert await ws.closed(timeout=3) == CloseCode.REMOVED


async def test_emitting_member_suspended_closes_a_connection_the_check_now_refuses_at_once(
    tmp_path: Path, settings: Settings, fresh_process: None
) -> None:
    from bast import Action, Context
    from bast.realtime import CloseCode

    recorder = Recorder()
    quiet = settings.model_copy(update={"realtime_recheck_interval": 3600})
    async with _built(tmp_path, quiet, membership_check=recorder) as client:
        world = await _world(client)

        class LockMember(Action):
            """Lock a member by the app's own rule, and say so."""

            policy = "authenticated"

            async def handle(self, ctx: Context, user_id: int) -> None:
                recorder.refused.add(user_id)
                ctx.emit("member.suspended", {"organization_id": ctx.organization_id, "user_id": user_id, "role": "member"})

        from bast.actions import registry
        from bast.pipeline import run_action

        async with client.as_user(world.bo, world.a).websocket() as ws:
            await run_action(registry["lock_member"], {"user_id": world.bo.id}, actor=system("t"), organization_id=world.a, via="internal")
            assert await ws.closed(timeout=3) == CloseCode.REMOVED


async def test_with_a_check_a_personal_token_still_costs_one_query(checked: TestClient) -> None:
    world = await _world(checked)
    token = await _token(checked, world.bo, world.a)
    view = checked.with_headers({"Authorization": f"Bearer {token}"})
    with count_caller_queries(checked.app.database.engine) as counted:
        result = await view.call("list_notes", {"organization_id": world.a}, via="tool")

    assert result.ok()["organization_id"] == world.a
    assert counted.caller_statements == 1
