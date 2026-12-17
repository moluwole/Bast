"""`Bast(organization_actions=...)` (or `organization_actions` in `config/app.py`): an app turns Bast's six
organization built-ins off, one by one or all, under a switch of its own (`auth_actions` leaves them alone). A
turned-off action is gone from every door; start-up refuses a switch that leaves invitations mailed to an action the
app does not serve."""

import re
import sys
from collections.abc import AsyncGenerator, Iterator, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from starlette.routing import Route

from bast import Action, Bast, Context, Settings
from bast.actions import spec_for
from bast.auth.switch import AUTH_ACTIONS, ORGANIZATION_ACTIONS, checked_organization_actions
from bast.database import engine as bast_db
from bast.errors import ConfigurationError
from bast.testing import TestClient
from bast.testing.database import create_tables, drop_tables, test_database_url
from tests.support.mcp import error, mcp_client, running

FEATURES = ("database", "auth", "audit", "organizations", "mail")
SIX = (
    "invite_member",
    "accept_invitation",
    "list_members",
    "remove_member",
    "suspend_member",
    "reinstate_member",
)
INVITATIONS_OFF = {"invite_member": False, "accept_invitation": False}


def _names(app: Bast) -> set[str]:
    return {spec.name for spec in app.specs}


def _rest_paths(app: Bast) -> set[str]:
    return {route.path for route in app.routes if isinstance(route, Route)}


def _mutations(app: Bast) -> set[str]:
    sdl = str(app.graphql_schema)
    block = re.search(r"type Mutation \{(.*?)\n\}", sdl, re.S)
    assert block is not None, sdl
    return set(re.findall(r"^\s+(\w+)[(:]", block.group(1), re.M))


def _sdl_types(app: Bast) -> set[str]:
    return set(re.findall(r"^(?:type|input|enum|scalar|union|interface) (\w+)", str(app.graphql_schema), re.M))


@asynccontextmanager
async def _running(app: Bast) -> AsyncGenerator[TestClient]:
    engine = app.database.engine
    try:
        await create_tables(engine)
        async with TestClient(app) as client:
            yield client
    finally:
        try:
            await drop_tables(engine)
        finally:
            await engine.dispose()
            bast_db.reset()


def _app(
    settings: Settings,
    tmp_path: Path,
    *,
    modules: Sequence[str] = (),
    features: Sequence[str] = FEATURES,
    **kwargs: Any,
) -> Bast:
    for name in modules:
        sys.modules.pop(name, None)
    configured = settings.model_copy(
        update={"database_url": test_database_url(tmp_path), "realtime_broker": "memory", "rate_limit_store": "memory"}
    )
    return Bast(modules=list(modules), features=tuple(features), settings=configured, **kwargs)


# --- the switch's names and values ------------------------------------------------------------------------


def test_names() -> None:
    assert ORGANIZATION_ACTIONS == SIX
    assert set(ORGANIZATION_ACTIONS).isdisjoint(AUTH_ACTIONS)
    import bast.organizations.actions as organization_actions

    for cls_name in ("InviteMember", "AcceptInvitation", "ListMembers", "RemoveMember", "SuspendMember", "ReinstateMember"):
        spec = spec_for(getattr(organization_actions, cls_name))
        assert spec.switch == spec.name


@pytest.mark.parametrize(
    ("value", "fragments"),
    [
        ("invite_member", ["organization_actions must be True, False or a dict", "'invite_member'"]),
        (["invite_member"], ["organization_actions must be True, False or a dict", "['invite_member']"]),
        ({"login": False}, ["'login'", "invite_member", "reinstate_member"]),
        ({"invite_member": 0}, ["'invite_member'", "True or False", "0"]),
        ({1: False}, ["organization_actions keys", "1"]),
    ],
)
def test_bad_values_refused(value: object, fragments: list[str]) -> None:
    with pytest.raises(ConfigurationError) as raised:
        checked_organization_actions(value, "Bast(organization_actions=...)")
    message = str(raised.value)
    assert message.startswith("Bast(organization_actions=...)")
    for fragment in fragments:
        assert fragment in message


@pytest.mark.parametrize("value", [True, None, {}, {"invite_member": True}])
def test_nothing_off(value: object) -> None:
    assert checked_organization_actions(value, "here") == frozenset()


def test_false_turns_all_six_off() -> None:
    assert checked_organization_actions(False, "here") == frozenset(SIX)


