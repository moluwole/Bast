"""A Python `Enum` of strings in an action's inputs or outputs is a GraphQL enum (17tnw2bv7e7).

Its values are the members' names; the action receives, and REST keeps sending, the members' values.
"""

import enum
import logging
import os
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, Literal, cast

import httpx
import pytest
from pydantic import BaseModel, SecretStr

from bast import Action, Bast, Context, Settings, actions, graphql_name
from bast import graphql as graphql_door
from bast.actions import spec_for
from bast.database import engine as bast_db
from bast.errors import ConfigurationError
from bast.models import registry
from tests.conftest import ALL_FEATURES

SECRET = SecretStr("graphql-enums-tests-secret-key-at-least-32-bytes")
APP_MODULE = "tests.apps.minishop"


class Role(enum.Enum):
    """What a member may do."""

    ADMINISTRATOR = "admin"
    MEMBER = "member"


class Sort(enum.StrEnum):
    NAME = "name"
    CREATED_AT = "created_at"


class Invite(BaseModel):
    email: str
    role: Role = Role.MEMBER


class Membership(BaseModel):
    role: Role
    roles: list[Role]


def sdl_for(*actions: type[Action]) -> str:
    return str(graphql_door.build_schema([spec_for(action) for action in actions]))


def block(sdl: str, header: str) -> str:
    """The body of `header {` ... `}` in an SDL string."""
    return sdl.split(header + " {\n", 1)[1].split("\n}", 1)[0]


# --- the schema -----------------------------------------------------------------------------------


def test_an_enum_argument_is_a_graphql_enum_of_member_names() -> None:
    class ListPeople(Action):
        """List people."""

        policy = "public"
        mutates = False

        async def handle(self, ctx: Context, sort: Sort, role: Role | None = None) -> int:
            return 0

    sdl = sdl_for(ListPeople)
    assert "listPeople(sort: Sort!, role: Role): Int" in sdl
    assert block(sdl, "enum Sort").split() == ["NAME", "CREATED_AT"]
    assert block(sdl, '"""What a member may do."""\nenum Role').split() == ["ADMINISTRATOR", "MEMBER"]


def test_input_fields_outputs_and_lists_share_one_enum_type() -> None:
    class InviteMember(Action):
        """Invite a member."""

        policy = "public"

        async def handle(self, ctx: Context, invite: Invite, also: list[Role] | None = None) -> Membership:
            return Membership(role=invite.role, roles=[invite.role])

    class MyRole(Action):
        """The caller's role."""

        policy = "public"
        mutates = False

        async def handle(self, ctx: Context) -> Role:
            return Role.MEMBER

    sdl = sdl_for(InviteMember, MyRole)
    assert sdl.count("enum Role {") == 1
    assert block(sdl, "input InviteInput").split() == ["email:", "String!", "role:", "Role"]  # a default: optional
    assert "inviteMember(invite: InviteInput!, also: [Role!]): Membership" in sdl
    assert block(sdl, "type Membership").split() == ["role:", "Role!", "roles:", "[Role!]!"]
    assert "myRole: Role" in sdl


def test_the_enum_types_are_bast_s() -> None:
    """The guard on the swap in `build_schema`: Strawberry's enum type is replaced by Bast's."""
    schema = graphql_door.build_schema([spec_for(_taking(Role, Sort))])
    type_map = schema._schema.type_map  # pyright: ignore[reportPrivateUsage]
    assert type(type_map["Role"]) is graphql_door._BastEnumType  # pyright: ignore[reportPrivateUsage]
    assert type(type_map["Sort"]) is graphql_door._BastEnumType  # pyright: ignore[reportPrivateUsage]


def test_an_alias_member_is_not_a_value_of_its_own() -> None:
    class Level(enum.Enum):
        HIGH = "high"
        TOP = "high"  # an alias of HIGH

    assert block(sdl_for(_taking(Level)), "enum Level").split() == ["HIGH"]


