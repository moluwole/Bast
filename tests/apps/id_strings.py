"""A small app (`database`, `mcp`, `storage`; one global model) whose actions and model take identifiers as plain strings
(`bast.Id`), for the door tests of the type (tests/test_id_type.py, tests/models/test_id_fields.py).

`echo_id`, `echo_ids`, `echo_maybe_id` and `echo_limited` answer what they are sent; `echo_text` is the same with a plain
`str`, to compare. `grant` takes and answers a Pydantic model, `grant_dict` a `TypedDict` and `grant_data` a dataclass, each holding
ids. `wrong_grant` answers a number where an `Id` is declared. `label_file` takes ids beside an uploaded
file (a multipart form)."""

from dataclasses import dataclass
from typing import Annotated, Any, NotRequired, TypedDict

from pydantic import BaseModel, Field

from bast import Action, Context, Id, Model, field, policy
from bast._context import Actor
from bast.storage import Upload


class Member(Model):
    """Someone known by another system's ids."""

    external_ref: Id = field(max_length=64, unique=True)
    badge: Id | None = None
    region: Id = "eu"
    plain: str = ""

    class Meta:
        global_model = True
        expose = ["list", "get", "create", "update"]
        tools = ["list", "get", "create", "update"]


@policy("members.list")
@policy("members.get")
@policy("members.create")
@policy("members.update")
def _anyone(actor: Actor, record: Any | None) -> bool:
    return True


class Grant(BaseModel):
    """Who gets access to what."""

    member_id: Id
    team_ids: list[Id] = []
    granted_by: Id | None = None
    short_id: Annotated[Id, Field(max_length=4)] = "x"
    note: str = ""


class GrantDict(TypedDict):
    """Who gets access to what, as a dict."""

    member_id: Id
    team_ids: list[Id]
    granted_by: NotRequired[Id | None]
    note: str


@dataclass
class GrantData:
    """Who gets access to what, as a dataclass."""

    member_id: Id
    team_ids: list[Id]


class EchoId(Action):
    """Answer the id sent."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context, member_id: Id) -> Id:
        return member_id


class EchoText(Action):
    """Answer the text sent."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context, member_id: str) -> str:
        return member_id


class EchoIds(Action):
    """Answer the ids sent."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context, ids: list[Id], maybe: list[Id | None] | None = None) -> list[Id]:
        return ids


class EchoMaybeId(Action):
    """Answer the id sent, or null."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context, member_id: Id | None = None) -> Id | None:
        return member_id


class EchoLimited(Action):
    """Answer the id sent, at most 4 characters."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context, member_id: Annotated[Id, Field(max_length=4)]) -> str:
        return member_id


class GrantAccess(Action):
    """Answer the grant sent."""

    policy = "public"
    tool = True
    name = "grant"

    async def handle(self, ctx: Context, grant: Grant) -> Grant:
        return grant


class GrantAccessDict(Action):
    """Answer the grant sent, as a dict."""

    policy = "public"
    tool = True
    name = "grant_dict"

    async def handle(self, ctx: Context, grant: GrantDict) -> GrantDict:
        return grant


class GrantAccessData(Action):
    """Answer a grant to `member_id`, as a dataclass."""

    policy = "public"
    tool = True
    name = "grant_data"

    async def handle(self, ctx: Context, member_id: Id) -> GrantData:
        return GrantData(member_id=member_id, team_ids=[member_id])


class WrongGrant(Action):
    """Answer a grant whose id is a number."""

    policy = "public"
    tool = True
    mutates = False

    async def handle(self, ctx: Context) -> GrantData:
        return GrantData(member_id=5, team_ids=[])  # pyright: ignore[reportArgumentType]  (the mismatch under test)


class LabelFile(Action):
    """Answer the ids sent beside a file."""

    policy = "public"

    async def handle(
        self,
        ctx: Context,
        file: Upload,
        member_id: Id,
        granted_by: Id | None = None,
        short_id: Annotated[Id, Field(max_length=4)] | None = None,
    ) -> dict[str, Any]:
        return {"member_id": member_id, "granted_by": granted_by, "short_id": short_id}
