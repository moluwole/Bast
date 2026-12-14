"""Indexing in the same transaction: a searchable record's text is written to `search_entries` by a flush listener,
in the transaction that changes the record (tests/apps/searchshop.py)."""

import logging
from collections.abc import Generator
from contextlib import contextmanager
from typing import Any

import pytest
from sqlalchemy import event, select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine

from bast import Bast
from bast._context import context, system
from bast.database.dialect import dialect_name
from bast.hooks import get_hooks
from bast.organizations import Organization
from bast.search.indexing import TEXT_ALL_DIALECTS
from bast.search.tables import entries

SYSTEM = system("test")


def engine_of(app: Bast) -> AsyncEngine:
    return app.database.engine


def shop() -> Any:
    """The searchshop module (imported by the app the `searchshop` fixture built)."""
    import tests.apps.searchshop as module

    return module


async def make_org(name: str) -> int:
    async with context(actor=SYSTEM, org=None):
        org = Organization(name=name, slug=name)
        await org.save()
        return org.id


async def make_contract(org: int, title: str, body: str | None = None, **fields: Any) -> int:
    async with context(actor=SYSTEM, org=org):
        customer = shop().Customer(name="Ada")
        await customer.save()
        contract = shop().Contract(title=title, body=body, customer=customer, **fields)
        await contract.save()
        return contract.id


async def update_contract(org: int, contract_id: int, **fields: Any) -> None:
    async with context(actor=SYSTEM, org=org):
        contract = await shop().Contract.find_or_fail(contract_id)
        for name, value in fields.items():
            setattr(contract, name, value)
        await contract.save()


async def rows(app: Bast, model: str = "Contract") -> list[Any]:
    async with engine_of(app).connect() as conn:
        result = await conn.execute(select(entries).where(entries.c.model == model).order_by(entries.c.record_id))
        return list(result.mappings())


