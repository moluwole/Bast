"""What the built-in actions answer on every door: the same keys and values over REST, the WebSocket, MCP and from code, and
an object type whose fields a GraphQL client selects."""

import json
import re
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, TypedDict, cast

import pytest
from pydantic import BaseModel, ConfigDict, field_serializer

import bast
from bast import Action, Bast, Context, ExtraInput
from bast.auth.actions import Login
from bast.database import engine as bast_db
from bast.errors import ConfigurationError
from bast.mcp import actions as _mcp_actions  # noqa: F401  # pyright: ignore[reportUnusedImport]  # registered once, outside any test's snapshot
from bast.organizations import Invitation, InviteMember, LookupInvitation, Organization
from bast.settings import Settings
from bast.testing import TestClient, Via
from bast.testing.database import create_tables, drop_tables, test_database_url
from tests.ai.usage_app import build as build_ai
from tests.auth.test_auth_actions import outbox, token_in

PASSWORD = "correct horse battery"
ALONE = ("database", "auth", "mail", "mcp", "realtime")
WITH_ORGANIZATIONS = (*ALONE, "organizations")
JSON_DOORS: Sequence[Via] = ("rest", "websocket", "internal")
EVERY_JSON_DOOR = pytest.mark.parametrize("via", JSON_DOORS)

ISO_Z = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?Z")
ISO_OFFSET = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?\+00:00")
TOKENS = {"access_token": str, "refresh_token": str, "token_type": "bearer"}


@asynccontextmanager
async def _app(settings: Settings, tmp_path: Path, features: Sequence[str] = WITH_ORGANIZATIONS, **update: Any) -> AsyncGenerator[TestClient]:
    public_ids = update.pop("public_ids", None)
    configured = settings.model_copy(
        update={
            "database_url": test_database_url(tmp_path), "mail_mailer": "memory", "rate_limit_store": "memory",
            "realtime_broker": "memory", **update,
        }  # fmt: skip
    )
    app = Bast(modules=[], features=tuple(features), settings=configured, public_ids=public_ids)
    engine = app.database.engine
    try:
        await create_tables(engine)
        async with TestClient(app) as running:
            yield running
    finally:
        try:
            await drop_tables(engine)
        finally:
            await engine.dispose()
            bast_db.reset()


def _same(answer: Any, expected: dict[str, Any]) -> None:
    """`answer` has exactly the keys of `expected`, in that order; each value equals it, is of that type, or matches it."""
    assert list(answer) == list(expected), answer
    for key, value in expected.items():
        found = answer[key]
        if isinstance(value, type):
            assert type(found) is value, (key, found)
        elif isinstance(value, re.Pattern):
            assert isinstance(found, str) and re.fullmatch(cast(re.Pattern[str], value), found), (key, found)
        else:
            assert found == value and type(found) is type(value), (key, found)


def _last_token() -> str:
    return token_in(outbox()[-1].text or "")


# --- the same answers as a plain dict gave -----------------------------------------------------------


@EVERY_JSON_DOOR
async def test_the_account_actions_answer_the_same_keys(settings: Settings, tmp_path: Path, fresh_process: None, via: Via) -> None:
    async with _app(settings, tmp_path, email_verification="optional") as client:
        async def answer(who: TestClient, action: str, **inputs: Any) -> Any:
            return (await who.call(action, inputs, via=via)).ok()

        anyone = client.anonymous()
        signed_up = await answer(
            anyone, "register", email="ada@example.com", password=PASSWORD, name="Ada", organization_name="Acme"
        )
        _same(signed_up, {**TOKENS, "organization_id": int})
        _same(await answer(anyone, "confirm_email", token=_last_token()), {"ok": True})
        _same(await answer(anyone, "request_email_verification", email="nobody@example.com"), {"ok": True})
        signed_in = await answer(anyone, "login", email="ada@example.com", password=PASSWORD)
        _same(signed_in, TOKENS)
        refreshed = await answer(anyone, "refresh", refresh_token=signed_in["refresh_token"])
        _same(refreshed, TOKENS)
        _same(await answer(anyone, "logout", refresh_token=refreshed["refresh_token"]), {"ok": True})
        _same(await answer(anyone, "request_password_reset", email="ada@example.com"), {"ok": True})
        _same(await answer(anyone, "reset_password", token=_last_token(), password="another good phrase"), {"ok": True})
        user = await client.users.create(email="bob@example.com", password=PASSWORD)
        _same(
            await answer(client.as_user(user), "change_email", password=PASSWORD, new_email="bobby@example.com"), {"ok": True}
        )
        _same(
            await answer(client.as_user(user), "change_password", current_password=PASSWORD, new_password="another good phrase"),
            {"ok": True},
        )
        other = await client.users.create(email="eve@example.com")
        _same(await answer(client.as_user(other), "sign_out_everywhere"), {"ok": True})


