"""`Query.update()` invalidates its model's cache tag, as a save does (17tnw2bv7wd): the statement changes rows
the session never loaded, so the tag goes in every organization."""

import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from bast import Bast, Model
from bast._context import context
from bast.cache import cache
from bast.database import engine as bast_db
from bast.errors import InvalidInput
from bast.models import registry
from tests.conftest import ALL_FEATURES
from tests.support.cache_app import SYSTEM, make_org, settings_for

pytestmark = pytest.mark.filterwarnings("ignore:This declarative base already contains a class")


@pytest.fixture
async def note(tmp_path: Path) -> AsyncIterator[type[Model]]:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class BuNote(Model):
            text: str

        sys.modules.pop("tests.apps.cacheshop", None)
        built = Bast(modules=["tests.apps.cacheshop"], features=(*ALL_FEATURES, "cache"), settings=settings_for(tmp_path))
        engine = built.database.engine
        try:
            async with engine.begin() as conn:
                await conn.run_sync(registry.metadata.create_all)
            yield BuNote
        finally:
            async with engine.begin() as conn:
                await conn.run_sync(registry.metadata.drop_all)
            await engine.dispose()
            bast_db.reset()


async def remember_in(org: int, key: str, tags: tuple[Any, ...]) -> None:
    async with context(actor=SYSTEM, org=org):
        assert await cache.set(key, org, ttl=60, tags=tags)


async def cached_in(org: int, key: str) -> object:
    async with context(actor=SYSTEM, org=org):
        return await cache.get(key)


async def test_an_update_invalidates_its_model_tag(note: type[Model]) -> None:
    org = await make_org("one")
    async with context(actor=SYSTEM, org=org):
        await note(text="a").save()
    await remember_in(org, "notes", (note,))
    async with context(actor=SYSTEM, org=org):
        assert await note.query().update(text="b") == 1
    assert await cached_in(org, "notes") is None


async def test_a_refused_update_leaves_the_cache_alone(note: type[Model]) -> None:
    org = await make_org("one")
    await remember_in(org, "notes", (note,))
    with pytest.raises(InvalidInput):
        async with context(actor=SYSTEM, org=org):
            await note.query().update(id=5)
    assert await cached_in(org, "notes") == org
