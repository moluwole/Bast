"""A small app (`database`, no table used) for typed outputs over the MCP door: tools declared to return a
Pydantic model, a list, an optional one, and a payload holding a record with a hidden field and a list of
error objects (the GraphQL mutation-payload shape)."""

from datetime import UTC, datetime
from typing import Any, NotRequired, TypedDict

from pydantic import BaseModel

from bast import Action, Context, Model, field


class Depot(Model):
    """A record with a hidden field."""

    name: str
    secret_code: str = field(hidden=True)

    class Meta:
        global_model = True


class DepotError(BaseModel):
    field: str
    message: str


class CreateDepotPayload(BaseModel):
    depot: Depot | None
    errors: list[DepotError]


class Summary(BaseModel):
    name: str


def a_depot() -> Depot:
    now = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    return Depot(id=7, name="North", secret_code="s3cr3t-code", created_at=now, updated_at=now)


class CreateDepot(Action):
    """Create a depot."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context) -> CreateDepotPayload:
        return CreateDepotPayload(depot=a_depot(), errors=[DepotError(field="name", message="taken")])


class SummarizeWrongly(Action):
    """Answer a dict for a model."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context) -> Summary:
        value: Any = {"name": "North", "leaked_key": "inferred-value"}
        return value


class MaybeSummary(Action):
    """An optional model: no output schema."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context) -> Summary | None:
        return Summary(name="North")


class ManySummaries(Action):
    """A list of models: no output schema."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context) -> list[Summary]:
        return [Summary(name="North")]


class PlainText(Action):
    """A plain leaf: no output schema, no structured content."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context) -> str:
        return "hello"


class Keys(TypedDict):
    name: str
    nickname: NotRequired[str]


class KeysRoot(Action):
    """A TypedDict root: an undeclared key and a missing NotRequired key."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context) -> Keys:
        value: Any = {"name": "North", "leaked_key": "inferred-value"}
        return value


class Branch(BaseModel):
    """A self-referencing class: Pydantic's JSON Schema for it is a bare `$ref` at the root."""

    label: str
    children: list["Branch"] = []


class GrowBranch(Action):
    """Answer a self-referencing result."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context) -> Branch:
        return Branch(label="root", children=[Branch(label="leaf")])
