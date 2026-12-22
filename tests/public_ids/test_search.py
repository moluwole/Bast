"""Search with public ids: a belongs-to filter takes the target's public id (an integer is refused, another
organization's and an unknown one match nothing alike), and a belongs-to facet is counted by public id: no
primary key goes in or comes out."""

import os
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from bast import Bast, Settings
from bast._context import context, current_context
from bast.database import engine as bast_db
from bast.database.dialect import dialect_name
from bast.errors import InvalidInput
from bast.models import registry
from bast.organizations import Organization
from bast.search.tables import create_search_tables, drop_search_tables
from bast.testing.database import full_text_installed
from bast.testing.search import wait_for_full_text
from tests.conftest import ALL_FEATURES
from tests.support.public_ids import SECRET, SYSTEM, every_pk, ints_in, uid

APP = "tests.apps.public_search"
UNKNOWN = "0b7e9a1c-2d3e-4f5a-8b9c-0d1e2f3a4b5c"


@pytest.fixture
async def app(tmp_path: Path, fresh_process: None) -> AsyncIterator[Bast]:
    sys.modules.pop(APP, None)
    url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/search.db"
    built = Bast(
        modules=[APP], features=(*ALL_FEATURES, "search"), settings=Settings(database_url=url, app_key=SECRET), public_ids="uid"
    )
    engine = built.database.engine
    async with engine.connect() as conn:
        mssql = dialect_name(conn) == "mssql"
    if mssql and not await full_text_installed(engine):
        await engine.dispose()
        bast_db.reset()
        pytest.skip("SQL Server's Full-Text Search component is not installed here")
    try:
        async with engine.connect() as conn:
            await conn.run_sync(registry.metadata.create_all)
            await create_search_tables(conn, "english")
            await conn.commit()
        yield built
    finally:
        async with engine.connect() as conn:
            await drop_search_tables(conn)
            await conn.run_sync(registry.metadata.drop_all)
            await conn.commit()
        await engine.dispose()
        bast_db.reset()
        registry.configure(features=frozenset(ALL_FEATURES))


def shop() -> Any:
    import tests.apps.public_search as module

    return module


async def _world() -> tuple[int, Any, Any, Any]:
    """An organization with two customers and their contracts, and another organization's customer."""
    async with context(actor=SYSTEM, org=None):
        acme, other = Organization(name="Acme", slug="acme"), Organization(name="Other", slug="other")
        await acme.save()
        await other.save()
    async with context(actor=SYSTEM, org=acme.id):
        ada, bob = shop().Buyer(name="Ada"), shop().Buyer(name="Bob")
        await ada.save()
        await bob.save()
        for title, customer in (("late fee", ada), ("late fee again", ada), ("late fee too", bob)):
            await shop().Deal(title=title, customer_id=customer.id).save()
    async with context(actor=SYSTEM, org=other.id):
        stranger = shop().Buyer(name="Stranger")
        await stranger.save()
    return acme.id, ada, bob, stranger


async def _search(org: int, **options: Any) -> Any:
    async with context(actor=SYSTEM, org=org):
        await wait_for_full_text(current_context().session)
        return await shop().Deal.search("late fee", **options)


async def test_a_belongs_to_filter_takes_the_targets_public_id(app: Bast) -> None:
    org, ada, _, stranger = await _world()
    page = await _search(org, customer=uid(ada))
    assert len(page.hits) == 2
    foreign = await _search(org, customer=uid(stranger), facets=True)
    unknown = await _search(org, customer=UNKNOWN, facets=True)
    assert foreign.hits == unknown.hits == [] and foreign.facets == unknown.facets == {"customer": {}, "status": {}}
    with pytest.raises(InvalidInput) as refused:
        await _search(org, customer=ada.id)
    assert refused.value.details == {"customer": [{"code": "invalid_value", "message": "Invalid value"}]}


async def test_a_belongs_to_facet_is_counted_by_public_id(app: Bast) -> None:
    org, ada, bob, _ = await _world()
    page = await _search(org, facets=True)
    assert page.facets["customer"] == {uid(ada): 2, uid(bob): 1}
    assert page.facets["status"] == {"open": 3}
    assert not ints_in(list(page.facets["customer"])) & await every_pk()  # the keys: no primary key


async def test_a_cursor_does_not_hold_the_filtered_targets_primary_key(app: Bast) -> None:
    import base64
    import json

    from bast.search.results import cursor_key
    from bast.search.terms import parse_terms

    org, ada, bob, _ = await _world()
    page = await _search(org, customer=uid(ada), first=1)
    assert page.next_cursor is not None
    cursor = page.next_cursor
    key = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))["k"]
    terms = parse_terms("late fee")
    guesses = {n for n in range(1, 1000) if cursor_key("Deal", terms, {"customer_id": str(n)}, []) == key}
    assert guesses == set()  # no primary key reproduces it
    rest = await _search(org, customer=uid(ada), first=1, after=cursor)
    assert len(rest.hits) == 1
    with pytest.raises(InvalidInput):  # the cursor still belongs to its own filters
        await _search(org, customer=uid(bob), first=1, after=cursor)
