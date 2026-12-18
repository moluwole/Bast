"""Soft delete (17tnw2bu95x): a `SoftDelete` model's deleted rows are hidden from every scoped read.

The filter lives in `Query._scoped_conditions`, next to the organization filter, so `where`, `get`, `find`, `count`,
`aggregate`, `paginate`, public-id lookups and both relation loaders (`related()` and `load_related`, which build
their own selects from it) all leave deleted rows out. `with_deleted()` and `only_deleted()` opt in; `alive()` is
the default. A row is deleted here by writing `is_deleted` straight to the database.
"""

import uuid
from collections.abc import Iterator
from decimal import Decimal
from typing import Any

import pytest
import sqlalchemy as sa
from pydantic import ValidationError

from bast import HasMany, Model, SoftDelete, TestFlag, field
from bast._context import Actor, context, system
from bast.database import Database
from bast.errors import ConfigurationError, NotFound
from bast.models import registry
from bast.models.aggregate import Count, Sum
from bast.models.persistence import load_related
from bast.models.query import Query
from bast.models.soft_delete import is_soft_delete
from bast.organizations import Organization
from bast.policies import scope
from bast.settings import DEFAULT_DELETE_MODE, Settings
from tests.conftest import ALL_FEATURES

pytestmark = pytest.mark.filterwarnings("ignore:This declarative base already contains a class")

ALL = frozenset(ALL_FEATURES)
SYSTEM = system("test")
USER = Actor(type="user", id="1", roles=frozenset())


@pytest.fixture
def models() -> Iterator[dict[str, Any]]:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class SdShop(SoftDelete):
            name: str = field(max_length=50)
            products: HasMany["SdProduct"]

            class Meta:
                global_model = True

        class SdProduct(SoftDelete):
            name: str = field(max_length=50)
            price: Decimal = Decimal("1")
            shop: SdShop | None

            class Meta:
                global_model = True

        class SdTicket(SoftDelete):
            uid: uuid.UUID = field(unique=True, default=uuid.uuid4, read_only=True)
            title: str = field(max_length=50)

            class Meta:
                global_model = True
                public_id = "uid"

        class SdBranch(SoftDelete):
            name: str = field(max_length=50)

        class SdPlain(Model):
            name: str = field(max_length=50)

            class Meta:
                global_model = True

        class SdFlagged(TestFlag):
            name: str = field(max_length=50)

            class Meta:
                global_model = True

        class SdBase(SoftDelete, TestFlag, Model, abstract=True):
            pass

        class SdBoth(SdBase):
            name: str = field(max_length=50)

            class Meta:
                global_model = True

        registry.configure(features=ALL)
        yield {"both": SdBoth, "shop": SdShop, "product": SdProduct, "ticket": SdTicket, "plain": SdPlain, "flagged": SdFlagged, "branch": SdBranch}


async def _mark_deleted(model: type[Model], *ids: int) -> None:
    """Delete rows the way a soft delete leaves them, straight in the database."""
    table = model.__table__
    async with context(actor=SYSTEM, org=None) as ctx:
        await ctx.session.execute(sa.update(table).where(table.c.id.in_(ids)).values(is_deleted=True))


async def _products(models: dict[str, Any], *names: str, shop_id: int | None = None) -> list[int]:
    product = models["product"]
    async with context(actor=SYSTEM, org=None):
        made = [product(name=name, price=Decimal("2"), shop_id=shop_id) for name in names]
        for record in made:
            await record.save()
        return [record.id for record in made]


def _names(records: list[Any]) -> list[str]:
    return sorted(record.name for record in records)


async def test_deleted_rows_are_hidden_from_where_get_find_count_aggregate_paginate(
    models: dict[str, Any], database: Database
) -> None:
    product = models["product"]
    _, gone, _ = await _products(models, "kept", "gone", "also kept")
    await _mark_deleted(product, gone)
    async with context(actor=SYSTEM, org=None):
        assert _names(await product.query().get()) == ["also kept", "kept"]
        assert _names(await product.where(name="gone").get()) == []
        assert await product.find(gone) is None
        assert await product.where(id=gone).first() is None
        assert await product.query().count() == 2
        assert await product.query().aggregate(n=Count(), total=Sum("price")).get() == [
            {"n": 2, "total": Decimal("4")}
        ]
        assert _names((await product.query().paginate(first=10)).items) == ["also kept", "kept"]


