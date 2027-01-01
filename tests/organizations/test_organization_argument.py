"""The organization taken from an action argument (`Action.organization_argument`), on every door.

The app is tests/apps/org_argument_app.py: `add_note` and `list_notes` take the organization from their
`organization_id` input; `header_notes` still reads the organization header. Ada owns A and is a member of
B; Cy owns C, which Ada is not a member of.
"""

import sys
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import pytest

from bast import Action, Bast, Context, Settings
from bast._context import context, system
from bast.audit import AuditEntry
from bast.auth import issue_access_token
from bast.errors import ConfigurationError
from bast.mcp import actions as _mcp_actions  # noqa: F401  # registers the token model and actions once, outside any snapshot
from bast.pipeline import run_action
from bast.testing import TestClient
from bast.testing.result import Result, Via
from tests.support.caller_counts import count_caller_queries
from tests.testing.conftest import built_app

APP: Final = "tests.apps.org_argument_app"
FEATURES: Final = ("database", "auth", "organizations", "audit", "mcp", "realtime")
DOORS: Final[tuple[Via, ...]] = ("rest", "graphql", "tool", "websocket", "internal")
UNKNOWN: Final = 987_654_321
NOT_FOUND: Final = ("organization_not_found", "Organization not found", None)


@pytest.fixture
async def app(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[Bast]:
    async with built_app(APP, FEATURES, tmp_path, settings) as built:
        yield built


@pytest.fixture
async def client(app: Bast) -> AsyncIterator[TestClient]:
    async with TestClient(app) as c:
        yield c


@dataclass
class World:
    a: int
    b: int
    c: int
    ada: Any
    cy: Any


@pytest.fixture
async def world(client: TestClient) -> World:
    a = await client.orgs.create("A")
    b = await client.orgs.create("B")
    c = await client.orgs.create("C")
    ada = await client.users.create(email="ada@example.test", org=a, role="owner")
    await _join(ada.id, b.id, "member")
    cy = await client.users.create(email="cy@example.test", org=c, role="owner")
    return World(a.id, b.id, c.id, ada, cy)


async def _join(user_id: int, org_id: int, role: str) -> None:
    from bast.organizations import Membership

    async with context(actor=system("test"), org=None):
        await Membership(user_id=user_id, organization_id=org_id, role=role).save()


def bearer(client: TestClient, user: Any, **extra: str) -> TestClient:
    """A view sending only `user`'s access token (and `extra` headers): no organization header."""
    return client.with_headers({"Authorization": f"Bearer {issue_access_token(user.id)}", **extra})


def refusal(result: Result) -> tuple[str | None, str | None, Any]:
    assert result.error is not None, result
    return result.error, result.message, result.details


# --- the argument selects the organization ----------------------------------------------------------------


@pytest.mark.parametrize("via", DOORS)
async def test_the_argument_selects_the_organization_with_no_header(client: TestClient, world: World, via: Via) -> None:
    result = await bearer(client, world.ada).call("list_notes", {"organization_id": world.b}, via=via)

    assert result.ok() == {"organization_id": world.b, "roles": ["member"], "notes": []}


@pytest.mark.parametrize("via", DOORS)
async def test_rows_written_through_the_argument_belong_to_that_organization(
    client: TestClient, world: World, via: Via
) -> None:
    ada = bearer(client, world.ada)
    added = await ada.call("add_note", {"organization_id": world.a, "text": "in A"}, via=via)
    assert added.ok()["text"] == "in A"

    in_a = await ada.call("list_notes", {"organization_id": world.a}, via=via)
    in_b = await ada.call("list_notes", {"organization_id": world.b}, via=via)

    assert in_a.ok()["notes"] == ["in A"]
    assert in_b.ok()["notes"] == []  # tenancy: B never sees A's row
    header_b = await client.as_user(world.ada, world.b).call("header_notes", via=via)
    assert header_b.ok()["notes"] == []


# --- one answer for "not yours" ----------------------------------------------------------------------------


@pytest.mark.parametrize("via", DOORS)
@pytest.mark.parametrize("action", ["list_notes", "add_note"])
async def test_a_non_member_and_an_unknown_organization_get_the_same_not_found(
    client: TestClient, world: World, via: Via, action: str
) -> None:
    ada = bearer(client, world.ada)
    extra = {"text": "x"} if action == "add_note" else {}

    not_member = await ada.call(action, {"organization_id": world.c, **extra}, via=via)
    unknown = await ada.call(action, {"organization_id": UNKNOWN, **extra}, via=via)

    assert refusal(not_member) == refusal(unknown) == NOT_FOUND
    assert not_member.status == unknown.status


async def test_the_rest_answer_is_404_for_both(client: TestClient, world: World) -> None:
    rest = bearer(client, world.ada).rest
    not_member = await rest.post("/api/list-notes", json={"organization_id": world.c})
    unknown = await rest.post("/api/list-notes", json={"organization_id": UNKNOWN})

    assert not_member.status_code == unknown.status_code == 404
    assert not_member.json() == unknown.json() == {"error": {"code": "organization_not_found", "message": "Organization not found", "details": None}}


async def test_a_non_member_and_an_unknown_organization_cost_the_same_queries(
    app: Bast, client: TestClient, world: World
) -> None:
    ada = bearer(client, world.ada)
    with count_caller_queries(app.database.engine) as not_member:
        await ada.call("list_notes", {"organization_id": world.c})
    with count_caller_queries(app.database.engine) as unknown:
        await ada.call("list_notes", {"organization_id": UNKNOWN})

    assert not_member.caller_statements == unknown.caller_statements == 1


@pytest.mark.parametrize("via", ["rest", "tool", "websocket"])
async def test_an_api_key_of_another_organization_is_not_found(client: TestClient, world: World, via: Via) -> None:
    key = await client.api_keys.create(org=world.a, role="agent")
    view = client.as_api_key(key)

    own = await view.call("list_notes", {"organization_id": world.a}, via=via)
    other = await view.call("list_notes", {"organization_id": world.c}, via=via)

    assert own.ok()["organization_id"] == world.a
    assert refusal(other) == NOT_FOUND


# --- the argument and the header ---------------------------------------------------------------------------


@pytest.mark.parametrize("via", DOORS)
async def test_a_header_naming_the_same_organization_is_accepted(client: TestClient, world: World, via: Via) -> None:
    view = bearer(client, world.ada, **{"X-Organization": str(world.b)})

    result = await view.call("list_notes", {"organization_id": world.b}, via=via)

    assert result.ok()["organization_id"] == world.b


@pytest.mark.parametrize("via", DOORS)
async def test_a_header_naming_another_organization_is_refused(client: TestClient, world: World, via: Via) -> None:
    view = bearer(client, world.ada, **{"X-Organization": str(world.a)})

    result = await view.call("list_notes", {"organization_id": world.b}, via=via)

    assert refusal(result) == (
        "validation_error",
        "X-Organization and organization_id name different organizations",
        {"organization_id": [{"code": "organization_mismatch", "message": "Must be the organization X-Organization names"}]},
    )


@pytest.mark.parametrize("via", ["rest", "tool", "websocket", "internal"])
@pytest.mark.parametrize("value", ["abc", "", True, -1, "1" * 19, None])
async def test_a_value_that_is_not_an_organization_id_is_invalid(
    client: TestClient, world: World, via: Via, value: Any
) -> None:
    result = await bearer(client, world.ada).call("list_notes", {"organization_id": value}, via=via)

    assert refusal(result) == (
        "validation_error",
        "organization_id must be an organization id",
        {"organization_id": [{"code": "not_an_organization_id", "message": "Must be an organization id"}]},
    )


@pytest.mark.parametrize("via", ["rest", "tool", "websocket", "internal"])
async def test_a_missing_argument_is_invalid(client: TestClient, world: World, via: Via) -> None:
    result = await bearer(client, world.ada).call("list_notes", {}, via=via)

    assert refusal(result)[0] == "validation_error"
    assert refusal(result)[2] == {"organization_id": [{"code": "not_an_organization_id", "message": "Must be an organization id"}]}


async def test_a_digit_string_is_taken_as_the_id_on_rest(client: TestClient, world: World) -> None:
    response = await bearer(client, world.ada).rest.post("/api/list-notes", json={"organization_id": str(world.b)})

    assert response.status_code == 200, response.text
    assert response.json()["organization_id"] == world.b


@pytest.mark.parametrize("via", ["rest", "tool", "websocket"])
async def test_bad_credentials_win_over_a_bad_argument(client: TestClient, via: Via) -> None:
    view = client.with_headers({"Authorization": "Bearer not-a-token"})

    result = await view.call("list_notes", {"organization_id": "abc"}, via=via)

    assert result.error == "unauthenticated"


async def test_an_anonymous_caller_is_unauthenticated(client: TestClient, world: World) -> None:
    result = await client.anonymous().call("list_notes", {"organization_id": world.a})

    assert result.error == "unauthenticated"


# --- GraphQL: each root field resolves its own organization ----------------------------------------------


async def test_graphql_root_fields_naming_different_organizations_are_resolved_apart(
    client: TestClient, world: World
) -> None:
    document = (
        "query($a: Int!, $c: Int!) { "
        "mine: listNotes(organizationId: $a) theirs: listNotes(organizationId: $c) }"
    )

    body = await bearer(client, world.ada).graphql(document, {"a": world.a, "c": world.c})

    assert body["data"]["mine"]["organization_id"] == world.a
    assert body["data"]["theirs"] is None
    assert [error["extensions"]["code"] for error in body["errors"]] == ["organization_not_found"]
    assert body["errors"][0]["message"] == "Organization not found"


# --- audit ------------------------------------------------------------------------------------------------


async def _entries(action: str) -> list[AuditEntry]:
    async with context(actor=system("test"), org=None):
        return await AuditEntry.where(action=action).order_by("id").get()


async def test_a_write_through_the_argument_is_audited_in_that_organization(client: TestClient, world: World) -> None:
    await bearer(client, world.ada).call("add_note", {"organization_id": world.b, "text": "x"})

    [entry] = await _entries("add_note")
    assert (entry.outcome, entry.organization_id, entry.actor_id) == ("succeeded", world.b, str(world.ada.id))


@pytest.mark.parametrize("org", ["c", "unknown"])
async def test_a_refused_write_is_audited_as_denied_with_the_claimed_organization(
    client: TestClient, world: World, org: str
) -> None:
    claimed = world.c if org == "c" else UNKNOWN
    await bearer(client, world.ada).call("add_note", {"organization_id": claimed, "text": "x"})

    [entry] = await _entries("add_note")
    assert (entry.outcome, entry.error, entry.organization_id) == ("denied", "PolicyDenied", None)
    assert entry.inputs == {"claimed_organization": str(claimed)}


# --- the pipeline checks the argument in depth ----------------------------------------------------------


async def test_run_action_refuses_an_argument_that_is_not_the_calls_organization(
    client: TestClient, world: World
) -> None:
    from bast.actions import registry
    from bast.errors import NotFound

    actor = system("test")
    with pytest.raises(NotFound, match="Organization not found"):
        await run_action(registry["list_notes"], {"organization_id": world.b}, actor=actor, organization_id=world.a, via="internal")
    with pytest.raises(NotFound, match="Organization not found"):
        await run_action(registry["list_notes"], {"organization_id": world.b}, actor=actor, organization_id=None, via="internal")
    ran = await run_action(registry["list_notes"], {"organization_id": world.b}, actor=actor, organization_id=world.b, via="internal")
    assert ran["organization_id"] == world.b


async def test_a_mismatch_in_the_pipeline_is_audited_as_denied(client: TestClient, world: World) -> None:
    from bast.actions import registry
    from bast.errors import NotFound

    with pytest.raises(NotFound):
        await run_action(
            registry["add_note"], {"organization_id": world.c, "text": "x"},
            actor=system("test"), organization_id=world.a, via="internal",
        )

    [entry] = await _entries("add_note")
    assert (entry.outcome, entry.error, entry.organization_id) == ("denied", "PolicyDenied", None)
    assert entry.inputs == {"claimed_organization": str(world.c)}


# --- the header: today's 403 by default, one not-found with ORGANIZATION_REFUSAL=not_found ---------------


async def test_the_header_keeps_its_403_by_default(client: TestClient, world: World) -> None:
    result = await bearer(client, world.ada, **{"X-Organization": str(world.c)}).call("header_notes")

    assert refusal(result) == ("forbidden", "You are not a member of this organization", None)


@pytest.fixture
async def hiding_client(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[TestClient]:
    hiding = settings.model_copy(update={"organization_refusal": "not_found"})
    async with built_app(APP, FEATURES, tmp_path, hiding) as built, TestClient(built) as c:
        yield c


@pytest.mark.parametrize("via", DOORS)
async def test_with_not_found_refusals_the_header_answers_not_found_too(hiding_client: TestClient, via: Via) -> None:
    client = hiding_client
    c = await client.orgs.create("C")
    await client.users.create(org=c, role="owner")
    ada = await client.users.create(org="A")

    not_member = await bearer(client, ada, **{"X-Organization": str(c.id)}).call("header_notes", via=via)
    unknown = await bearer(client, ada, **{"X-Organization": str(UNKNOWN)}).call("header_notes", via=via)

    assert refusal(not_member) == refusal(unknown) == NOT_FOUND


async def test_the_setting_is_read_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ORGANIZATION_REFUSAL", "not_found")
    assert Settings().organization_refusal == "not_found"
    monkeypatch.setenv("ORGANIZATION_REFUSAL", "hidden")
    with pytest.raises(ConfigurationError, match="ORGANIZATION_REFUSAL"):
        Settings()


# --- declaring it -----------------------------------------------------------------------------------------


def test_the_spec_records_the_argument_and_needs_organizations(app: Bast) -> None:
    from bast.actions import registry

    spec = registry["list_notes"]
    assert spec.organization_argument == "organization_id"
    assert "organizations" in spec.requires
    assert registry["header_notes"].organization_argument is None


def _declare(body: dict[str, Any], annotations: dict[str, Any]) -> None:
    """Declare an action class with the class attributes `body` and the `handle` parameters `annotations`."""
    attributes = "".join(f"    {name} = {value!r}\n" for name, value in {"policy": "authenticated", **body}.items())
    parameters = "".join(f", {name}: {annotation}" for name, annotation in annotations.items())
    source = f'class Declared(Action):\n    """A test action."""\n{attributes}    async def handle(self, ctx: Context{parameters}) -> None: ...\n'
    exec(source, {"Action": Action, "Context": Context})  # noqa: S102


@pytest.mark.parametrize(
    ("body", "annotations", "message"),
    [
        ({"organization_argument": "org"}, {"organization_id": "int"}, "has no input field 'org'"),
        ({"organization_argument": "organization_id"}, {"organization_id": "str"}, "must be typed int"),
        ({"organization_argument": "organization_id"}, {"organization_id": "int = 1"}, "must be required"),
        ({"organization_argument": "organization_id", "policy": "public"}, {"organization_id": "int"}, "public"),
        ({"organization_argument": ""}, {"organization_id": "int"}, "has no input field ''"),
    ],
)
def test_a_bad_declaration_is_refused(body: dict[str, Any], annotations: dict[str, Any], message: str) -> None:
    with pytest.raises(ConfigurationError, match=message):
        _declare(body, annotations)


# --- the realtime door with ORGANIZATION_REFUSAL=not_found: a refusal still closes the connection ---------


async def test_with_not_found_refusals_a_websocket_into_another_organization_is_refused_4403(
    hiding_client: TestClient,
) -> None:
    from bast.realtime import CloseCode

    client = hiding_client
    c = await client.orgs.create("C")
    await client.users.create(org=c, role="owner")
    ada = await client.users.create(org="A")

    async with client.as_user(ada).websocket(authenticate=False) as ws:
        answer = await ws.auth(token=issue_access_token(ada.id), organization=c.id)
        assert answer["type"] == "error"
        assert (answer["error"]["code"], answer["error"]["message"]) == ("organization_not_found", "Organization not found")
        assert await ws.closed(timeout=3) == CloseCode.FORBIDDEN


@pytest.fixture
async def rechecking_hiding_client(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[TestClient]:
    update = {"organization_refusal": "not_found", "realtime_recheck_interval": 0.2}
    async with built_app(APP, FEATURES, tmp_path, settings.model_copy(update=update)) as built, TestClient(built) as c:
        yield c


async def test_with_not_found_refusals_a_removed_member_is_still_closed_4442(rechecking_hiding_client: TestClient) -> None:
    from bast.organizations import Membership
    from bast.realtime import CloseCode

    client = rechecking_hiding_client
    ada = await client.users.create(org="A")
    async with client.as_user(ada).websocket() as ws:
        async with context(actor=system("test"), org=None):
            membership = await Membership.where(user_id=ada.id).first()
            assert membership is not None
            await membership.delete()  # by hand: no event, so the periodic re-check finds it
        assert await ws.closed(timeout=3) == CloseCode.REMOVED


# --- personal MCP tokens and custom MCP caller steps ----------------------------------------------------


async def _token(client: TestClient, user: Any, org: int) -> str:
    """A personal MCP token of `user` in organization `org`, made as a client makes one."""
    created = await client.as_user(user, org).call("create_mcp_token", {"name": "laptop"})
    return created.ok()["token"]


async def test_a_personal_token_acts_only_in_its_own_organization(client: TestClient, world: World) -> None:
    token = await _token(client, world.ada, world.a)
    view = client.with_headers({"Authorization": f"Bearer {token}"})

    own = await view.call("list_notes", {"organization_id": world.a}, via="tool")
    member_elsewhere = await view.call("list_notes", {"organization_id": world.b}, via="tool")
    not_member = await view.call("list_notes", {"organization_id": world.c}, via="tool")
    unknown = await view.call("list_notes", {"organization_id": UNKNOWN}, via="tool")

    assert own.ok()["organization_id"] == world.a
    assert refusal(member_elsewhere) == refusal(not_member) == refusal(unknown) == NOT_FOUND


async def test_a_personal_token_whose_user_left_the_organization_is_not_found(client: TestClient, world: World) -> None:
    from bast.organizations import Membership

    token = await _token(client, world.ada, world.b)
    async with context(actor=system("test"), org=None):
        membership = await Membership.where(user_id=world.ada.id, organization_id=world.b).first()
        assert membership is not None
        await membership.delete()

    result = await client.with_headers({"Authorization": f"Bearer {token}"}).call(
        "list_notes", {"organization_id": world.b}, via="tool"
    )

    assert refusal(result) == NOT_FOUND


class _HeaderIdentity:
    """A custom MCP caller step: the user named by `X-Test-User`, refusing (`CallerDenied`) an organization
    they are not a member of by its own check, as an app's identity step might."""

    async def resolve(self, spec: Any, headers: Any, caller: Any) -> Any:
        from bast._context import Actor
        from bast.hooks import Caller, CallerDenied
        from bast.organizations import Membership

        user = headers.get("x-test-user")
        if user is None:
            return caller
        actor = Actor(type="user", id=user)
        org = headers.get("x-organization")
        if org is None:
            return Caller(actor, None)
        async with context(actor=system("test"), org=None):
            member = await Membership.where(user_id=int(user), organization_id=int(org)).first()
        if member is None:
            raise CallerDenied("Not a member here", actor)
        return Caller(actor, int(org))


@pytest.fixture
async def custom_client(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[TestClient]:
    from bast.database import engine as bast_db
    from bast.testing.database import create_tables, drop_tables, test_database_url

    sys.modules.pop(APP, None)
    built = Bast(
        modules=[APP],
        features=FEATURES,
        settings=settings.model_copy(update={"database_url": test_database_url(tmp_path)}),
        mcp_caller_steps=[_HeaderIdentity()],
    )
    engine = built.database.engine
    try:
        await create_tables(engine)
        async with TestClient(built) as c:
            yield c
    finally:
        try:
            await drop_tables(engine)
        finally:
            await engine.dispose()
            bast_db.reset()


async def test_a_custom_steps_own_refusal_is_the_same_not_found(custom_client: TestClient) -> None:
    client = custom_client
    a = await client.orgs.create("A")
    c = await client.orgs.create("C")
    await client.users.create(org=c, role="owner")
    ada = await client.users.create(org=a, role="owner")
    view = client.with_headers({"X-Test-User": str(ada.id)})

    own = await view.call("list_notes", {"organization_id": a.id}, via="tool")
    not_member = await view.call("list_notes", {"organization_id": c.id}, via="tool")
    unknown = await view.call("list_notes", {"organization_id": UNKNOWN}, via="tool")

    assert own.ok() == {"organization_id": a.id, "roles": ["owner"], "notes": []}
    assert refusal(not_member) == refusal(unknown) == NOT_FOUND


@pytest.fixture
async def quiet_hiding_client(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[TestClient]:
    update = {"organization_refusal": "not_found", "realtime_recheck_interval": 3600}
    async with built_app(APP, FEATURES, tmp_path, settings.model_copy(update=update)) as built, TestClient(built) as c:
        yield c


async def test_with_not_found_refusals_a_refused_call_re_checks_and_closes_4442(quiet_hiding_client: TestClient) -> None:
    from bast.organizations import Membership
    from bast.realtime import CloseCode

    client = quiet_hiding_client
    ada = await client.users.create(org="A")
    async with client.as_user(ada).websocket() as ws:
        async with context(actor=system("test"), org=None):
            membership = await Membership.where(user_id=ada.id).first()
            assert membership is not None
            await membership.delete()  # by hand: no event, and no periodic re-check for an hour

        answer = await ws.call("header_notes")

        assert (answer["type"], answer["error"]["code"]) == ("error", "organization_not_found")
        assert await ws.closed(timeout=5) == CloseCode.REMOVED  # the refusal re-checked the caller