@EVERY_JSON_DOOR
@pytest.mark.parametrize("organizations", [True, False])
async def test_register_that_waits_for_the_verification_answers_no_token_keys(
    settings: Settings, tmp_path: Path, fresh_process: None, via: Via, organizations: bool
) -> None:
    features = WITH_ORGANIZATIONS if organizations else ALONE
    async with _app(settings, tmp_path, features, email_verification="required") as client:
        action = "register" if organizations else "register_without_organizations"
        named = {"organization_name": "Acme"} if organizations else {}
        inputs = {"email": "ada@example.com", "password": PASSWORD, "name": "Ada", **named}
        answered = (await client.anonymous().call(action, inputs, via=via)).ok()
        _same(answered, {"ok": True, "verification": "sent", **({"organization_id": int} if organizations else {})})


@EVERY_JSON_DOOR
async def test_the_keys_of_an_app_without_organizations_name_none(
    settings: Settings, tmp_path: Path, fresh_process: None, via: Via
) -> None:
    async with _app(settings, tmp_path, ALONE) as client:
        signed_up = await client.anonymous().call(
            "register_without_organizations", {"email": "ada@example.com", "password": PASSWORD, "name": "Ada"}, via=via
        )
        _same(signed_up.ok(), TOKENS)
        owner = client.as_user(await client.users.create(roles=["owner"]))
        key = (await owner.call("create_api_key", {"name": "ci", "role": "member"}, via=via)).ok()
        _same(key, {"id": int, "name": "ci", "prefix": str, "role": "member", "api_key": str})
        listed = (await owner.call("list_api_keys", via=via)).ok()
        _same(
            listed[0],
            {"id": key["id"], "name": "ci", "prefix": key["prefix"], "role": "member", "last_used_at": None, "created_at": ISO_Z},
        )
        token = (await owner.call("create_mcp_token", {"name": "laptop"}, via=via)).ok()
        _same(token, {"id": int, "name": "laptop", "prefix": str, "expires_at": ISO_Z, "token": str})
        other = await client.users.create()
        _same((await owner.call("assign_role", {"user_id": other.id, "role": "member"}, via=via)).ok(), {"user_id": other.id, "role": "member"})


@EVERY_JSON_DOOR
async def test_the_organization_actions_answer_the_same_keys(settings: Settings, tmp_path: Path, fresh_process: None, via: Via) -> None:
    async with _app(settings, tmp_path, invitation_resend_cooldown=0) as client:
        org = await client.orgs.create("Acme")
        user = await client.users.create(email="owner@example.com", name="Owner", org=org, role="owner")
        owner = client.as_user(user, org)

        async def answer(action: str, **inputs: Any) -> Any:
            return (await owner.call(action, inputs, via=via)).ok()

        key = await answer("create_api_key", name="ci", role="member")
        rotated = await answer("rotate_api_key", id=key["id"])
        _same(rotated, {"id": int, "name": "ci", "prefix": str, "role": "member", "api_key": str})
        listed = await answer("list_api_keys")
        _same(
            listed[0],
            {
                "id": rotated["id"], "name": "ci", "prefix": rotated["prefix"], "role": "member", "last_used_at": None,
                "created_at": ISO_Z, "organization_id": org.id,
            },  # fmt: skip
        )
        _same(await answer("revoke_api_key", id=rotated["id"]), {"ok": True})

        token = await answer("create_mcp_token", name="laptop")
        _same(token, {"id": int, "name": "laptop", "prefix": str, "expires_at": ISO_Z, "organization_id": org.id, "token": str})
        _same(
            (await answer("list_mcp_tokens"))[0],
            {"id": token["id"], "name": "laptop", "prefix": token["prefix"], "created_at": ISO_Z, "expires_at": ISO_Z},
        )
        _same(await answer("revoke_mcp_token", id=token["id"]), {"ok": True})

        invited = await answer("invite_member", email="friend@example.com", role="member")
        _same(invited, {"id": int, "email": "friend@example.com", "role": "member", "expires_at": ISO_OFFSET})
        _same(await answer("edit_invitation", invitation_id=invited["id"], role="editor"), {"ok": True, "role": "editor"})
        _same(await answer("resend_invitation", invitation_id=invited["id"]), {"ok": True, "expires_at": ISO_OFFSET})
        invitation = _last_token()
        _same(
            (await answer("list_invitations"))[0],
            {
                "id": invited["id"], "email": "friend@example.com", "role": "editor", "delivery_status": str,
                "delivery_failure": None, "sent_at": ISO_Z, "expires_at": ISO_Z, "accepted_at": None, "cancelled_at": None,
                "invited_by": user.id,
            },  # fmt: skip
        )
        anyone = client.anonymous()
        looked_up = (await anyone.call("lookup_invitation", {"token": invitation}, via=via)).ok()
        _same(
            looked_up,
            {
                "organization": "Acme", "email": "friend@example.com", "role": "editor", "expires_at": ISO_Z,
                "has_account": False, "details": {},
            },  # fmt: skip
        )
        accepted = await anyone.call(
            "accept_invitation", {"token": invitation, "password": PASSWORD, "name": "Friend"}, via=via
        )
        _same(accepted.ok(), {"ok": True, "organization_id": org.id})
        members = await answer("list_members")
        friend = members[1]["user_id"]
        _same(
            members[1],
            {
                "user_id": int, "name": "Friend", "email": "friend@example.com", "role": "editor", "status": "active",
                "joined_at": ISO_Z,
            },  # fmt: skip
        )
        _same(await answer("suspend_member", user_id=friend), {"ok": True, "user_id": friend, "status": "suspended"})
        _same(await answer("reinstate_member", user_id=friend), {"ok": True, "user_id": friend, "status": "active"})
        _same(await answer("remove_member", user_id=friend), {"ok": True, "user_id": friend})
        spare = await answer("invite_member", email="spare@example.com", role="member")
        _same(await answer("cancel_invitation", invitation_id=spare["id"]), {"ok": True})


