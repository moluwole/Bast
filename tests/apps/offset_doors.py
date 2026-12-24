"""A small app (`database`, `auth`, `organizations`, `mcp`, `realtime`) for tests/test_offset_pagination_doors.py
(17tnw2btzez): a tenant `Docket` whose generated list pages by number (`Meta.pagination = "offset"`), served as an
MCP tool too, with a policy scope that hides drafts from anyone but a manager; and `DocketsByNumber`, an action of
the app's own returning `OffsetPage[Docket]`. Every policy lets a user in.

It declares its models itself, so it is built with the `fresh_process` fixture.
"""

from typing import Any, Literal

from bast import Action, Context, Model, OffsetPage, field, policy
from bast._context import Actor
from bast.models.query import Query
from bast.policies import scope


class Docket(Model):
    title: str = field(max_length=40)
    status: Literal["draft", "open"] = "open"

    class Meta:
        expose = ["list"]
        tools = ["list"]
        pagination = "offset"


class DocketsByNumber(Action):
    """The open dockets, a numbered page at a time, newest first."""

    policy = "dockets.list"
    tool = True

    async def handle(self, ctx: Context, page: int = 1, page_size: int | None = None) -> OffsetPage[Docket]:
        return await Docket.where(status="open").order_by("-id").page(number=page, size=page_size)


@scope(Docket)
def drafts_for_managers(actor: Actor, query: Query[Docket]) -> Query[Docket]:
    """Only a manager sees draft dockets."""
    return query if actor.has_role("manager") else query.where(status="open")


def _users(actor: Actor, record: Any | None) -> bool:
    return actor.type == "user"


policy("dockets.list")(_users)
