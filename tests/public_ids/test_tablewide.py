"""A public id is unique across the whole table, on tenant models too, and always read_only."""

from collections.abc import AsyncIterator
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from sqlalchemy import UniqueConstraint

from bast import Model, field
from bast._context import context
from bast.errors import ConfigurationError, InvalidInput
from bast.models import registry
from bast.testing import TestClient
from tests.conftest import ALL_FEATURES
from tests.support.public_ids import SYSTEM, make_member, public_shop
from tests.support.shop_models import Customer

ALL = frozenset(ALL_FEATURES)


def test_a_public_id_that_is_not_read_only_is_refused() -> None:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class Loose(Model):
            uid: UUID = field(unique=True, default=uuid4)

            class Meta:
                global_model = True
                public_id = "uid"

        del Loose  # registered when declared
        with pytest.raises(ConfigurationError, match="a public id must be read_only"):
            registry.configure(features=ALL)
    registry.configure(features=ALL)
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class Loose2(Model):
            uid: UUID = field(unique=True, default=uuid4)

            class Meta:
                global_model = True

        del Loose2  # registered when declared
        with pytest.raises(ConfigurationError, match="a public id must be read_only"):
            registry.configure(features=ALL, public_ids="uid")
    registry.configure(features=ALL)


def test_the_generated_public_id_is_accepted() -> None:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class Plain(Model):
            name: str

            class Meta:
                global_model = True

        registry.configure(features=ALL, public_ids="uid")
        try:
            assert Plain.__bast__.public_id == "uid"
        finally:
            registry.configure(features=ALL)


def _key_columns(table_name: str) -> list[list[str]]:
    table = registry.metadata.tables[table_name]
    keys: list[list[str]] = []
    for item in table.constraints:
        if isinstance(item, UniqueConstraint):
            keys.append([column.name for column in item.columns])
    for index in table.indexes:
        if index.unique:
            keys.append([column.name for column in index.columns])
    keys.extend([column.name] for column in table.columns if column.unique)
    return keys


def test_every_public_id_is_unique_across_the_table() -> None:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class AbBase(Model, abstract=True):
            uid: UUID = field(unique=True, default=uuid4, read_only=True)

        class Inherited(AbBase):
            name: str = field(max_length=10)

        class Slugged(Model):
            slug: str = field(max_length=40, unique=True, read_only=True, default=lambda: uuid4().hex)
            name: str = field(max_length=10)

            class Meta:
                public_id = "slug"

        class Coded(Model):
            code: str = field(max_length=20, unique=True)

        registry.configure(features=ALL, public_ids="uid")
        try:
            checked = 0
            for model in registry.models.values():
                public = model.__bast__.public_id
                if public is None or not hasattr(model, "__table__"):  # unmapped: its feature is off
                    continue
                checked += 1
                keys = _key_columns(model.__table__.name)
                assert [public] in keys, model
                assert not any(public in key and len(key) > 1 for key in keys), model
                assert f"uq_{model.__table__.name}_{public}" in {item.name for item in model.__table__.constraints}
            assert checked > 5
            assert Inherited.__bast__.tenant and Slugged.__bast__.tenant
            assert Slugged.__bast__.public_id == "slug" and Inherited.__bast__.public_id == "uid"
            # Another unique field keeps its per-organization key.
            assert ["organization_id", "code"] in _key_columns(Coded.__table__.name)
        finally:
            registry.configure(features=ALL)


def test_other_unique_fields_stay_unique_per_organization() -> None:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class Account(Model):
            code: str = field(max_length=20, unique=True)

        registry.configure(features=ALL)
        names = {c.name for c in Account.__table__.constraints}
        assert f"uq_{Account.__table__.name}_organization_id_code" in names
        assert [["organization_id", "code"]] == [k for k in _key_columns(Account.__table__.name) if "code" in k]


@pytest.fixture
async def client(tmp_path: Path) -> AsyncIterator[TestClient]:
    async with public_shop(tmp_path) as app, TestClient(app) as running:
        yield running


async def test_the_database_refuses_a_public_id_repeated_in_another_organization(client: TestClient) -> None:
    mine = await make_member("one@shop.io")
    theirs = await make_member("two@shop.io")
    taken = uuid4()
    async with context(actor=SYSTEM, org=mine.org.id):
        await Customer(name="Ada", email="a@x.io", uid=taken).save()  # pyright: ignore[reportCallIssue]
    with pytest.raises(InvalidInput, match="conflicts with existing data"):
        async with context(actor=SYSTEM, org=theirs.org.id):
            await Customer(name="Bob", email="b@x.io", uid=taken).save()  # pyright: ignore[reportCallIssue]
    with pytest.raises(InvalidInput, match="conflicts with existing data"):
        async with context(actor=SYSTEM, org=mine.org.id):
            await Customer(name="Cy", email="c@x.io", uid=taken).save()  # pyright: ignore[reportCallIssue]