def test_graphql_name_renames_the_enum_type() -> None:
    @graphql_name("MemberRole")
    class Renamed(enum.Enum):
        OWNER = "owner"

    class SetRole(Action):
        """Set a role."""

        policy = "public"

        async def handle(self, ctx: Context, role: Renamed) -> None:
            return None

    sdl = sdl_for(SetRole)
    assert "setRole(role: MemberRole!)" in sdl
    assert block(sdl, "enum MemberRole").split() == ["OWNER"]


def test_the_apps_enum_class_is_left_as_it_is() -> None:
    class Touch(Action):
        """Touch."""

        policy = "public"

        async def handle(self, ctx: Context, role: Role) -> None:
            return None

    sdl_for(Touch)
    assert not hasattr(Role, "__strawberry_definition__")
    assert [member.value for member in Role] == ["admin", "member"]


def test_int_and_mixed_enums_and_literals_are_unchanged() -> None:
    class Level(enum.IntEnum):
        LOW = 1

    class Mixed(enum.Enum):
        A = "a"
        B = 2

    class Old(Action):
        """Old types."""

        policy = "public"

        async def handle(self, ctx: Context, level: Level, mixed: Mixed, colour: Literal["red", "blue"]) -> None:
            return None

    sdl = sdl_for(Old)
    assert "old(level: JSON!, mixed: JSON!, colour: String!)" in sdl
    assert "enum " not in sdl



# --- requests -------------------------------------------------------------------------------------


received: list[Any] = []


@pytest.fixture
async def client(tmp_path: Path) -> AsyncIterator[httpx.AsyncClient]:
    received.clear()

    class AddMember(Action):
        """Invite a member (and report what the action received)."""

        policy = "public"

        async def handle(self, ctx: Context, invite: Invite, role: Role, also: list[Role] | None = None) -> Membership:
            received.append((invite, role, also))
            return Membership(role=role, roles=[invite.role, *(also or [])])

    class MyRole(Action):
        """The caller's role, as an action might return it: a member, or its stored value."""

        policy = "public"
        mutates = False

        async def handle(self, ctx: Context, stored: str = "admin") -> Role:
            return stored  # pyright: ignore[reportReturnType]  (a stored value where a member is declared)

    class TheirRoles(Action):
        """Members as an action returns them: alone, in a list, maybe absent, or as a JSON dict's values."""

        policy = "public"
        mutates = False

        async def handle(self, ctx: Context) -> list[Role]:
            return [Role.MEMBER, Role.ADMINISTRATOR]

    class OneRole(Action):
        """One member, or none."""

        policy = "public"
        mutates = False

        async def handle(self, ctx: Context, none: bool = False) -> Role | None:
            return None if none else Role.ADMINISTRATOR

    class RolesByEmail(Action):
        """Members as the values of a dict (typed JSON, as REST sends them)."""

        policy = "public"
        mutates = False

        async def handle(self, ctx: Context) -> dict[str, Role]:
            return {"a@example.com": Role.MEMBER}

    sys.modules.pop(APP_MODULE, None)
    url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/enums.db"
    app = Bast(modules=[APP_MODULE], features=ALL_FEATURES, settings=Settings(database_url=url, app_key=SECRET))
    engine = app.database.engine
    try:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.create_all)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
            yield c
    finally:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.drop_all)
        await engine.dispose()
        bast_db.reset()


async def gql(client: httpx.AsyncClient, query: str, **variables: Any) -> dict[str, Any]:
    response = await client.post("/graphql", json={"query": query, "variables": variables})
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


INVITE = "addMember(invite: {email: \"a@example.com\", role: ADMINISTRATOR}, role: MEMBER, also: [ADMINISTRATOR]) { role roles }"


async def test_inline_values_reach_the_action_as_members(client: httpx.AsyncClient) -> None:
    body = await gql(client, "mutation { " + INVITE + " }")
    assert body == {"data": {"addMember": {"role": "MEMBER", "roles": ["ADMINISTRATOR", "ADMINISTRATOR"]}}}, body
    [(invite, role, also)] = received
    assert invite.role is Role.ADMINISTRATOR and role is Role.MEMBER and also == [Role.ADMINISTRATOR]