class _Contact(BaseModel):
    phone: str
    seen_at: datetime
    waited: timedelta

    model_config = ConfigDict(ser_json_timedelta="float")

    @field_serializer("phone", when_used="json")
    def _masked(self, value: str) -> str:
        return f"***{value[-3:]}"


@pytest.mark.parametrize("via", ["rest", "websocket", "graphql", "internal"])
async def test_an_apps_details_are_written_as_json_with_their_own_serializers(
    settings: Settings, tmp_path: Path, fresh_process: None, via: Via
) -> None:
    class ShopLookup(LookupInvitation, override=True):  # pyright: ignore[reportUnusedClass]
        """Read what an invitation is for, with who to call."""

        async def details(
            self, ctx: Context, invitation: Invitation, organization: Organization, extra: ExtraInput
        ) -> dict[str, Any]:
            return {"contact": _Contact(phone="+44 7700 900123", seen_at=datetime(2026, 1, 1), waited=timedelta(seconds=90))}

    async with _app(settings, tmp_path) as client:
        org = await client.orgs.create("Acme")
        owner = client.as_user(await client.users.create(org=org, role="owner"), org)
        (await owner.call("invite_member", {"email": "friend@example.com", "role": "member"})).ok()
        looked_up = (await client.anonymous().call("lookup_invitation", {"token": _last_token()}, via=via)).ok()
        assert looked_up["details"] == {"contact": {"phone": "***123", "seen_at": "2026-01-01T00:00:00", "waited": 90.0}}


