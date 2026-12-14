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
from bast.search._runtime import SearchRuntime
from bast.search.drivers import Entry, EntryKey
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
    get_hooks().search = SearchRuntime(backend="memory", language="english")
    org = await make_org("acme")
    async with context(actor=SYSTEM, org=org) as ctx:
        customer = shop().Customer(name="Ada")
        await customer.save()
        contract = shop().Contract(title="Lease renewal", body="body", customer=customer)
        await contract.save()
        await contract.delete()
        changes = list(ctx.search_changes)
    assert changes == [
        Entry(
            model="Contract",
            record_id=contract.id,
            organization_id=org,
            texts=("Lease renewal", "body", None, None),
            values={"status": "open", "customer_id": customer.id},
        ),
        EntryKey("Contract", contract.id),
    ]
    assert await rows(searchshop) == []  # nothing written to the database's table


@contextmanager
def overlapping_index_writes(app: Bast, writers: int) -> Generator[None]:
    """Each connection of the app's engine, after its first statement naming `search_entries`, waits (at most 2 s)
    until `writers` connections have run theirs: their index writes overlap, as two requests' would."""
    import asyncio

    from sqlalchemy.util import await_only

    arrived: set[int] = set()
    everyone = asyncio.Event()

    async def wait() -> None:
        try:
            await asyncio.wait_for(everyone.wait(), timeout=2)
        except TimeoutError:
            pass

    def after(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        if "search_entries" not in statement or id(conn) in arrived:
            return
        arrived.add(id(conn))
        if len(arrived) >= writers:
            everyone.set()
        await_only(wait())

    sync = engine_of(app).sync_engine
    event.listen(sync, "after_cursor_execute", after)
    try:
        yield
    finally:
        event.remove(sync, "after_cursor_execute", after)


async def test_overlapping_creates_never_deadlock(searchshop: Bast) -> None:
    """Two requests creating records of one searchable model at once both commit. On MySQL and MariaDB a delete
    of the new record's (absent) entry before its insert took a gap lock, and the two inserts deadlocked (1213)."""
    import asyncio

    org = await make_org("acme")
    await make_contract(org, "Existing")  # an entry below the gap the new ones go into

    async def create(title: str) -> int:
        async with context(actor=SYSTEM, org=org):
            customer = await shop().Customer.query().first()
            contract = shop().Contract(title=title, customer=customer)
            await contract.save()
            return contract.id

    with overlapping_index_writes(searchshop, writers=2):
        created = await asyncio.wait_for(asyncio.gather(create("First lease"), create("Second lease")), timeout=60)
    assert sorted(row["record_id"] for row in await rows(searchshop))[1:] == sorted(created)


@pytest.mark.parametrize("before", ["", "Old title"], ids=["first-text", "changed-text"])
async def test_overlapping_updates_never_deadlock(searchshop: Bast, before: str) -> None:
    """Two requests updating the searched text of two records at once both commit, whether the records had an
    entry (`changed-text`) or none (`first-text`: no searched text until now)."""
    import asyncio

    org = await make_org("acme")
    await make_contract(org, "Existing")
    ids = [await make_contract(org, before), await make_contract(org, before)]

    async def rename(contract_id: int, title: str) -> None:
        await update_contract(org, contract_id, title=title)

    with overlapping_index_writes(searchshop, writers=2):
        await asyncio.wait_for(asyncio.gather(rename(ids[0], "First lease"), rename(ids[1], "Second lease")), timeout=60)
    titles = {row["record_id"]: row["text_1"] for row in await rows(searchshop)}
    assert (titles[ids[0]], titles[ids[1]]) == ("First lease", "Second lease")


@pytest.mark.parametrize(
    ("before", "first", "second"),
    [("", "First lease", "Second lease"), ("Old title", "First lease", "Second lease"), ("Old title", "", "Second lease"), ("Old title", "First lease", "")],
    ids=["both-give-text", "both-change-text", "first-empties", "second-empties"],
)
async def test_two_saves_of_one_record_both_commit_and_leave_the_last_text(
    searchshop: Bast, before: str, first: str, second: str
) -> None:
    """Two requests that both loaded one record save it at about the same time: the second's save waits on the
    first's row lock, and its snapshot (from its load) predates the first's commit. Both commit, and the entry
    holds the record's final text (none when it is empty). On MySQL and MariaDB the second's read of the entry ids saw the
    snapshot: it inserted an entry the first had just written (1062, a failed save), or left the first's entry
    standing for a record whose text it emptied."""
    import asyncio

    org = await make_org("acme")
    contract_id = await make_contract(org, before)
    loaded = [asyncio.Event(), asyncio.Event()]
    first_saved = asyncio.Event()

    async def save(me: int, title: str) -> None:
        async with context(actor=SYSTEM, org=org):
            contract = await shop().Contract.find_or_fail(contract_id)  # the snapshot starts here
            loaded[me].set()
            await loaded[1 - me].wait()
            if me == 1:
                await first_saved.wait()
            contract.title = title
            await contract.save()
            if me == 0:
                first_saved.set()
                await asyncio.sleep(0.3)  # the second's save is now waiting on this one's row lock

    await asyncio.wait_for(asyncio.gather(save(0, first), save(1, second)), timeout=60)
    async with context(actor=SYSTEM, org=org):
        title = (await shop().Contract.find_or_fail(contract_id)).title  # the second's, unless it changed nothing
    found = [(row["record_id"], row["text_1"]) for row in await rows(searchshop)]
    assert found == ([(contract_id, title)] if title else [])


async def test_deleting_records_deletes_their_entries_by_primary_key_on_mysql(searchshop: Bast) -> None:
    """A deleted record's entries go; on MySQL and MariaDB by their primary key (ids read first), so the delete
    takes no gap lock where a record has no entry."""
    from bast._dialects import MYSQL_FAMILY

    org = await make_org("acme")
    kept, gone, empty = await make_contract(org, "Kept"), await make_contract(org, "Gone"), await make_contract(org, "")
    with search_statements(searchshop) as seen:
        async with context(actor=SYSTEM, org=org):
            for contract_id in (gone, empty):
                await (await shop().Contract.find_or_fail(contract_id)).delete()
    assert [row["record_id"] for row in await rows(searchshop)] == [kept]
    async with engine_of(searchshop).connect() as conn:
        mysql = dialect_name(conn) in MYSQL_FAMILY
    deletes = [s for s in seen if s.lstrip().upper().startswith("DELETE")]
    if mysql:
        assert deletes and all("search_entries.id IN" in s for s in deletes), deletes