# --- what is served ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("value", [None, True])
def test_default_unchanged(value: object, settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    app = _app(settings, tmp_path, organization_actions=value)
    assert app.organization_actions_off == frozenset()
    assert set(SIX) <= _names(app)


def test_auth_actions_false_keeps_organization_actions(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    app = _app(settings, tmp_path, features=(*FEATURES, "views"), auth_actions=False)
    assert app.organization_actions_off == frozenset()
    assert set(SIX) <= _names(app)


async def test_switched_off_vanish_from_every_door(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    app = _app(settings, tmp_path, features=(*FEATURES, "mcp", "realtime"), organization_actions=INVITATIONS_OFF)
    assert app.organization_actions_off == {"invite_member", "accept_invitation"}
    assert not {"invite_member", "accept_invitation"} & _names(app)
    assert {"list_members", "remove_member", "suspend_member", "reinstate_member"} <= _names(app)
    paths = _rest_paths(app)
    assert not {"/api/auth/invitations", "/api/auth/invitations/accept"} & paths
    assert {
        "/api/auth/members/list",
        "/api/auth/members/remove",
        "/api/auth/members/suspend",
        "/api/auth/members/reinstate",
    } <= paths
    mutations = _mutations(app)
    assert not {"inviteMember", "acceptInvitation"} & mutations
    async with _running(app) as client:
        user = await client.users.create(password="a-long-password-1")
        async with client.as_user(user).websocket() as ws:
            refused = await ws.call("invite_member", {"email": "x@example.com", "role": "member"})
            assert refused["type"] == "error" and refused["error"]["code"] == "not_found", refused
        with pytest.raises(LookupError):
            await client.call("invite_member", {"email": "x@example.com", "role": "member"})
        assert (
            await client.rest.post("/api/auth/invitations", json={"email": "x@example.com", "role": "member"})
        ).status_code == 404


def test_switched_off_result_types_leave_the_schema(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    served = _sdl_types(_app(settings, tmp_path))
    switched_off = _sdl_types(_app(settings, tmp_path, organization_actions=False))
    assert served - switched_off == set()  # the six answer JSON and take scalars: no type is theirs alone
    assert switched_off == served


def test_false_leaves_no_organization_action(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    app = _app(settings, tmp_path, organization_actions=False)
    assert app.organization_actions_off == frozenset(SIX)
    assert not set(SIX) & _names(app)
    assert not [path for path in _rest_paths(app) if path.startswith("/api/auth/invitations")]
    assert not {"inviteMember", "acceptInvitation", "removeMember"} & _mutations(app)


# --- the app's own actions with the built-ins' names ----------------------------------------------------


def _own_invite() -> None:
    """Declare an app `invite_member` (a name of Bast's built-in) on a path and GraphQL field of its own."""

    class InviteMember(Action):
        """Invite the app's own way."""

        policy = "public"
        path = "/team/invite"
        graphql_name = "inviteToTeam"

        async def handle(self, ctx: Context, email: str) -> str:
            return email

    del InviteMember


def test_app_invite_member_served_when_builtin_off(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    _own_invite()
    app = _app(settings, tmp_path, organization_actions=INVITATIONS_OFF)
    invite = next(spec for spec in app.specs if spec.name == "invite_member")
    assert invite.switch is None
    assert "/api/team/invite" in _rest_paths(app)


def test_app_invite_member_refused_while_builtin_on(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    _own_invite()
    with pytest.raises(ConfigurationError) as raised:
        _app(settings, tmp_path)
    message = str(raised.value)
    assert "has the name of Bast's built-in 'invite_member' action" in message
    assert "organization_actions={'invite_member': False}" in message
    assert "auth_actions=" not in message


def test_graphql_clash_hint(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    class AppInvite(Action):
        """Another invitation, on Bast's GraphQL field."""

        name = "app_invite"
        graphql_name = "inviteMember"
        policy = "public"

        async def handle(self, ctx: Context, code: str) -> str:
            return code

    with pytest.raises(ConfigurationError) as raised:
        _app(settings, tmp_path)
    message = str(raised.value)
    assert "GraphQL field name clash" in message
    assert "organization_actions={'invite_member': False}" in message
    del AppInvite


def test_rest_clash_hint(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    class AppInvite(Action):
        """Another invitation, on Bast's REST path."""

        name = "app_invite"
        path = "/auth/invitations"
        policy = "public"

        async def handle(self, ctx: Context, code: str) -> str:
            return code

    with pytest.raises(ConfigurationError) as raised:
        _app(settings, tmp_path)
    message = str(raised.value)
    assert "REST route clash" in message
    assert "organization_actions={'invite_member': False}" in message
    del AppInvite


def test_auth_clash_hint_still_names_auth_actions(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    class AppLogin(Action):
        """Another sign-in, on Bast's GraphQL field."""

        name = "app_login"
        graphql_name = "login"
        policy = "public"

        async def handle(self, ctx: Context, code: str) -> str:
            return code

    with pytest.raises(ConfigurationError) as raised:
        _app(settings, tmp_path)
    message = str(raised.value)
    assert "auth_actions={'login': False}" in message
    assert "organization_actions=" not in message
    del AppLogin


# --- invitations mailed to an action the app does not serve --------------------------------------------


def test_invite_on_accept_off_refused(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    with pytest.raises(ConfigurationError) as raised:
        _app(settings, tmp_path, organization_actions={"accept_invitation": False})
    message = str(raised.value)
    assert message.startswith("Bast(organization_actions=...)")
    assert "invite_member" in message and "accept_invitation" in message


def test_invite_on_accept_off_names_its_own_switch_with_both_given(
    settings: Settings, tmp_path: Path, fresh_process: None
) -> None:
    with pytest.raises(ConfigurationError) as raised:
        _app(
            settings,
            tmp_path,
            auth_actions={"logout": False},
            organization_actions={"accept_invitation": False},
        )
    assert str(raised.value).startswith("Bast(organization_actions=...)")


def test_invite_and_accept_off_ok(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    app = _app(settings, tmp_path, organization_actions=INVITATIONS_OFF)
    assert not {"invite_member", "accept_invitation"} & _names(app)


def test_accept_off_with_apps_accept_invitation_ok(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    class AcceptInvitation(Action):
        """The app's own accept."""

        policy = "public"
        path = "/team/accept"
        graphql_name = "acceptTeamInvite"

        async def handle(self, ctx: Context, token: str) -> str:
            return token

    app = _app(settings, tmp_path, organization_actions={"accept_invitation": False})
    assert {"invite_member", "accept_invitation"} <= _names(app)
    assert next(spec for spec in app.specs if spec.name == "accept_invitation").switch is None
    del AcceptInvitation


# --- where the switch is given ----------------------------------------------------------------------------


@pytest.mark.parametrize("value", [True, False, {"invite_member": False}])
def test_switch_needs_organizations(value: object, settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    with pytest.raises(ConfigurationError, match="needs the 'organizations' feature"):
        _app(settings, tmp_path, features=("database", "auth", "audit"), organization_actions=value)


@pytest.fixture
def switch_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """A `orgswitchconfig` package whose `app.py` turns Bast's suspend_member off; never outlives the test."""
    package = tmp_path / "orgswitchconfig"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "app.py").write_text(
        'features = ["database", "auth", "audit", "organizations", "mail"]\n'
        'organization_actions = {"suspend_member": False}\n'
    )
    monkeypatch.setattr(sys, "path", [str(tmp_path), *sys.path])
    try:
        yield package
    finally:
        for name in [n for n in sys.modules if n == "orgswitchconfig" or n.startswith("orgswitchconfig.")]:
            del sys.modules[name]


def test_config_file(switch_config: Path, settings: Settings, fresh_process: None) -> None:
    app = Bast(settings=settings, config_package="orgswitchconfig")
    assert app.organization_actions_off == {"suspend_member"}
    assert "suspend_member" not in _names(app)
    given = Bast(settings=settings, config_package="orgswitchconfig", organization_actions={"reinstate_member": False})
    assert given.organization_actions_off == {"reinstate_member"}
    assert "suspend_member" in _names(given)


@pytest.mark.parametrize("value", ["True", "False", '{"invite_member": False}'])
def test_config_file_switch_needs_organizations(
    value: str, switch_config: Path, settings: Settings, fresh_process: None
) -> None:
    (switch_config / "app.py").write_text(f'features = ["database", "auth"]\norganization_actions = {value}\n')
    with pytest.raises(ConfigurationError, match="needs the 'organizations' feature"):
        Bast(settings=settings, config_package="orgswitchconfig")


# --- the MCP door -----------------------------------------------------------------------------------------


def _fake_switchable_tool() -> None:
    """Declare a built-in-looking (module `bast.`) tool that `list_members` switches off."""

    class FakeBuiltinTool(Action):
        """A switchable built-in offered as an MCP tool."""

        __module__ = "bast.organizations.fake"
        __bast_switch__ = "list_members"
        name = "fake_builtin_tool"
        policy = "public"
        tool = True
        mutates = False

        async def handle(self, ctx: Context) -> str:
            return "served"

    del FakeBuiltinTool


async def test_switched_off_tool_not_offered(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    _fake_switchable_tool()
    app = _app(settings, tmp_path, features=(*FEATURES, "mcp"), organization_actions={"list_members": False})
    async with running(app), mcp_client(app) as client:
        assert "fake_builtin_tool" not in {tool.name for tool in (await client.list_tools()).tools}
        assert error(await client.call_tool("fake_builtin_tool", {}))["code"] == "not_found"


# --- the rest of the organization keeps working -------------------------------------------------------


async def test_remove_member_with_invitations_off(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    app = _app(settings, tmp_path, organization_actions=INVITATIONS_OFF)
    async with _running(app) as client:
        org = await client.orgs.create("Acme")
        owner = await client.users.create(email="owner@example.test", org=org, role="owner")
        member = await client.users.create(email="member@example.test", org=org, role="member")
        removed = await client.as_user(owner, org).call("remove_member", {"user_id": member.id})
        assert removed.ok()["ok"] is True, removed
