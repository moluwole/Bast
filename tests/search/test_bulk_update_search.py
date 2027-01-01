"""`Query.update()` on a searchable model (17tnw2bv7wd): refused when its values touch a field the search entry holds
(text, filters, facets), since one statement does not say which entries to rewrite; allowed, with no reindex warning,
when they touch none (tests/apps/searchshop.py)."""

import logging
from typing import Any

import pytest
from sqlalchemy import select

from bast import Bast
from bast._context import context, system
from bast.errors import ConfigurationError
from bast.organizations import Organization
from bast.search.tables import entries

SYSTEM = system("test")


def shop() -> Any:
    import tests.apps.searchshop as module

    return module


async def make_contract(title: str) -> tuple[int, int, int]:
    async with context(actor=SYSTEM, org=None):
        org = Organization(name="acme", slug="acme")
        await org.save()
    async with context(actor=SYSTEM, org=org.id):
        customer = shop().Customer(name="Ada")
        await customer.save()
        contract = shop().Contract(title=title, customer=customer)
        await contract.save()
        return org.id, customer.id, contract.id


@pytest.mark.parametrize(
    ("name", "value"),
    [("title", "New"), ("body", "New"), ("status", "signed"), ("customer_id", 1)],
)
async def test_values_in_the_search_entry_are_refused(searchshop: Bast, name: str, value: Any) -> None:
    org, _, contract_id = await make_contract("Lease renewal")
    async with context(actor=SYSTEM, org=org):
        with pytest.raises(ConfigurationError, match=f"Contract.{name} is in its search entry"):
            await shop().Contract.where(id=contract_id).update(**{name: value})


async def test_other_values_update_without_a_reindex_warning(
    searchshop: Bast, caplog: pytest.LogCaptureFixture
) -> None:
    org, _, contract_id = await make_contract("Lease renewal")
    with caplog.at_level(logging.WARNING, logger="bast.search"):
        async with context(actor=SYSTEM, org=org):
            assert await shop().Contract.where(id=contract_id).update(internal_note="call back") == 1
    assert [r for r in caplog.records if r.name.startswith("bast.search")] == []
    async with searchshop.database.engine.connect() as conn:
        texts = (await conn.execute(select(entries.c.text_1))).scalars().all()
    assert texts == ["Lease renewal"]
