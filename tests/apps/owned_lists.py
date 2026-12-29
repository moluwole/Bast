"""Global models whose rows each belong to an organization, listed and searched, for
tests/organizations/test_owned_lists.py (17tnw2bwgk3).

- `Depot` belongs to one through a relation of its own name (`home`), is listed by cursor and is searched; `Permit` has an
  `organization_id` that may be NULL and a public id, and is listed by page number; `Rack` caches its list; `Country`
  belongs to none; `Memo` is a tenant model, to compare with.
- `Depot` and `Truck` name a `Permit`, so their lists take a filter by its public id.
- `Crane` is searched, and its `Meta.search` does not name its organization.
- `Shelf` exposes no list: `ListShelves` is the action that lists every organization's.
- `ASKED` keeps each time the policy of `list_depots` is asked.
- `find_depots` and `find_all` search `Depot`, and `Depot` with `Memo`, `public_find` is a public one; `across` opts out.

It declares its models itself, so it is built with the `fresh_process` fixture."""

from typing import Any
from uuid import UUID, uuid4

from bast import Action, Context, Model, Page, field, policy
from bast._context import Actor
from bast.cache import Cached
from bast.organizations.models import Organization
from bast.search import search


class Permit(Model):
    uid: UUID = field(unique=True, default=uuid4, read_only=True)
    title: str = field(max_length=40)
    organization_id: int | None

    class Meta:
        global_model = True
        public_id = "uid"
        pagination = "offset"
        expose = ["list"]
        tools = ["list"]


class Depot(Model):
    title: str = field(max_length=40)
    size: int = 1
    home: Organization
    home_id: int
    permit: Permit | None
    permit_id: int | None

    class Meta:
        global_model = True
        expose = ["list"]
        tools = ["list"]
        search = {"text": ["title"], "filters": ["size", "home"], "facets": ["size", "home"]}


class Truck(Model):
    title: str = field(max_length=40)
    organization_id: int
    permit: Permit | None
    permit_id: int | None

    class Meta:
        global_model = True
        pagination = "offset"
        expose = ["list"]
        tools = ["list"]


class Crane(Model):
    title: str = field(max_length=40)
    organization_id: int

    class Meta:
        global_model = True
        search = {"text": ["title"]}


class Rack(Model):
    title: str = field(max_length=40)
    organization_id: int

    class Meta:
        global_model = True
        expose = ["list"]
        cached = Cached(ttl=60)


class Country(Model):
    title: str = field(max_length=40)

    class Meta:
        global_model = True
        expose = ["list"]
        tools = ["list"]


class Memo(Model):
    title: str = field(max_length=40)

    class Meta:
        expose = ["list"]
        tools = ["list"]
        search = {"text": ["title"]}


class Shelf(Model):
    title: str = field(max_length=40)
    organization_id: int

    class Meta:
        global_model = True


class ListShelves(Action):
    """List every organization's shelves."""

    policy = "owned_lists.anyone"
    mutates = False
    tool = True
    needs_organization = False
    path = "/shelves"

    async def handle(self, ctx: Context, first: int | None = None, after: str | None = None) -> Page[Shelf]:
        return await Shelf.query().paginate(first=first, after=after)


class FindDepots(Action):
    """Search the depots."""

    policy = "owned_lists.anyone"
    mutates = False
    tool = True

    async def handle(
        self, ctx: Context, facets: bool = False, across: bool = False, home: int | None = None, first: int | None = None,
        after: str | None = None,
    ) -> dict[str, Any]:
        reach: dict[str, Any] = {"across_organizations": True} if across else {}
        page = await Depot.search("depot", first=first, after=after, facets=facets, home=home, **reach)
        return {"titles": sorted(hit.record.title for hit in page.hits), "facets": page.facets, "next": page.next_cursor}


class PublicFind(Action):
    """Search the depots from a public action, which runs in no organization."""

    policy = "public"
    mutates = False
    tool = True

    async def handle(self, ctx: Context, across: bool = False) -> dict[str, Any]:
        page = await Depot.search("depot", across_organizations=across)
        return {"titles": sorted(hit.record.title for hit in page.hits)}


class FindAll(Action):
    """Search the depots and the memos."""

    policy = "owned_lists.anyone"
    mutates = False
    tool = True

    async def handle(self, ctx: Context, across: bool = False) -> dict[str, Any]:
        reach: dict[str, Any] = {"across_organizations": True} if across else {}
        found = await search("depot", in_=[Depot, Memo], **reach)
        return {"titles": sorted(str(getattr(hit.record, "title")) for hit in found.hits)}


ASKED: list[str] = []


@policy("depots.list")
def _asked(actor: Actor, record: Any | None) -> bool:
    ASKED.append("depots.list")
    return True


@policy("owned_lists.anyone")
@policy("permits.list")
@policy("racks.list")
@policy("trucks.list")
@policy("countries.list")
@policy("memos.list")
def _anyone(actor: Actor, record: Any | None) -> bool:
    return True