@contextmanager
def search_statements(app: Bast) -> Generator[list[str]]:
    """The SQL statements naming `search_entries` the app's engine runs inside the block."""
    seen: list[str] = []

    def before(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        if "search_entries" in statement:
            seen.append(statement)

    sync = engine_of(app).sync_engine
    event.listen(sync, "before_cursor_execute", before)
    try:
        yield seen
    finally:
        event.remove(sync, "before_cursor_execute", before)


async def test_created_record_is_indexed(searchshop: Bast) -> None:
    org = await make_org("acme")
    contract_id = await make_contract(org, "Lease renewal", "The late fee is waived")
    [row] = await rows(searchshop)
    assert row["record_id"] == contract_id
    assert (row["source"], row["passage"]) == ("", 0)
    assert (row["text_1"], row["text_2"], row["text_3"], row["text_4"]) == (
        "Lease renewal", "The late fee is waived", None, None,
    )  # fmt: skip
    async with engine_of(searchshop).connect() as conn:
        if dialect_name(conn) in TEXT_ALL_DIALECTS:  # what MySQL, MariaDB and SQL Server match on
            joined = await conn.scalar(text("SELECT text_all FROM search_entries"))
            assert joined == "Lease renewal\nThe late fee is waived"


async def test_rolled_back_create_never_indexed(searchshop: Bast) -> None:
    org = await make_org("acme")
    with pytest.raises(RuntimeError, match="after the write"):
        async with context(actor=SYSTEM, org=org):
            customer = shop().Customer(name="Ada")
            await customer.save()
            await shop().Contract(title="Lease renewal", customer=customer).save()
            raise RuntimeError("after the write")
    assert await rows(searchshop) == []


async def test_update_rewrites_entry(searchshop: Bast) -> None:
    org = await make_org("acme")
    contract_id = await make_contract(org, "Lease renewal", "old body")
    await update_contract(org, contract_id, body="new body")
    [row] = await rows(searchshop)
    assert (row["record_id"], row["text_1"], row["text_2"]) == (contract_id, "Lease renewal", "new body")


async def test_update_of_unsearched_field_writes_nothing(searchshop: Bast) -> None:
    org = await make_org("acme")
    contract_id = await make_contract(org, "Lease renewal", "body")
    with search_statements(searchshop) as seen:
        await update_contract(org, contract_id, status="signed", internal_note="call back")
    assert seen == []
    with search_statements(searchshop) as seen:  # the counter does see the indexer's statements
        await update_contract(org, contract_id, title="Lease renewal 2027")
    assert seen


async def test_delete_removes_entry(searchshop: Bast) -> None:
    org = await make_org("acme")
    kept = await make_contract(org, "Kept")
    gone = await make_contract(org, "Gone")
    async with context(actor=SYSTEM, org=org):
        contract = await shop().Contract.find_or_fail(gone)
        await contract.delete()
    assert [row["record_id"] for row in await rows(searchshop)] == [kept]


async def test_all_empty_fields_no_entry(searchshop: Bast) -> None:
    org = await make_org("acme")
    contract_id = await make_contract(org, "", None)
    assert await rows(searchshop) == []
    await update_contract(org, contract_id, body="now it says something")
    [row] = await rows(searchshop)
    assert (row["record_id"], row["text_1"], row["text_2"]) == (contract_id, None, "now it says something")
    await update_contract(org, contract_id, body="")  # empty again: the entry goes
    assert await rows(searchshop) == []


async def test_entry_carries_organization(searchshop: Bast) -> None:
    org = await make_org("acme")
    await make_contract(org, "Lease renewal")
    [row] = await rows(searchshop)
    assert row["organization_id"] == org
    async with context(actor=SYSTEM, org=None):
        article = shop().Article(title="Release notes", body="What changed")
        await article.save()
    [global_row] = await rows(searchshop, "Article")
    assert global_row["record_id"] == article.id
    assert global_row["organization_id"] is None
    # One weight class: both fields in text_1, a line apart.
    assert (global_row["text_1"], global_row["text_2"]) == ("Release notes\nWhat changed", None)


async def test_bulk_update_warns(searchshop: Bast, caplog: pytest.LogCaptureFixture) -> None:
    org = await make_org("acme")
    contract_id = await make_contract(org, "Lease renewal")
    model = shop().Contract
    with caplog.at_level(logging.WARNING, logger="bast.search"):
        async with context(actor=SYSTEM, org=org) as ctx:
            await ctx.session.execute(update(model).where(model.id == contract_id).values(title="Changed in bulk"))
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING and r.name.startswith("bast.search")]
    assert len(warnings) == 1
    assert "panther search:reindex" in warnings[0].getMessage()
    assert "Contract" in warnings[0].getMessage()
    [row] = await rows(searchshop)
    assert row["text_1"] == "Lease renewal"  # not indexed: the reindex command fixes it


async def test_hidden_values_never_stored(searchshop: Bast) -> None:
    org = await make_org("acme")
    await make_contract(org, "Lease renewal", "body", internal_note="zebra-secret-4921")
    async with engine_of(searchshop).connect() as conn:
        result = await conn.execute(text("SELECT * FROM search_entries"))
        stored = [str(value) for row in result for value in row]
    assert stored
    assert not any("zebra" in value or "4921" in value for value in stored)


async def test_memory_backend_notes_changes_for_after_commit(searchshop: Bast) -> None:
    # Imported here: `bast.search.runtime` the submodule, imported at collection, would shadow `bast.search.runtime`
    # the function for test modules collected after this one.
    from bast.search.runtime import SearchRuntime

    get_hooks().search = SearchRuntime(backend="memory", language="english")
    org = await make_org("acme")
    async with context(actor=SYSTEM, org=org) as ctx:
        customer = shop().Customer(name="Ada")
        await customer.save()
        contract = shop().Contract(title="Lease renewal", body="body", customer=customer)
        await contract.save()
        await contract.delete()
        changes = list(ctx.search_changes)
    assert [(op, model, record_id) for op, model, record_id, _ in changes] == [
        ("write", "Contract", contract.id), ("delete", "Contract", contract.id),
    ]  # fmt: skip
    values = changes[0][3]
    assert values is not None
    assert (values["text_1"], values["text_2"], values["organization_id"]) == ("Lease renewal", "body", org)
    assert await rows(searchshop) == []  # nothing written to the database's table