async def test_variables_take_member_names(client: httpx.AsyncClient) -> None:
    body = await gql(
        client,
        "mutation($invite: InviteInput!, $role: Role!) { addMember(invite: $invite, role: $role) { role } }",
        invite={"email": "a@example.com"},
        role="ADMINISTRATOR",
    )
    assert body == {"data": {"addMember": {"role": "ADMINISTRATOR"}}}, body
    [(invite, role, _)] = received
    assert invite.role is Role.MEMBER and role is Role.ADMINISTRATOR  # the input model's default


async def test_a_stored_value_is_not_a_variable_s_member_name(client: httpx.AsyncClient) -> None:
    body = await gql(
        client,
        'mutation($role: Role!) { addMember(invite: {email: "a@example.com"}, role: $role) { role } }',
        role="admin",
    )
    assert body["errors"][0]["message"] == "Variable '$role': not one of Role's values", body
    assert body["errors"][0]["extensions"]["code"] == "bad_request"


async def test_a_stored_value_is_shown_as_its_member_name(client: httpx.AsyncClient) -> None:
    body = await gql(client, "{ myRole }")
    assert body == {"data": {"myRole": "ADMINISTRATOR"}}, body


async def test_returned_members_are_shown_by_name(client: httpx.AsyncClient) -> None:
    body = await gql(client, "{ theirRoles oneRole none: oneRole(none: true) rolesByEmail }")
    assert body == {
        "data": {
            "theirRoles": ["MEMBER", "ADMINISTRATOR"],
            "oneRole": "ADMINISTRATOR",
            "none": None,
            "rolesByEmail": {"a@example.com": "member"},  # JSON keeps REST's values
        }
    }, body