async def test_calling_the_action_from_code_gives_the_plain_dict(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    from bast import run_action
    from bast._context import ANONYMOUS
    from bast.actions import spec_for

    async with _app(settings, tmp_path) as client:
        await client.users.create(email="ada@example.com", password=PASSWORD)
        answered = await run_action(
            spec_for(Login), {"email": "ada@example.com", "password": PASSWORD}, actor=ANONYMOUS, organization_id=None,
            via="internal",
        )  # fmt: skip
        assert type(answered) is dict
        _same(answered, TOKENS)


# --- GraphQL: fields to select -----------------------------------------------------------------------


async def test_graphql_selects_the_tokens_login_answers(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    async with _app(settings, tmp_path) as client:
        await client.users.create(email="ada@example.com", password=PASSWORD)
        answered = await client.anonymous().graphql(
            f'mutation {{ login(email: "ada@example.com", password: "{PASSWORD}") {{ accessToken refreshToken }} }}'
        )
        assert "errors" not in answered, answered
        _same(answered["data"]["login"], {"accessToken": str, "refreshToken": str})


@pytest.mark.parametrize("verification", ["off", "required"])
async def test_graphql_selects_what_register_answers_and_null_for_the_rest(
    settings: Settings, tmp_path: Path, fresh_process: None, verification: str
) -> None:
    async with _app(settings, tmp_path, email_verification=verification) as client:
        answered = await client.anonymous().graphql(
            f'mutation {{ register(email: "ada@example.com", password: "{PASSWORD}", name: "Ada", organizationName: "Acme")'
            " { accessToken refreshToken tokenType ok verification organizationId } }"
        )
        assert "errors" not in answered, answered
        if verification == "off":
            expected = {"accessToken": str, "refreshToken": str, "tokenType": "bearer", "ok": None, "verification": None}
        else:
            expected = {"accessToken": None, "refreshToken": None, "tokenType": None, "ok": True, "verification": "sent"}
        _same(answered["data"]["register"], {**expected, "organizationId": int})


TYPES = {
    "OkResult": "ok: Boolean!",
    "AuthTokens": "accessToken: String! refreshToken: String! tokenType: String!",
    "RegisterOrganizationResult": (
        "accessToken: String refreshToken: String tokenType: String ok: Boolean verification: String organizationId: Int!"
    ),
    "IssuedApiKey": "id: Int! name: String! prefix: String! role: String! apiKey: String!",
    "ApiKeyOut": (
        "id: Int! name: String! prefix: String! role: String! lastUsedAt: DateTime createdAt: DateTime! organizationId: Int"
    ),
    "InviteMemberResult": "id: Int! email: String! role: String! expiresAt: String",
    "AcceptInvitationResult": "ok: Boolean! organizationId: Int!",
    "ResendInvitationResult": "ok: Boolean! expiresAt: String",
    "EditInvitationResult": "ok: Boolean! role: String!",
    "InvitationOut": (
        "id: Int! email: String! role: String! deliveryStatus: String! deliveryFailure: String sentAt: DateTime "
        "expiresAt: DateTime acceptedAt: DateTime cancelledAt: DateTime invitedBy: Int"
    ),
    "LookupInvitationResult": (
        "organization: String! email: String! role: String! expiresAt: DateTime hasAccount: Boolean! details: JSON!"
    ),
    "MemberOut": "userId: Int! name: String! email: String! role: String! status: String! joinedAt: DateTime!",
    "MemberStatusResult": "ok: Boolean! userId: Int! status: String!",
    "RemoveMemberResult": "ok: Boolean! userId: Int!",
    "CreateMcpTokenResult": (
        "organizationId: Int id: Int! name: String! prefix: String! expiresAt: DateTime! token: String!"
    ),
    "McpTokenOut": "id: Int! name: String! prefix: String! createdAt: DateTime! expiresAt: DateTime",
}

FIELDS = {
    "login": "AuthTokens", "refresh": "AuthTokens", "register": "RegisterOrganizationResult", "logout": "OkResult",
    "requestPasswordReset": "OkResult", "resetPassword": "OkResult", "changePassword": "OkResult",
    "signOutEverywhere": "OkResult", "confirmEmail": "OkResult", "requestEmailVerification": "OkResult",
    "changeEmail": "OkResult", "createApiKey": "IssuedApiKey", "rotateApiKey": "IssuedApiKey", "revokeApiKey": "OkResult",
    "listApiKeys": "[ApiKeyOut!]", "inviteMember": "InviteMemberResult", "acceptInvitation": "AcceptInvitationResult",
    "resendInvitation": "ResendInvitationResult", "cancelInvitation": "OkResult", "editInvitation": "EditInvitationResult",
    "listInvitations": "[InvitationOut!]", "lookupInvitation": "LookupInvitationResult", "listMembers": "[MemberOut!]",
    "removeMember": "RemoveMemberResult", "suspendMember": "MemberStatusResult", "reinstateMember": "MemberStatusResult",
    "createMcpToken": "CreateMcpTokenResult", "listMcpTokens": "[McpTokenOut!]", "revokeMcpToken": "OkResult",
}  # fmt: skip


def _type_fields(sdl: str, name: str) -> str:
    """The fields of the object type `name` in `sdl` on one line, without descriptions."""
    found = re.search(rf"^type {name} {{\n(.*?)^}}", sdl, re.MULTILINE | re.DOTALL)
    assert found is not None, f"no type {name}"
    lines = re.sub(r'""".*?"""', "", found.group(1), flags=re.DOTALL).split("\n")
    return " ".join(line.strip() for line in lines if line.strip())


async def test_the_schema_shows_the_fields_of_every_builtin(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    async with _app(settings, tmp_path) as client:
        sdl = client.app.graphql_schema.as_str()
        assert {name: _type_fields(sdl, name) for name in TYPES} == TYPES
        for field, tp in FIELDS.items():
            assert re.search(rf"^  {field}(\(.*\))?: {re.escape(tp)}$", sdl, re.MULTILINE), (field, tp)


async def test_the_schema_of_an_app_without_organizations(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    async with _app(settings, tmp_path, ALONE) as client:
        sdl = client.app.graphql_schema.as_str()
        assert _type_fields(sdl, "RegisterResult") == (
            "accessToken: String refreshToken: String tokenType: String ok: Boolean verification: String"
        )
        assert _type_fields(sdl, "AssignRoleResult") == "userId: Int! role: String!"


@pytest.mark.parametrize("features", [WITH_ORGANIZATIONS, ALONE])
async def test_with_public_ids_every_id_is_an_id(
    settings: Settings, tmp_path: Path, fresh_process: None, features: tuple[str, ...]
) -> None:
    async with _app(settings, tmp_path, features, public_ids="uid") as client:
        sdl = client.app.graphql_schema.as_str()
        assert _type_fields(sdl, "ApiKeyOut").startswith("id: ID! ")
        assert " id: ID! " in _type_fields(sdl, "CreateMcpTokenResult")
        if features is ALONE:
            assert _type_fields(sdl, "AssignRoleResult") == "userId: ID! role: String!"
            return
        assert _type_fields(sdl, "ApiKeyOut").endswith(" organizationId: ID")
        assert _type_fields(sdl, "CreateMcpTokenResult").startswith("organizationId: ID ")
        assert _type_fields(sdl, "InviteMemberResult").startswith("id: ID! ")
        assert _type_fields(sdl, "InvitationOut").endswith("invitedBy: ID")
        assert _type_fields(sdl, "MemberOut").startswith("userId: ID! ")
        assert _type_fields(sdl, "RegisterOrganizationResult").endswith("organizationId: ID!")
        org = await client.orgs.create("Acme")
        owner = await client.users.create(org=org, role="owner")
        answered = await client.as_user(owner, org).graphql("{ listMembers { userId } }")
        (member,) = answered["data"]["listMembers"]
        assert member["userId"] == str(cast(Any, owner).uid)


async def test_the_ai_limit_is_a_decimal_as_text(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None) -> None:
    app = build_ai(tmp_path, monkeypatch)
    try:
        sdl = app.graphql_schema.as_str()
        assert _type_fields(sdl, "SetAiLimitResult") == "limit: String"
        assert "setAiLimit(limit: Decimal): SetAiLimitResult\n" in sdl
    finally:
        await app.database.engine.dispose()
        bast_db.reset()


# --- apps with types and actions of their own --------------------------------------------------------


async def test_an_app_type_with_a_builtins_type_name_is_refused_until_renamed(
    settings: Settings, tmp_path: Path, fresh_process: None
) -> None:
    class AuthTokens(TypedDict):
        mine: int

    class Mine(Action):  # pyright: ignore[reportUnusedClass]
        """Answer the app's own type."""

        policy = "public"

        async def handle(self, ctx: Context) -> AuthTokens:
            return {"mine": 1}

    with pytest.raises(ConfigurationError, match="GraphQL type name clash: AuthTokens"):
        async with _app(settings, tmp_path) as client:
            _ = client.app.graphql_schema
    bast.graphql_name("AppTokens")(AuthTokens)
    async with _app(settings, tmp_path) as client:
        assert await client.anonymous().graphql("mutation { mine { mine } }") == {"data": {"mine": {"mine": 1}}}


async def test_an_apps_tool_on_a_builtin_keeps_its_text_and_gains_structured_content(
    settings: Settings, tmp_path: Path, fresh_process: None
) -> None:
    class InviteTool(InviteMember):  # pyright: ignore[reportUnusedClass]
        """Invite someone."""

        tool = True
        path = "/tools/invite"

    async with _app(settings, tmp_path) as client:
        org = await client.orgs.create("Acme")
        owner = client.as_user(await client.users.create(org=org, role="owner"), org)
        (listed,) = [tool for tool in await owner.tools() if tool["name"] == "invite_tool"]
        assert list(listed["outputSchema"]["properties"]) == ["id", "email", "role", "expires_at"]
        answered = await owner.call("invite_tool", {"email": "friend@example.com", "role": "member"}, via="tool")
        _same(answered.ok(), {"id": int, "email": "friend@example.com", "role": "member", "expires_at": ISO_OFFSET})
        assert answered.raw is not None
        result = answered.raw.json()["result"]
        assert result["content"][0]["text"] == json.dumps(answered.data, separators=(",", ":"))  # the text the dict gave
        assert result["structuredContent"] == answered.data
