"""Every search path is scoped: `Model.search` (in the database), `search()` across models, and the `memory`
backend's re-load of an external driver's candidates. On each, a record of another organization and a record the
caller's policy scope hides never appear, while the caller's own visible record does.

Each case fails if the scoping is removed: the organization filter or the policy scopes in
`Query._scoped_conditions` (every path), the scoped query under `Model.search`'s matching statement (caught by its
facet counts, since its hits are also re-loaded through the scoped query), or the re-load's scoped query (the memory
index is planted with another organization's record under the caller's organization, as a faulty external driver
could return it).
"""

from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from bast import Bast
from bast._context import Actor, context, current_context, system
from bast.organizations import Organization
from bast.search import runtime
from bast.search.across import search as search_across
from bast.search.drivers import Entry
from bast.testing.search import wait_for_full_text
from tests.search.test_memory_driver import notes  # noqa: F401  # the fixture
from tests.search.test_search_database import make_contract

SYSTEM = system("test")
CLERK = Actor(type="user", id="clerk", roles=frozenset({"clerk"}))  # no role that widens either policy scope

type Found = tuple[list[str], dict[str, dict[str, int]]]
type Find = Callable[[int, str], Awaitable[Found]]
"""What the clerk finds in an organization for a query, through one search path: the hits' titles, and the facet
counts where the path has them (else empty)."""


def shop() -> Any:
    import tests.apps.searchshop as module

    return module


def memory() -> Any:
    import tests.apps.searchmemory as module

    return module


async def make_org(name: str) -> int:
    async with context(actor=SYSTEM, org=None):
        org = Organization(name=name, slug=name)
        await org.save()
        return org.id


async def contracts(org: int, other: int) -> Find:
    """Contracts in `org` (one open, one a draft the policy scope hides from the clerk) and an open one in `other`."""
    await make_contract(org, "renewal visible")
    await make_contract(org, "renewal hidden", status="draft")
    await make_contract(other, "renewal elsewhere")

    async def find(org: int, q: str) -> Found:
        async with context(actor=CLERK, org=org):
            await wait_for_full_text(current_context().session)
            page = await shop().Contract.search(q, facets=True)
        return [hit.record.title for hit in page.hits], page.facets

    return find


async def contracts_across(org: int, other: int) -> Find:
    await contracts(org, other)

    async def find(org: int, q: str) -> Found:
        async with context(actor=CLERK, org=org):
            await wait_for_full_text(current_context().session)
            results = await search_across(q, in_=[shop().Contract])
        return [hit.record.title for hit in results.hits], {}

    return find


async def memory_notes(org: int, other: int) -> Find:
    """Notes in `org` (one visible, one private the policy scope hides from the clerk) and one in `other`, which
    is also planted in `org`'s part of the memory index, as a faulty driver could return it: only the re-load's
    scoped query keeps it out."""
    async with context(actor=SYSTEM, org=org):
        await memory().Note(title="renewal visible").save()
        await memory().Note(title="renewal hidden", private=True).save()
    async with context(actor=SYSTEM, org=other):
        elsewhere = memory().Note(title="renewal elsewhere")
        await elsewhere.save()
    planted = Entry(model="Note", record_id=elsewhere.id, organization_id=org, texts=("renewal elsewhere", None, None, None))
    await runtime().driver.index([planted])

    async def find(org: int, q: str) -> Found:
        async with context(actor=CLERK, org=org):
            page = await memory().Note.search(q)
        return [hit.record.title for hit in page.hits], page.facets

    return find


# Each path: the app fixture it runs in, its setup, and the facet counts the clerk sees. The facet counts come from
# the matching statement alone (hits are also re-loaded through the scoped query), so they show that statement is
# scoped too.
PATHS: dict[str, tuple[str, Callable[[int, int], Awaitable[Find]], dict[str, dict[str, int]]]] = {
    "Model.search": ("searchshop", contracts, {"status": {"open": 1}}),
    "search()": ("searchshop", contracts_across, {}),
    "memory re-load": ("notes", memory_notes, {}),
}


@pytest.fixture(params=list(PATHS))
def path(request: pytest.FixtureRequest) -> str:
    """Each search path, with the app it runs in built first (`searchshop` on the database backend, or the
    `memory` backend's notes app)."""
    name: str = request.param
    app: Bast = request.getfixturevalue(PATHS[name][0])
    assert app is not None
    return name


async def test_every_search_path_is_scoped(path: str) -> None:
    org = await make_org("acme")
    other = await make_org("globex")
    _, setup, facets = PATHS[path]
    find = await setup(org, other)
    assert await find(org, "renewal") == (["renewal visible"], facets)