async def test_deleted_rows_are_hidden_from_find_by_public_id_and_load_record(
    models: dict[str, Any], database: Database
) -> None:
    from bast.models.ids import load_record

    ticket = models["ticket"]
    async with context(actor=SYSTEM, org=None):
        record = ticket(title="old")
        await record.save()
        uid = record.uid
    await _mark_deleted(ticket, record.id)
    async with context(actor=SYSTEM, org=None):
        assert await ticket.find_by_public_id(uid) is None
        with pytest.raises(NotFound):
            await load_record(ticket, uid)


async def test_has_many_hides_deleted_children(models: dict[str, Any], database: Database) -> None:
    shop, product = models["shop"], models["product"]
    async with context(actor=SYSTEM, org=None):
        record = shop(name="corner")
        await record.save()
    _, gone = await _products(models, "kept", "gone", shop_id=record.id)
    await _mark_deleted(product, gone)
    async with context(actor=SYSTEM, org=None):
        loaded = await shop.find_or_fail(record.id)
        assert _names(await loaded.related("products")) == ["kept"]
        assert [_names(children) for children in await load_related([loaded], "products")] == [["kept"]]


async def test_belongs_to_to_a_deleted_parent_loads_none(models: dict[str, Any], database: Database) -> None:
    shop, product = models["shop"], models["product"]
    async with context(actor=SYSTEM, org=None):
        parent = shop(name="closed")
        await parent.save()
    (child_id,) = await _products(models, "orphan", shop_id=parent.id)
    await _mark_deleted(shop, parent.id)
    async with context(actor=SYSTEM, org=None):
        child = await product.find_or_fail(child_id)
        assert child.shop_id == parent.id  # the row still points at its parent
        assert await child.related("shop") is None
        assert await load_related([child], "shop") == [None]


async def test_with_deleted_includes_and_only_deleted_selects(models: dict[str, Any], database: Database) -> None:
    product = models["product"]
    _, gone = await _products(models, "kept", "gone")
    await _mark_deleted(product, gone)
    async with context(actor=SYSTEM, org=None):
        assert _names(await product.with_deleted().get()) == ["gone", "kept"]
        assert _names(await product.only_deleted().get()) == ["gone"]
        assert await product.only_deleted().count() == 1
        assert _names(await product.query().with_deleted().where(name="gone").get()) == ["gone"]
        assert _names(await product.where(name="gone").only_deleted().get()) == ["gone"]
        # every clone carries the choice
        narrowed = product.with_deleted().where(price=Decimal("2")).order_by("-name").limit(5)
        assert [record.name for record in await narrowed.get()] == ["kept", "gone"]
        assert _names(await product.with_deleted().where(id=gone).get()) == ["gone"]
        # and can be undone
        assert _names(await product.with_deleted().alive().get()) == ["kept"]
        assert _names(await product.only_deleted().with_deleted().get()) == ["gone", "kept"]


async def test_alive_is_the_default(models: dict[str, Any], database: Database) -> None:
    product = models["product"]
    _, gone = await _products(models, "kept", "gone")
    await _mark_deleted(product, gone)
    async with context(actor=SYSTEM, org=None):
        assert isinstance(product.alive(), Query)
        assert _names(await product.alive().get()) == _names(await product.query().get()) == ["kept"]
        assert _names(await product.query().alive().get()) == ["kept"]


async def test_the_filter_applies_to_a_system_actor(models: dict[str, Any], database: Database) -> None:
    product = models["product"]
    _, gone = await _products(models, "kept", "gone")
    await _mark_deleted(product, gone)
    for actor in (SYSTEM, USER):
        async with context(actor=actor, org=None):
            assert _names(await product.query().get()) == ["kept"]


def test_deleted_row_queries_on_a_plain_model_are_refused(models: dict[str, Any]) -> None:
    plain = models["plain"]
    message = "SdPlain has no soft delete: inherit bast.SoftDelete"
    with pytest.raises(ConfigurationError, match=message):
        plain.query().with_deleted()
    with pytest.raises(ConfigurationError, match=message):
        plain.where(name="x").only_deleted()
    assert isinstance(plain.query().alive(), Query)  # a no-op
    assert not is_soft_delete(plain)
    assert is_soft_delete(models["product"])
    assert not hasattr(plain, "with_deleted")


