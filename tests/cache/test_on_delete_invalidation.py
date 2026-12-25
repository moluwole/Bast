"""Deleting a record whose model others reference with `on_delete` invalidates those models' tags too (ticket
17tnw2bu798): the action changes their rows without the session writing them. Across organizations for a global
parent, whose children may be in any organization; in the parent's organization for a tenant parent."""

import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.exc import PendingRollbackError

from bast import Bast, Model, field
from bast._context import context
from bast.cache import cache
from bast.database import engine as bast_db
from bast.errors import InvalidInput
from bast.models import registry
from tests.conftest import ALL_FEATURES
from tests.support.cache_app import SYSTEM, make_org, settings_for

pytestmark = pytest.mark.filterwarnings("ignore:This declarative base already contains a class")


class Shapes:
    def __init__(self) -> None:
        class CoAuthor(Model):
            name: str

            class Meta:
                global_model = True

        class CoNote(Model):  # a tenant child of a global parent
            text: str
            author: CoAuthor | None = field(on_delete="set_null")

        class CoBook(Model):  # a tenant parent
            title: str

        class CoPage(Model):
            text: str
            book: CoBook | None = field(on_delete="cascade")

        class CoLine(Model):  # a grandchild, through the cascade
            text: str
            page: CoPage | None = field(on_delete="cascade")

        class CoSlip(Model):  # points at the book with no action, so the book cannot be deleted
            text: str
            book: CoBook | None

        self.Slip = CoSlip
        self.Author, self.Note, self.Book, self.Page, self.Line = CoAuthor, CoNote, CoBook, CoPage, CoLine


@pytest.fixture
async def m(tmp_path: Path) -> AsyncIterator[Shapes]:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]
        shapes = Shapes()
        sys.modules.pop("tests.apps.cacheshop", None)
        built = Bast(modules=["tests.apps.cacheshop"], features=(*ALL_FEATURES, "cache"), settings=settings_for(tmp_path))
        engine = built.database.engine
        try:
            async with engine.begin() as conn:
                await conn.run_sync(registry.metadata.create_all)
            yield shapes
        finally:
            async with engine.begin() as conn:
                await conn.run_sync(registry.metadata.drop_all)
            await engine.dispose()
            bast_db.reset()


async def remember_in(org: int | None, key: str, tags: tuple[Any, ...]) -> None:
    async with context(actor=SYSTEM, org=org):
        assert await cache.set(key, org or 0, ttl=60, tags=tags)


async def cached_in(org: int | None, key: str) -> object:
    async with context(actor=SYSTEM, org=org):
        return await cache.get(key)


async def test_deleting_a_global_parent_invalidates_its_referrers_in_every_organization(m: Shapes) -> None:
    one, two = await make_org("one"), await make_org("two")
    async with context(actor=SYSTEM, org=None):
        author = m.Author(name="ada")
        await author.save()
    for org in (one, two):
        async with context(actor=SYSTEM, org=org):
            await m.Note(text="n", author_id=author.id).save()
        await remember_in(org, "notes", (m.Note,))
    async with context(actor=SYSTEM, org=one):
        await (await m.Author.find_or_fail(author.id)).delete()
    for org in (one, two):
        assert await cached_in(org, "notes") is None


async def test_deleting_a_tenant_parent_invalidates_its_referrers_in_its_organization(m: Shapes) -> None:
    one, two = await make_org("one"), await make_org("two")
    async with context(actor=SYSTEM, org=one):
        book = m.Book(title="b")
        await book.save()
        page = m.Page(text="p", book_id=book.id)
        await page.save()
        await m.Line(text="l", page_id=page.id).save()
    for org in (one, two):
        await remember_in(org, "pages", (m.Page,))
        await remember_in(org, "lines", (m.Line,))
    async with context(actor=SYSTEM, org=one):
        await (await m.Book.find_or_fail(book.id)).delete()
    assert await cached_in(one, "pages") is None
    assert await cached_in(one, "lines") is None  # the cascade's own referrers
    assert await cached_in(two, "pages") == two
    assert await cached_in(two, "lines") == two


async def test_a_delete_refused_because_a_row_points_at_the_record_invalidates_nothing(m: Shapes) -> None:
    one = await make_org("one")
    async with context(actor=SYSTEM, org=one):
        book = m.Book(title="b")
        await book.save()
        await m.Slip(text="s", book_id=book.id).save()
    await remember_in(one, "books", (m.Book,))
    with pytest.raises(PendingRollbackError):  # a caught refusal still needs the rollback
        async with context(actor=SYSTEM, org=one) as ctx:
            found = await m.Book.find_or_fail(book.id)
            with pytest.raises(InvalidInput, match="still referenced"):
                await found.delete()
            assert ctx.invalidates == set()  # nor would a commit clear one
    assert await cached_in(one, "books") == one