async def test_a_result_that_is_no_member_fails_its_field_without_the_value(
    client: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    body = await gql(client, "{ myRole(stored: \"SECRETVALUE\") }")
    assert body["data"] == {"myRole": None}, body
    [error] = body["errors"]
    assert error["extensions"]["code"] == "internal_error"
    assert error["message"] == "The value of Query.myRole does not fit Role"
    assert "The value of Query.myRole does not fit Role" in caplog.text
    assert "SECRETVALUE" not in str(body)
    assert "SECRETVALUE" not in caplog.text, caplog.text


async def test_rest_takes_and_sends_the_values(client: httpx.AsyncClient) -> None:
    response = await client.post(
        "/api/add-member", json={"invite": {"email": "a@example.com", "role": "admin"}, "role": "member"}
    )
    assert response.status_code == 200, response.text
    assert response.json() == {"role": "member", "roles": ["admin"]}
    # The JSON schema REST and MCP describe the input with lists the values.
    schema = actions.registry["add_member"].input_model.model_json_schema()
    assert schema["$defs"]["Role"]["enum"] == ["admin", "member"]


def refusal(body: dict[str, Any]) -> tuple[str, str]:
    assert body.get("data") is None, body
    [error] = body["errors"]
    return error["extensions"]["code"], error["message"]


@pytest.mark.parametrize(
    ("query", "variables", "message"),
    [
        ("mutation { addMember(invite: {email: \"a\"}, role: SECRETVALUE) { role } }", {}, "Argument 'role'"),
        ("mutation { addMember(invite: {email: \"a\", role: SECRETVALUE}, role: MEMBER) { role } }", {}, "Argument 'invite' at role"),
        ("mutation { addMember(invite: {email: \"a\"}, role: \"SECRETVALUE\") { role } }", {}, "Argument 'role'"),
        ("mutation { addMember(invite: {email: \"a\"}, role: MEMBER, also: [MEMBER, SECRETVALUE]) { role } }", {}, "Argument 'also' at 1"),
        (
            "mutation($role: Role!) { addMember(invite: {email: \"a\"}, role: $role) { role } }",
            {"role": "SECRETVALUE"},
            "Variable '$role'",
        ),
        (
            "mutation($invite: InviteInput!) { addMember(invite: $invite, role: MEMBER) { role } }",
            {"invite": {"email": "a", "role": "SECRETVALUE"}},
            "Variable '$invite' at role",
        ),
        ("mutation($r: Role = SECRETVALUE) { addMember(invite: {email: \"a\"}, role: $r) { role } }", {}, "Variable '$r'"),
        ("mutation($r: Role = \"SECRETVALUE\") { addMember(invite: {email: \"a\"}, role: $r) { role } }", {}, "Variable '$r'"),
        (
            "mutation($invite: InviteInput!) { addMember(invite: $invite, role: MEMBER) { role } }",
            {"invite": {"email": "a", "role": 7}},
            "Variable '$invite' at role",
        ),
    ],
)
async def test_an_unknown_value_is_bad_request_naming_where_it_came_not_the_value(
    client: httpx.AsyncClient, query: str, variables: dict[str, Any], message: str
) -> None:
    code, text = refusal(await gql(client, query, **variables))
    assert code == "bad_request"
    assert text == f"{message}: not one of Role's values"
    assert received == []


async def test_a_stored_value_is_refused_on_rest_too(client: httpx.AsyncClient) -> None:
    response = await client.post("/api/add-member", json={"invite": {"email": "a"}, "role": "SECRETVALUE"})
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "validation_error"


# --- configuration errors -------------------------------------------------------------------------


def _taking(*annotations: Any) -> type[Action]:
    class Take(Action):
        """Take values."""

        policy = "public"

        async def handle(self, ctx: Context, a: annotations[0], b: annotations[-1]) -> None:  # pyright: ignore[reportInvalidTypeForm]
            return None

    return Take


def test_two_enums_with_one_name_are_a_configuration_error() -> None:
    class Other(enum.Enum):
        X = "x"

    Other.__name__ = "Role"
    with pytest.raises(ConfigurationError, match="GraphQL type name clash: Role"):
        sdl_for(_taking(Role, Other))


def test_an_enum_named_like_an_output_class_is_a_configuration_error() -> None:
    class Status(enum.Enum):
        OK = "ok"

    @graphql_name("Status")
    class Report(BaseModel):
        status: Status

    class Check(Action):
        """Check."""

        policy = "public"
        mutates = False

        async def handle(self, ctx: Context) -> Report:
            return Report(status=Status.OK)

    with pytest.raises(ConfigurationError, match="GraphQL type name clash: Status"):
        sdl_for(Check)


@pytest.mark.parametrize("member", ["true", "null", "__private_ish"])
def test_a_member_name_graphql_cannot_take_is_a_configuration_error(member: str) -> None:
    Bad = enum.Enum("Bad", {member: "v", "OK": "ok"})
    with pytest.raises(ConfigurationError, match=f"The member '{member}' of the enum .*Bad is not a GraphQL enum value"):
        sdl_for(_taking(Bad))



@pytest.mark.parametrize("name", ["Decimal", "BigInt", "Upload"])
def test_an_enum_named_like_a_bast_scalar_is_a_configuration_error(name: str) -> None:
    Clash = enum.Enum(name, {"X": "x"})
    with pytest.raises(ConfigurationError, match=f"GraphQL type name clash: {name}"):
        sdl_for(_taking(Clash))


def test_a_schema_whose_enum_types_were_not_swapped_fails_to_build(monkeypatch: pytest.MonkeyPatch) -> None:
    """If Strawberry stops building `CustomGraphQLEnumType`s, the schema fails to build rather than echo values."""

    class Elsewhere:
        pass

    monkeypatch.setattr(graphql_door, "CustomGraphQLEnumType", Elsewhere)
    with pytest.raises(RuntimeError, match="could not take over the GraphQL enum types Role"):
        sdl_for(_taking(Role))


def test_strawberry_s_own_unfit_value_error_is_unfit() -> None:
    """Strawberry raises a `ValueError` that repeats the value for a member of its copy no value of the type has."""
    schema = graphql_door.build_schema([spec_for(_taking(Role))])
    role = cast(Any, schema._schema.type_map["Role"])  # pyright: ignore[reportPrivateUsage]
    role.values = {name: value for name, value in role.values.items() if name != "MEMBER"}
    with pytest.raises(graphql_door.ScalarUnfit):
        role.coerce_output_value(role.wrapped_cls.MEMBER)