def test_is_deleted_is_not_null_with_false_default_and_hidden_read_only(models: dict[str, Any]) -> None:
    product = models["product"]
    column = product.__table__.c["is_deleted"]
    assert not column.nullable
    assert column.server_default is not None
    spec = product.__bast__.fields["is_deleted"]
    assert spec.read_only and spec.hidden
    assert product(name="new").is_deleted is False
    assert "is_deleted" not in product.output_model().model_fields


async def test_a_new_row_gets_the_false_server_default(models: dict[str, Any], database: Database) -> None:
    """A row inserted outside Bast (or already there when the mixin is added) is live."""
    product = models["product"]
    table = product.__table__
    async with context(actor=SYSTEM, org=None) as ctx:
        await ctx.session.execute(
            sa.text(f"INSERT INTO {table.name} (name, price) VALUES ('raw', 1)")
        )
    async with context(actor=SYSTEM, org=None):
        assert _names(await product.query().get()) == ["raw"]


async def test_test_flag_adds_a_writable_is_test(models: dict[str, Any], database: Database) -> None:
    flagged = models["flagged"]
    spec = flagged.__bast__.fields["is_test"]
    assert not spec.read_only and not spec.hidden
    column = flagged.__table__.c["is_test"]
    assert not column.nullable and column.server_default is not None
    assert TestFlag.__test__ is False
    assert not is_soft_delete(flagged)
    async with context(actor=SYSTEM, org=None):
        record = flagged(name="sample", is_test=True)
        await record.save()
        assert flagged(name="real").is_test is False
        assert [r.is_test for r in await flagged.where(is_test=True).get()] == [True]


async def test_composed_mixins_keep_both_columns_and_defaults(models: dict[str, Any], database: Database) -> None:
    both = models["both"]
    table = both.__table__
    for name in ("is_deleted", "is_test"):
        assert not table.c[name].nullable and table.c[name].server_default is not None
    assert is_soft_delete(both)
    async with context(actor=SYSTEM, org=None) as ctx:
        await ctx.session.execute(sa.text(f"INSERT INTO {table.name} (name) VALUES ('raw')"))
    async with context(actor=SYSTEM, org=None):
        assert [(r.name, r.is_test) for r in await both.query().get()] == [("raw", False)]


def test_delete_mode_defaults_to_the_constant_reads_env_and_refuses_other_values(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DELETE_MODE", raising=False)
    assert Settings().delete_mode == DEFAULT_DELETE_MODE
    monkeypatch.setenv("DELETE_MODE", "soft")
    assert Settings().delete_mode == "soft"
    monkeypatch.setenv("DELETE_MODE", "hard")
    assert Settings().delete_mode == "hard"
    monkeypatch.setenv("DELETE_MODE", "never")
    with pytest.raises(ValidationError):
        Settings()


async def _org(slug: str) -> int:
    async with context(actor=SYSTEM, org=None):
        org = Organization(name=slug, slug=slug)
        await org.save()
        return org.id


async def test_a_tenant_model_applies_both_the_organization_and_the_deleted_filter(
    models: dict[str, Any], database: Database
) -> None:
    branch = models["branch"]
    mine, theirs = await _org("mine"), await _org("theirs")
    ids: dict[str, int] = {}
    for org, names in ((mine, ("kept", "gone")), (theirs, ("other kept", "other gone"))):
        async with context(actor=SYSTEM, org=org):
            for name in names:
                record = branch(name=name)
                await record.save()
                ids[name] = record.id
    await _mark_deleted(branch, ids["gone"], ids["other gone"])
    async with context(actor=USER, org=mine):
        assert _names(await branch.query().get()) == ["kept"]
        assert await branch.query().count() == 1
        assert _names(await branch.with_deleted().get()) == ["gone", "kept"]
        assert _names(await branch.only_deleted().get()) == ["gone"]
        assert await branch.find(ids["other kept"]) is None


async def test_a_scope_returning_with_deleted_does_not_widen_the_filter(
    models: dict[str, Any], database: Database
) -> None:
    product = models["product"]

    @scope(product)
    def everything(actor: Actor, query: Query[Any]) -> Query[Any]:
        return query.with_deleted()

    _, gone = await _products(models, "kept", "gone")
    await _mark_deleted(product, gone)
    async with context(actor=USER, org=None):
        assert _names(await product.query().get()) == ["kept"]
        assert await product.query().count() == 1
        assert await product.find(gone) is None
