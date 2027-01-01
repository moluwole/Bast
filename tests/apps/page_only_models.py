"""A small app (`database`) for tests/test_graphql_page_only_models.py (17tnw2bwg0j): models that only a page shows.

`Lantern` is shown only by a cursor page and `Buoy` only by a numbered page. A lantern belongs to a `Lighthouse`, whose
`get` is served, and to a `Shoal`, of which nothing is. `Tidelog` is only in a page inside a result class.

It declares its models itself, so it is built with the `fresh_process` fixture."""

from typing import Any

from pydantic import BaseModel

from bast import Action, Context, Model, OffsetPage, Page, policy
from bast._context import Actor


class Lighthouse(Model):
    name: str

    class Meta:
        global_model = True
        expose = ["get"]


class Shoal(Model):
    name: str

    class Meta:
        global_model = True


class Lantern(Model):
    name: str
    lighthouse: Lighthouse
    shoal: Shoal

    class Meta:
        global_model = True


class Buoy(Model):
    name: str

    class Meta:
        global_model = True


class Tidelog(Model):
    name: str

    class Meta:
        global_model = True


class TideReport(BaseModel):
    title: str
    logs: Page[Tidelog]


class Lanterns(Action):
    """Lanterns, by cursor."""

    policy = "public"
    mutates = False

    async def handle(self, ctx: Context, after: str | None = None) -> Page[Lantern]:
        return await Lantern.query().order_by("id").paginate(first=2, after=after)


class Buoys(Action):
    """Buoys, by number."""

    policy = "public"
    mutates = False

    async def handle(self, ctx: Context, page: int = 1) -> OffsetPage[Buoy]:
        return await Buoy.query().order_by("id").page(page, 2)


class ReportTides(Action):
    """A report holding a page."""

    policy = "public"
    mutates = False

    async def handle(self, ctx: Context) -> TideReport:
        return TideReport(title="tides", logs=await Tidelog.query().order_by("id").paginate(first=2))


@policy("lighthouses.get")
def _anyone(actor: Actor, record: Any | None) -> bool:
    return True
