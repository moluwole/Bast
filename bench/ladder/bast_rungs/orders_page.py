"""Rung 7: the orders page, signed in by the session cookie, its data from the list action (`page.run`)."""

from bast.views import Page, Rendered, page
from bench.ladder.common import PAGE_PATH, TEMPLATE


@page(PAGE_PATH)
async def orders_page(page: Page) -> Rendered:
    """The first page of the session organization's orders (or the one after `?after=`)."""
    result = await page.run("list_orders", after=page.query.get("after"))
    return await page.render(TEMPLATE, orders=result["items"], next_cursor=result["next_cursor"])
