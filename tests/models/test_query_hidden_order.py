"""`paginate()` never orders by a hidden field (17tnw2bwhac).

A cursor carries the sort values of the page's last record, readable by whoever holds it, so a hidden field would reach
the client through it. The rule is the same for every model, one whose cursors are sealed (a public id) too. `get()`,
`first()` and `page()` send no sort value, so they still take one.
"""

from collections.abc import Iterator
from typing import Any
from uuid import UUID, uuid4

import pytest

from bast import Model, SoftDelete, field
from bast._context import context, system
from bast.database import Database
from bast.errors import ConfigurationError
from bast.models import registry
from tests.conftest import ALL_FEATURES

pytestmark = pytest.mark.filterwarnings("ignore:This declarative base already contains a class")

SYSTEM = system("test")


@pytest.fixture
def models() -> Iterator[tuple[Any, Any]]:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class HoPlain(SoftDelete):
            title: str = field(max_length=50)
            secret: str = field(default="", max_length=50, hidden=True)

            class Meta:
                global_model = True

        class HoSealed(Model):
            title: str = field(max_length=50)
            secret: str = field(default="", max_length=50, hidden=True)
            uid: UUID = field(unique=True, default=uuid4, read_only=True)

            class Meta:
                global_model = True
                public_id = "uid"

        registry.configure(features=frozenset(ALL_FEATURES))
        yield HoPlain, HoSealed


@pytest.mark.parametrize("fields", [("secret",), ("-secret",), ("title", "secret")])
async def test_paginate_refuses_a_hidden_field(models: tuple[Any, Any], database: Database, fields: tuple[str, ...]) -> None:
    for model in models:
        async with context(actor=SYSTEM, org=None):
            with pytest.raises(ConfigurationError, match=rf"{model.__name__}\.secret is hidden: paginate\(\) cannot order by it"):
                await model.query().order_by(*fields).paginate()  # refused with no row to show, too


async def test_paginate_refuses_is_deleted(models: tuple[Any, Any], database: Database) -> None:
    async with context(actor=SYSTEM, org=None):
        with pytest.raises(ConfigurationError, match=r"HoPlain\.is_deleted is hidden: paginate\(\) cannot order by it"):
            await models[0].with_deleted().order_by("is_deleted").paginate()


async def test_the_other_ways_to_read_still_order_by_it(models: tuple[Any, Any], database: Database) -> None:
    plain, _ = models
    async with context(actor=SYSTEM, org=None):
        for title, secret in (("a", "2"), ("b", "3"), ("c", "1")):
            await plain(title=title, secret=secret).save()
        query = plain.query().order_by("-secret")
        assert [r.title for r in await query.get()] == ["b", "a", "c"]
        assert (await query.first_or_fail()).title == "b"
        assert [r.title for r in (await query.page(1, 2)).items] == ["b", "a"]
        assert [r.title for r in (await plain.query().order_by("title").paginate(first=2)).items] == ["a", "b"]
