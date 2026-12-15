"""The month's running total (owner, 2026-12-14: "A: running total"): one `bast_ai_totals` row per organization
and month, added to in the usage record's own transaction and read with a key lookup, never a sum.

The usage rows stay the history; `reconcile_totals` recomputes a month's totals from them. A record carries a
client-made `record_id`, so a retry of a write that in fact landed counts once."""

import asyncio
from collections import deque
from collections.abc import AsyncGenerator, AsyncIterator, Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
import sqlalchemy.exc as sa_exc
from sqlalchemy import event

import bast
from bast import Bast
from bast.actions import spec_for
from bast.ai.drivers.fake import FakeDriver
from bast.ai.usage_store import NO_ORGANIZATION, DatabaseUsage, UsageRow, current_month
from bast.errors import AiLimitReached, InvalidInput
from bast.hooks import get_hooks
from bast.pipeline import run_action
from bast.testing.ai import fake_ai
from tests.ai.usage_app import (
    build,
    database_url,
    frozen,
    in_org,
    new_organization,
    reply,
    settled,
    tables,
    usage_rows,
    waiting_for_every_write,
)

ON_SQLITE = database_url(Path(".")).startswith("sqlite")
READER = bast.system("reader")


@pytest.fixture
def limit() -> Decimal | None:
    return None


@pytest.fixture
async def app(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None, limit: Decimal | None
) -> AsyncIterator[Bast]:
    async with tables(build(tmp_path, monkeypatch, ai_usage_limit=limit)) as built:
        yield built


@pytest.fixture
def fake(app: Bast) -> Iterator[FakeDriver]:
    with fake_ai(app) as driver:
        yield driver


@pytest.fixture
async def store(app: Bast) -> AsyncIterator[DatabaseUsage]:
    ai = get_hooks().ai
    assert ai is not None and isinstance(ai.usage, DatabaseUsage)
    try:
        yield ai.usage
    finally:
        await ai.usage.close()


def _row(organization_id: int | None = None, cost: str | None = "0.000024", action: str = "test.call") -> UsageRow:
    return UsageRow(
        organization_id=organization_id, actor_type="system", actor_id="tester", action=action, via="internal",
        purpose="generate", named_model="default", provider="main", provider_model="m-1", input_tokens=1,
        output_tokens=1, cache_read_tokens=0, cache_write_tokens=0, duration_ms=1, outcome="succeeded",
        cost=None if cost is None else Decimal(cost),
    )


async def _totals() -> list[tuple[int, str, int]]:
    """Every `bast_ai_totals` row as (organization key, month, total in millionths)."""
    from bast.ai.models import AiTotal

    await settled()  # a record's write may still be running past its caller's wait, under load
    async with bast.context(actor=READER, org=None, label="test.read"):
        rows = await AiTotal.query().order_by("organization_id", "month").get()
    return [(row.organization_id, row.month, row.total_micros) for row in rows]


# --- the table ---------------------------------------------------------------------------------------------


def test_the_totals_table_is_keyed_by_organization_and_month(app: Bast) -> None:
    from bast.ai.models import AiTotal

    table = AiTotal.__table__
    assert table.name == "bast_ai_totals"
    assert not table.c.organization_id.nullable  # NULL would not be one key on every database: 0 is "none"
    uniques = {
        tuple(column.name for column in constraint.columns)
        for constraint in table.constraints
        if isinstance(constraint, sa.UniqueConstraint)
    }
    assert ("organization_id", "month") in uniques
    info = AiTotal.__bast__
    assert info.global_model and info.requires == ("ai", "database")
    assert not info.expose and not info.tools


def test_no_organization_is_key_zero_which_no_id_uses() -> None:
    assert NO_ORGANIZATION == 0


def test_the_usage_rows_keep_a_history_index_and_no_covering_one(app: Bast) -> None:
    """The total is no longer a sum, so the covering index on the cost goes; the history's index stays."""
    from bast.ai.models import AiUsage

    indexes = {tuple(column.name for column in index.columns) for index in AiUsage.__table__.indexes}
    assert ("month", "organization_id") in indexes
    assert not any("cost_micros" in columns for columns in indexes)
    assert AiUsage.__table__.c.record_id.unique or ("record_id",) in {
        tuple(c.name for c in index.columns) for index in AiUsage.__table__.indexes if index.unique
    }


# --- writing -----------------------------------------------------------------------------------------------


async def test_a_record_adds_its_cost_to_the_months_total(store: DatabaseUsage) -> None:
    org = await new_organization("Acme")
    await store.record(_row(org))
    await store.record(_row(org, "0.000010"))
    assert await _totals() == [(org, current_month(), 34)]
    assert len(await usage_rows()) == 2


async def test_calls_with_no_organization_share_one_total(store: DatabaseUsage) -> None:
    for _ in range(3):
        await store.record(_row(None))
    assert await _totals() == [(NO_ORGANIZATION, current_month(), 72)]
    assert [row.organization_id for row in await usage_rows()] == [None, None, None]  # the history keeps NULL


async def test_an_unpriced_record_adds_nothing(store: DatabaseUsage) -> None:
    org = await new_organization("Acme")
    await store.record(_row(org, None))
    assert await _totals() == []
    assert len(await usage_rows()) == 1


async def test_each_organization_and_month_has_its_own_total(store: DatabaseUsage, monkeypatch: pytest.MonkeyPatch) -> None:
    acme, bolt = await new_organization("Acme"), await new_organization("Bolt")
    freeze = frozen(monkeypatch)
    freeze("2027-01-31T23:59:59")
    await store.record(_row(acme))
    await store.record(_row(bolt))
    freeze("2027-02-01T00:00:00")
    await store.record(_row(acme))
    assert await _totals() == sorted([(acme, "2027-01", 24), (acme, "2027-02", 24), (bolt, "2027-01", 24)])


async def test_each_record_has_its_own_record_id(store: DatabaseUsage) -> None:
    await store.record(_row())
    await store.record(_row())
    ids = [row.record_id for row in await usage_rows()]
    assert len(set(ids)) == 2
    assert all(len(i) == 32 and int(i, 16) >= 0 for i in ids)


async def test_a_failed_total_leaves_no_usage_row_and_the_retry_writes_both_once(
    store: DatabaseUsage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The usage row and the total are one transaction: a total that fails rolls the row back with it, and the
    retry queue (R37) writes the two together."""
    from bast.ai.models import AiTotal

    real = AiTotal.save
    failing = True

    async def save(total: Any) -> None:
        if failing:
            raise OSError("connection reset")
        await real(total)

    monkeypatch.setattr(AiTotal, "save", save)
    org = await new_organization("Acme")
    await store.record(_row(org))
    assert await usage_rows() == []
    assert await _totals() == []
    failing = False
    await asyncio.wait_for(store.drained(), timeout=10)
    assert len(await usage_rows()) == 1
    assert await _totals() == [(org, current_month(), 24)]


def _commit_lands_then_raises(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The first usage write's commit lands, then the write fails (a timeout on the client after the server
    committed), inside the write as a lost confirmation would: the count of writes so far, in a list."""
    import contextlib

    import bast.ai.usage_store as usage_store

    real = usage_store._writing  # pyright: ignore[reportPrivateUsage]
    calls = [0]

    @contextlib.asynccontextmanager
    async def writing() -> AsyncGenerator[Any]:
        calls[0] += 1
        async with real() as ctx:
            yield ctx
        if calls[0] == 1:
            raise TimeoutError("the commit's answer never came")

    monkeypatch.setattr(usage_store, "_writing", writing)
    return calls


async def test_a_retry_of_a_write_that_landed_counts_once(store: DatabaseUsage, monkeypatch: pytest.MonkeyPatch) -> None:
    """A commit that lands and then raises (a timeout on the client after the server committed): the retry finds
    the record's id already written and skips it."""
    calls = _commit_lands_then_raises(monkeypatch)
    org = await new_organization("Acme")
    await store.record(_row(org))
    await asyncio.wait_for(store.drained(), timeout=10)
    assert calls[0] >= 2  # it was retried
    assert len(await usage_rows()) == 1
    assert await _totals() == [(org, current_month(), 24)]


async def test_shutdown_after_a_write_that_landed_counts_once(store: DatabaseUsage, monkeypatch: pytest.MonkeyPatch) -> None:
    _commit_lands_then_raises(monkeypatch)
    monkeypatch.setattr("bast.ai.usage_store.RETRY_FIRST_WAIT", 60.0)  # the retry never runs: shutdown writes it
    await store.record(_row())
    await store.close()
    assert len(await usage_rows()) == 1
    assert await _totals() == [(NO_ORGANIZATION, current_month(), 24)]


# --- reading -----------------------------------------------------------------------------------------------


async def test_the_total_is_read_from_the_totals_row_not_summed(store: DatabaseUsage) -> None:
    from bast.ai.models import AiTotal, AiUsage

    org = await new_organization("Acme")
    async with bast.context(actor=READER, org=None, label="test.seed"):
        await AiTotal(organization_id=org, month="2027-05", total_micros=1_500_000).save()
        await AiUsage(
            organization_id=org, month="2027-05", record_id="f" * 32, actor_type="system", actor_id="x", action="a",
            via="internal", purpose="generate", named_model="default", provider="main", provider_model="m-1",
            input_tokens=0, output_tokens=0, cache_read_tokens=0, cache_write_tokens=0, duration_ms=0,
            outcome="succeeded", cost_micros=7, agent_run_id=None,
        ).save()
    assert await store.total(org, "2027-05") == Decimal("1.5")
    assert await store.total(org, "2027-06") == Decimal(0)  # no row: 0
    async with in_org(org):
        from bast import ai

        assert (await ai.usage("2027-05")).total == Decimal("1.5")


@pytest.mark.parametrize("limit", [Decimal("0.00003")])
async def test_the_limit_check_reads_the_running_total(fake: FakeDriver, store: DatabaseUsage) -> None:
    org = await new_organization("Acme")
    fake.script(reply(), reply(), reply())
    from bast import ai

    async with in_org(org):
        await ai.generate("hi")
        await ai.generate("hi")  # starts under the limit, ends over it
        with pytest.raises(AiLimitReached):
            await ai.generate("hi")
    assert await _totals() == [(org, current_month(), 48)]


# --- the action's own session (R11, R36) -------------------------------------------------------------------


def _write_then_ask() -> Any:
    from bast.actions import Action
    from bast.organizations import Organization

    class WriteThenAskTotal(Action):
        """Writes a record, then asks the model; fails afterwards when told to."""

        policy = "public"

        async def handle(self, ctx: bast.Context, fail: bool) -> None:
            from bast import ai

            await Organization(name="Written", slug="written").save()
            await ai.generate("hi")
            if fail:
                raise RuntimeError("the action fails after the call")

    return WriteThenAskTotal


@pytest.mark.skipif(not ON_SQLITE, reason="SQLite only: the row and its total go on the action's session")
async def test_on_sqlite_the_total_goes_on_the_actions_session_and_rolls_back_with_it(fake: FakeDriver) -> None:
    org = await new_organization("Acme")
    fake.script(reply(), reply())
    action = spec_for(_write_then_ask())
    await run_action(action, {"fail": False}, actor=bast.system("t"), organization_id=org, via="internal")
    assert await _totals() == [(org, current_month(), 24)]
    async with in_org(None):
        from bast.organizations import Organization

        await (await Organization.where(slug="written").first_or_fail()).delete()
    with pytest.raises(RuntimeError):
        await run_action(action, {"fail": True}, actor=bast.system("t"), organization_id=org, via="internal")
    assert await _totals() == [(org, current_month(), 24)]  # the rolled-back call's cost went with its row
    assert len(await usage_rows()) == 1


async def test_an_increment_that_read_a_total_since_replaced_twice_tries_again(
    store: DatabaseUsage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A writer whose read is several increments old (a long-held snapshot, as MySQL's repeatable read gives):
    its write must conflict and try again, never land beside the newer total or over it."""
    import bast.ai.usage_store as usage_store
    from bast.ai.models import AiTotal

    org = await new_organization("Acme")
    await store.record(_row(org))
    await settled()  # under load, the record's write can still be running past its caller's wait
    async with bast.context(actor=READER, org=None, label="test.read"):
        stale = await AiTotal.where(organization_id=org).first_or_fail()  # the total of 24, read now
    await store.record(_row(org))
    await store.record(_row(org))  # two increments since: 72
    await settled()
    real = usage_store._current_total  # pyright: ignore[reportPrivateUsage]
    reads = 0

    async def stale_first(key: int, month: str) -> Any:
        nonlocal reads
        reads += 1
        return stale if reads == 1 else await real(key, month)

    monkeypatch.setattr(usage_store, "_current_total", stale_first)
    await store.record(_row(org))
    await settled()
    assert reads == 2  # the stale attempt conflicted, and the second read the true total
    assert await _totals() == [(org, current_month(), 96)]


# --- contention --------------------------------------------------------------------------------------------


async def test_concurrent_records_for_one_month_lose_no_update(store: DatabaseUsage) -> None:
    """N records at once for one organization and month, each in a context of its own: the total is their sum."""
    org = await new_organization("Acme")
    costs = [f"0.0000{n:02d}" for n in range(1, 21)]

    async def one(cost: str) -> None:
        async with in_org(org, "test.concurrent"):
            await store.record(_row(org, cost))

    await asyncio.gather(*(one(cost) for cost in costs))
    await asyncio.wait_for(store.drained(), timeout=30)  # a write that waited too long was queued, then written
    assert await _totals() == [(org, current_month(), sum(range(1, 21)))]
    assert len(await usage_rows()) == 20


async def test_concurrent_calls_with_no_organization_lose_no_update(fake: FakeDriver, store: DatabaseUsage) -> None:
    from bast import ai

    fake.script(*(reply() for _ in range(12)))

    async def one() -> None:
        async with in_org(None):
            await ai.generate("hi")

    await asyncio.gather(*(one() for _ in range(12)))
    await asyncio.wait_for(store.drained(), timeout=30)
    assert await _totals() == [(NO_ORGANIZATION, current_month(), 12 * 24)]


# --- reconciliation ----------------------------------------------------------------------------------------


async def test_reconcile_totals_recomputes_a_month_from_its_usage_rows(store: DatabaseUsage) -> None:
    from bast.ai.models import AiTotal, AiUsage
    from bast.ai.usage_store import reconcile_totals

    acme, bolt = await new_organization("Acme"), await new_organization("Bolt")
    month = current_month()
    await store.record(_row(acme, action="kept"))
    await store.record(_row(acme, action="deleted"))
    await store.record(_row(None))
    await settled()  # under load, a record's write can still be running past its caller's wait
    async with bast.context(actor=READER, org=None, label="test.retention"):
        await (await AiUsage.where(action="deleted").first_or_fail()).delete()
        await AiTotal(organization_id=bolt, month=month, total_micros=99).save()  # no rows behind it
    assert await _totals() == sorted([(acme, month, 48), (bolt, month, 99), (NO_ORGANIZATION, month, 24)])

    assert await reconcile_totals(month) == 2  # Acme's and Bolt's changed; no organization's was right
    assert await _totals() == sorted([(acme, month, 24), (bolt, month, 0), (NO_ORGANIZATION, month, 24)])
    assert await reconcile_totals(month) == 0
    await store.record(_row(acme))  # a record after the repair adds to the repaired total
    assert (acme, month, 48) in await _totals()


# --- migration (R39) ---------------------------------------------------------------------------------------


def test_the_apps_migration_creates_the_totals_table_and_its_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None
) -> None:
    """Bast ships no migration for its own tables (R8): the app's `migration:create` writes it."""
    import sys

    from click.testing import CliRunner

    from bast import cli
    from bast.database import engine as bast_db
    from tests.ai.usage_app import SECRET, WITH_DATABASE, config_package

    package = config_package(tmp_path, monkeypatch, WITH_DATABASE, free=False)
    (tmp_path / "ai_totals_app.py").write_text(
        "from bast import Bast, Settings\n"
        f"app = Bast(features={list(WITH_DATABASE)!r}, settings=Settings(ai_model='default'), "
        f"config_package={package!r})\n"
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path}/migrate.db")
    monkeypatch.setenv("APP_KEY", SECRET.get_secret_value())
    monkeypatch.setattr(sys, "path", [str(tmp_path), *sys.path])
    try:
        result = CliRunner().invoke(cli.main, ["--app", "ai_totals_app:app", "migration:create", "-m", "ai"])
        assert result.exit_code == 0, result.output
        [revision] = sorted((tmp_path / "migrations" / "versions").glob("*.py"))
        source = revision.read_text()
    finally:
        sys.modules.pop("ai_totals_app", None)
        bast_db.reset()
    assert "op.create_table('bast_ai_totals'" in source, source
    assert "sa.UniqueConstraint('organization_id', 'month'" in source, source
    usage = source.split("op.create_table('bast_ai_usage'", 1)[1].split("op.create_table(", 1)[0]
    assert "sa.Column('record_id'" in usage, usage


# --- the totals this process wrote (R40) -------------------------------------------------------------------


@pytest.mark.parametrize("limit", [Decimal("0.00003")])
async def test_an_action_calling_in_a_loop_reaches_its_limit(fake: FakeDriver) -> None:
    """An action that has queried reads the check in its own transaction (R36); on a repeatable-read database
    that is the action's snapshot, which never shows its own later calls. The total this process wrote does.
    It can fail only on MySQL or MariaDB (Quinn L5): on SQLite and Postgres the read is fresh anyway, so run it
    there (`scripts/test-db`) after touching the memory; `test_a_context_remembers_the_totals_its_calls_wrote_past_the_ttl`
    pins the same rule on every database."""
    from bast.actions import Action
    from bast.organizations import Organization

    class AskInALoop(Action):
        """Queries, then asks the model until the limit stops it (10 calls at most)."""

        policy = "public"

        async def handle(self, ctx: bast.Context) -> int:
            from bast import ai

            await Organization.query().count()  # the action now holds its connection and, on MySQL, its snapshot
            for calls in range(10):
                try:
                    await ai.generate("hi")
                except AiLimitReached:
                    return calls
            return 10

    org = await new_organization("Acme")
    fake.script(*(reply() for _ in range(10)))
    calls = await run_action(spec_for(AskInALoop), {}, actor=bast.system("t"), organization_id=org, via="internal")
    assert calls == 2  # 24, then 48 (a running call finishes), then refused


def test_a_written_total_is_remembered_for_its_ttl_only() -> None:
    from bast.ai.usage_store import WRITTEN_TOTAL_TTL

    now = 1000.0
    store = DatabaseUsage(limit=None, clock=lambda: now)
    store._remember({(7, "2027-01"): 50, (NO_ORGANIZATION, "2027-01"): 9})  # pyright: ignore[reportPrivateUsage]
    assert store._remembered(7, "2027-01") == 50  # pyright: ignore[reportPrivateUsage]
    assert store._remembered(8, "2027-01") is None  # pyright: ignore[reportPrivateUsage]
    now += WRITTEN_TOTAL_TTL - 0.001
    assert store._remembered(NO_ORGANIZATION, "2027-01") == 9  # pyright: ignore[reportPrivateUsage]
    now += 0.002
    assert store._remembered(7, "2027-01") is None  # pyright: ignore[reportPrivateUsage]
    assert WRITTEN_TOTAL_TTL == 60


async def test_the_total_read_is_at_least_the_one_this_process_wrote(store: DatabaseUsage) -> None:
    org = await new_organization("Acme")
    store._remember({(org, "2027-05"): 1_000_000})  # pyright: ignore[reportPrivateUsage]
    assert await store.total(org, "2027-05") == Decimal(1)  # nothing in the table: the remembered value wins
    await store.record(_row(org))
    assert await store.total(org, current_month()) == Decimal("0.000024")


async def test_reconcile_totals_forgets_the_remembered_totals_of_its_month(store: DatabaseUsage) -> None:
    from bast.ai.usage_store import reconcile_totals

    org = await new_organization("Acme")
    store._remember({(org, "2027-05"): 1_000_000, (org, "2027-06"): 5})  # pyright: ignore[reportPrivateUsage]
    await reconcile_totals("2027-05")
    assert store._remembered(org, "2027-05") is None  # pyright: ignore[reportPrivateUsage]
    assert await store.total(org, "2027-05") == Decimal(0)
    assert store._remembered(org, "2027-06") == 5  # pyright: ignore[reportPrivateUsage]


# --- the totals this context wrote, with no TTL (R43) ------------------------------------------------------


@pytest.mark.parametrize("limit", [Decimal("0.00003")])
async def test_an_action_calling_in_a_loop_with_calls_minutes_apart_reaches_its_limit(
    fake: FakeDriver, store: DatabaseUsage
) -> None:
    """Quinn H1: on MySQL and MariaDB the action's snapshot never shows its own calls, and the process's memory
    of them lasts 60 s. Each call here comes 61 s after the last (the store's own clock), so only the totals
    kept on the action's context, for its whole lifetime, stop it. It can fail only on a repeatable-read
    database (MySQL, MariaDB): elsewhere the read itself is fresh."""
    from bast.actions import Action
    from bast.organizations import Organization

    now = [1000.0]
    store._clock = lambda: now[0]  # pyright: ignore[reportPrivateUsage]

    class AskEveryMinuteAndABit(Action):
        """Queries, then asks the model once every 61 s until the limit stops it (10 calls at most)."""

        policy = "public"

        async def handle(self, ctx: bast.Context) -> int:
            from bast import ai

            await Organization.query().count()  # the action now holds its connection and, on MySQL, its snapshot
            for calls in range(10):
                now[0] += 61.0  # more than WRITTEN_TOTAL_TTL since the last call
                try:
                    await ai.generate("hi")
                except AiLimitReached:
                    return calls
            return 10

    org = await new_organization("Acme")
    fake.script(*(reply() for _ in range(10)))
    calls = await run_action(
        spec_for(AskEveryMinuteAndABit), {}, actor=bast.system("t"), organization_id=org, via="internal"
    )
    assert calls == 2  # 24, then 48, then refused


@pytest.mark.parametrize("limit", [Decimal("0.00003")])
async def test_a_context_remembers_the_totals_its_calls_wrote_past_the_ttl(
    fake: FakeDriver, store: DatabaseUsage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same rule on every database: a check whose read stays as old as the context's snapshot (stubbed here,
    for the check alone: the increments read the true total, so nothing conflicts or waits in the queue) still
    answers at least what the context's own calls committed, however long ago. Only the context's memory can
    refuse the third call (Quinn L1): the process memory has expired and nothing is queued."""
    import bast.ai.usage_store as usage_store
    from bast import ai

    now = [1000.0]
    store._clock = lambda: now[0]  # pyright: ignore[reportPrivateUsage]
    org = await new_organization("Acme")
    fake.script(reply(), reply(), reply())
    real_total, real_check = usage_store._current_total, DatabaseUsage.check  # pyright: ignore[reportPrivateUsage]
    checking = [False]

    async def snapshot(key: int, month: str) -> Any:
        return None if checking[0] else await real_total(key, month)  # the snapshot: taken before any call

    async def check(self: DatabaseUsage, *args: Any, **kwargs: Any) -> Any:
        checking[0] = True
        try:
            return await real_check(self, *args, **kwargs)
        finally:
            checking[0] = False

    monkeypatch.setattr(usage_store, "_current_total", snapshot)
    monkeypatch.setattr(DatabaseUsage, "check", check)
    async with in_org(org):
        await ai.generate("hi")
        await settled()  # each write lands before the clock moves on, as it does when not under load
        now[0] += 3600.0
        await ai.generate("hi")
        await settled()
        now[0] += 3600.0
        assert store._pending == deque()  # pyright: ignore[reportPrivateUsage]
        assert store._remembered(org, current_month()) is None  # pyright: ignore[reportPrivateUsage]
        with pytest.raises(AiLimitReached):
            await ai.generate("hi")
    assert await _totals() == [(org, current_month(), 48)]


# --- the context's memory on the retry and drain paths (Quinn L2, M1, R50) ---------------------------------


def _late_confirmations(monkeypatch: pytest.MonkeyPatch, late: list[bool]) -> None:
    """A write made from a caller (not the retrier, which runs in nobody's context) commits, then, while
    `late[0]`, its confirmation is lost (the client's timeout after the server committed): the record is queued
    though it landed. No clock is involved (Quinn F6): the commit lands, then the write fails."""
    import contextlib

    import bast.ai.usage_store as usage_store

    real = usage_store._writing  # pyright: ignore[reportPrivateUsage]

    @contextlib.asynccontextmanager
    async def lost_ack() -> AsyncGenerator[Any]:
        from_caller = usage_store._current_or_none() is not None  # pyright: ignore[reportPrivateUsage]
        async with real() as ctx:
            yield ctx
        if from_caller and late[0]:
            raise TimeoutError("committed; the confirmation never came")

    monkeypatch.setattr(usage_store, "_writing", lost_ack)


async def test_a_retry_that_finds_its_record_written_remembers_the_months_total(
    store: DatabaseUsage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Quinn M1 (R50): a write that commits but confirms after the record timeout is queued, and its retry finds
    it written. The retry reads the month's total in its transaction and keeps it, in the process's memory and
    in the caller's context, as a fresh write would."""
    from bast._context import current_context

    _late_confirmations(monkeypatch, [True])
    org = await new_organization("Acme")
    async with in_org(org):
        await store.record(_row(org))
        assert len(store._pending) == 1  # pyright: ignore[reportPrivateUsage]
        await asyncio.wait_for(store.drained(), timeout=10)
        assert current_context().ai_totals == {(org, current_month()): 24}
    assert store._remembered(org, current_month()) == 24  # pyright: ignore[reportPrivateUsage]
    assert len(await usage_rows()) == 1
    assert await _totals() == [(org, current_month(), 24)]


async def test_shutdown_that_finds_a_record_written_remembers_the_months_total(
    store: DatabaseUsage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same on the shutdown drain's path."""
    from bast._context import current_context

    late = [True]
    _late_confirmations(monkeypatch, late)
    monkeypatch.setattr("bast.ai.usage_store.RETRY_FIRST_WAIT", 60.0)  # the retry never runs: shutdown writes it
    org = await new_organization("Acme")
    async with in_org(org):
        await store.record(_row(org))
        assert len(store._pending) == 1  # pyright: ignore[reportPrivateUsage]
        late[0] = False  # the drain's own write is confirmed
        await store.close()
        assert current_context().ai_totals == {(org, current_month()): 24}
    assert store._remembered(org, current_month()) == 24  # pyright: ignore[reportPrivateUsage]


async def test_a_record_written_by_the_retry_is_kept_on_its_context(
    store: DatabaseUsage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Quinn L2: a record that failed (queued) and then landed through the retrier updates its context's memory."""
    from bast._context import current_context
    from bast.ai.models import AiUsage

    real = AiUsage.save
    fails = [1]

    async def save(record: Any) -> None:
        if fails[0]:
            fails[0] -= 1
            raise OSError("connection refused")
        await real(record)

    monkeypatch.setattr(AiUsage, "save", save)
    org = await new_organization("Acme")
    async with in_org(org):
        await store.record(_row(org))
        assert len(store._pending) == 1  # pyright: ignore[reportPrivateUsage]
        await asyncio.wait_for(store.drained(), timeout=10)
        assert current_context().ai_totals == {(org, current_month()): 24}


async def test_a_record_written_by_the_shutdown_drain_is_kept_on_its_context(
    store: DatabaseUsage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Quinn L2: the same, written by `close`'s drain."""
    from bast._context import current_context
    from bast.ai.models import AiUsage

    real = AiUsage.save
    fails = [1]

    async def save(record: Any) -> None:
        if fails[0]:
            fails[0] -= 1
            raise OSError("connection refused")
        await real(record)

    monkeypatch.setattr(AiUsage, "save", save)
    monkeypatch.setattr("bast.ai.usage_store.RETRY_FIRST_WAIT", 60.0)  # the retry never runs: shutdown writes it
    org = await new_organization("Acme")
    async with in_org(org):
        await store.record(_row(org))
        await store.close()
        assert current_context().ai_totals == {(org, current_month()): 24}


@pytest.mark.parametrize("limit", [Decimal("0.00003")])
async def test_an_action_whose_writes_confirm_late_still_reaches_its_limit(
    fake: FakeDriver, store: DatabaseUsage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Quinn M1, end to end: an action that has queried calls the model in a loop, and every one of its usage
    writes commits but confirms after the record timeout. Each retry finds its record written; it must still
    keep the month's total, or on MySQL and MariaDB (whose check reads the action's old snapshot) nothing would
    stop the loop. It can fail only on a repeatable-read database; the two tests above pin the rule everywhere."""
    from bast.actions import Action
    from bast.organizations import Organization

    _late_confirmations(monkeypatch, [True])

    class AskWhileWritesAreSlow(Action):
        """Queries, then asks the model, each time waiting for the queue, until the limit stops it."""

        policy = "public"

        async def handle(self, ctx: bast.Context) -> int:
            from bast import ai

            await Organization.query().count()  # the action now holds its connection and, on MySQL, its snapshot
            for calls in range(10):
                try:
                    await ai.generate("hi")
                except AiLimitReached:
                    return calls
                await asyncio.wait_for(store.drained(), timeout=10)
            return 10

    org = await new_organization("Acme")
    fake.script(*(reply() for _ in range(10)))
    calls = await run_action(
        spec_for(AskWhileWritesAreSlow), {}, actor=bast.system("t"), organization_id=org, via="internal"
    )
    assert calls == 2  # 24, then 48, then refused


# --- the shutdown drain starts no retrier (Quinn L3) --------------------------------------------------------


async def test_a_record_queued_while_shutdown_drains_starts_no_retry_of_its_own(
    store: DatabaseUsage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The drain writes a record queued while it runs; no background retry is started for it, which would
    outlive `close`."""
    from bast.ai.models import AiUsage

    real = AiUsage.save
    failing = [True]
    late_one = asyncio.Event()

    async def save(record: Any) -> None:
        if failing[0]:
            raise OSError("connection refused")
        await real(record)

    monkeypatch.setattr(AiUsage, "save", save)
    monkeypatch.setattr("bast.ai.usage_store.RETRY_FIRST_WAIT", 60.0)
    await store.record(_row())  # queued: a retrier waits its 60 s
    real_write = DatabaseUsage._write  # pyright: ignore[reportPrivateUsage]

    async def write(self: DatabaseUsage, *args: Any, **kwargs: Any) -> Any:
        if not late_one.is_set():
            late_one.set()
            await self.record(_row(action="late"))  # queued during the drain (it fails: the database is down)
            failing[0] = False
        return await real_write(self, *args, **kwargs)

    monkeypatch.setattr(DatabaseUsage, "_write", write)
    await store.close()
    assert store._retrier is None or store._retrier.done()  # pyright: ignore[reportPrivateUsage]
    assert sorted(row.action for row in await usage_rows()) == ["late", "test.call"]


# --- the records still queued count (R44) ------------------------------------------------------------------


@pytest.mark.parametrize("limit", [Decimal("0.00003")])
async def test_a_check_counts_this_processs_queued_records(store: DatabaseUsage, monkeypatch: pytest.MonkeyPatch) -> None:
    """Shadow L1: records waiting in the retry queue are not in the table yet, but the check counts them."""
    from bast.ai.models import AiUsage

    real = AiUsage.save
    failing = True

    async def save(record: Any) -> None:
        if failing:
            raise OSError("connection refused")
        await real(record)

    monkeypatch.setattr(AiUsage, "save", save)
    monkeypatch.setattr("bast.ai.usage_store.RETRY_FIRST_WAIT", 60.0)  # the queue stays queued for the test
    org, other = await new_organization("Acme"), await new_organization("Bolt")
    await store.record(_row(org))
    await store.record(_row(org))  # 48 millionths queued: over the limit of 30
    await store.record(_row(other, "0.000010"))
    assert await _totals() == []
    with pytest.raises(AiLimitReached):
        await store.check(org)
    assert await store.check(other) == Decimal("0.00003")  # another organization's queue is its own
    assert await store.total(org, current_month()) == Decimal("0.000048")
    failing = False


# --- the check inside the caller's transaction (Cody: Postgres) --------------------------------------------


@pytest.mark.parametrize("limit", [Decimal("0.00003")])
async def test_a_failed_check_in_the_actions_transaction_leaves_it_usable(
    fake: FakeDriver, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The check reads in the action's own transaction once it holds a connection (R36). A statement of the
    check that fails must not leave that transaction aborted (Postgres aborts a transaction on any failed
    statement): the check runs in a savepoint, so an action that falls back on `AiUnavailable` can still query
    and commit. On the other databases a failed statement leaves the transaction usable anyway."""
    from bast.actions import Action
    from bast.ai.usage_store import DatabaseUsage
    from bast.errors import AiUnavailable
    from bast.organizations import Organization

    from bast._context import current_context

    ran: list[bool] = []

    async def broken(self: DatabaseUsage, organization_id: int | None) -> None:
        session = current_context().session
        ran.append(session.in_transaction())  # the action's own transaction (R36)
        await session.execute(sa.text("SELECT no_such_column FROM bast_ai_totals"))

    monkeypatch.setattr(DatabaseUsage, "_limit_for", broken)

    class FallBack(Action):
        """Queries, asks the model, and writes a record whatever the answer."""

        policy = "public"

        async def handle(self, ctx: bast.Context) -> str:
            from bast import ai

            await Organization.query().count()
            try:
                answer = await ai.generate("hi")
            except AiUnavailable:
                answer = "fallback"
            await Organization(name="After", slug="after").save()
            return answer

    org = await new_organization("Acme")
    fake.script(reply())
    assert await run_action(spec_for(FallBack), {}, actor=bast.system("t"), organization_id=org, via="internal") == (
        "fallback"
    )
    assert ran == [True]
    async with in_org(None, "test.read"):
        assert await Organization.where(slug="after").first() is not None


_SAVEPOINT_SQL = ("SAVEPOINT", "RELEASE SAVEPOINT", "ROLLBACK TO SAVEPOINT", "SAVE TRANSACTION", "ROLLBACK TRANSACTION")


@pytest.mark.parametrize("limit", [Decimal("1")])
async def test_many_checks_in_one_context_reuse_one_savepoint_name(store: DatabaseUsage) -> None:
    """Vera M1 (R52): the check's savepoint has the same name on every call. SQLAlchemy numbers its own
    (`sa_savepoint_1`, `_2`, ...), and asyncpg prepares each new text again: past about 50-100 checks in one
    context the check's p99 nears 10 ms. 200 checks in a context that holds a connection send each savepoint
    statement with one text only, and still in a savepoint (the protection of the test above)."""
    from bast.organizations import Organization

    sent: list[str] = []

    def listen(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        if statement.upper().startswith(_SAVEPOINT_SQL):
            sent.append(statement)

    org = await new_organization("Acme")
    event.listen(sa.Engine, "before_cursor_execute", listen)
    try:
        async with in_org(org):
            await Organization.query().count()  # the context holds a connection: the check reads in it (R36)
            for _ in range(200):
                assert await store.check(org) == Decimal("1")
    finally:
        event.remove(sa.Engine, "before_cursor_execute", listen)
    opened = [s for s in sent if s.upper().startswith(("SAVEPOINT", "SAVE TRANSACTION"))]
    assert len(opened) == 200
    assert len(set(sent)) <= 2, sorted(set(sent))[:5]


@pytest.mark.parametrize("limit", [Decimal("1")])
async def test_the_checks_savepoint_goes_through_the_dialect(
    store: DatabaseUsage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cody M1 (R53): the check's savepoint is the dialect's own (`do_savepoint`, `do_release_savepoint`,
    `do_rollback_to_savepoint`), named `bast_ai_check`, not SQL written by hand. Oracle has no RELEASE
    SAVEPOINT, and its dialect's release sends nothing: a dialect made to release as Oracle's does sends no
    RELEASE, and its checks still pass. No Oracle server is tested (`scripts/test-db` has none)."""
    from bast._context import current_context
    from bast.errors import AiUnavailable
    from bast.organizations import Organization

    calls: list[tuple[str, str]] = []
    sent: list[str] = []

    def listen(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        sent.append(statement.upper())

    org = await new_organization("Acme")
    event.listen(sa.Engine, "before_cursor_execute", listen)
    try:
        async with in_org(org):
            await Organization.query().count()  # the context holds a connection: the check reads in it (R36)
            dialect = (await current_context().session.connection()).dialect
            opening, rolling_back = dialect.do_savepoint, dialect.do_rollback_to_savepoint

            def savepoint(connection: Any, name: str) -> None:
                calls.append(("savepoint", name))
                opening(connection, name)

            def release(connection: Any, name: str) -> None:
                calls.append(("release", name))  # as Oracle's dialect: no statement

            def rollback(connection: Any, name: str) -> None:
                calls.append(("rollback", name))
                rolling_back(connection, name)

            monkeypatch.setattr(dialect, "do_savepoint", savepoint)
            monkeypatch.setattr(dialect, "do_release_savepoint", release)
            monkeypatch.setattr(dialect, "do_rollback_to_savepoint", rollback)
            for _ in range(3):
                assert await store.check(org) == Decimal("1")

            async def broken(self: DatabaseUsage, organization_id: int | None) -> None:
                await current_context().session.execute(sa.text("SELECT no_such_column FROM bast_ai_totals"))

            monkeypatch.setattr(DatabaseUsage, "_limit_for", broken)
            with pytest.raises(AiUnavailable):
                await store.check(org)
            assert await Organization.query().count() >= 1  # the transaction is still usable
    finally:
        event.remove(sa.Engine, "before_cursor_execute", listen)
    assert calls == [("savepoint", "bast_ai_check"), ("release", "bast_ai_check")] * 3 + [
        ("savepoint", "bast_ai_check"), ("rollback", "bast_ai_check"), ("release", "bast_ai_check")
    ]
    assert not [s for s in sent if s.startswith("RELEASE")]


async def test_two_contexts_on_one_session_take_turns_at_the_check(store: DatabaseUsage) -> None:
    """Cody L1 (R53): the check's savepoint has one name, so only one may be open on a session at a time (on
    MySQL, MariaDB and SQL Server a second of that name would replace or shadow the first). The turn is kept
    per session, not per context: two contexts sharing one session (as contexts that join a request do) never
    have two checks open at once."""
    import dataclasses

    from bast._context import _current, current_context  # pyright: ignore[reportPrivateUsage]
    from bast.ai.usage_store import _check_reading  # pyright: ignore[reportPrivateUsage]
    from bast.organizations import Organization

    org = await new_organization("Acme")
    async with in_org(org):
        await Organization.query().count()  # holds a connection: the check reads in the session (R36)
        first = current_context()
        second = dataclasses.replace(first)
        assert second.session is first.session and second is not first
        order: list[str] = []
        held = asyncio.Event()
        release = asyncio.Event()

        async def check_in(ctx: bast.Context, name: str) -> None:
            _current.set(ctx)
            async with _check_reading():
                order.append(f"{name} in")
                if name == "first":
                    held.set()
                    await release.wait()
                order.append(f"{name} out")

        one = asyncio.create_task(check_in(first, "first"))
        await held.wait()
        two = asyncio.create_task(check_in(second, "second"))
        for _ in range(20):
            await asyncio.sleep(0)
        assert order == ["first in"]  # the second waits for the session's turn
        release.set()
        await asyncio.gather(one, two)
        assert order == ["first in", "first out", "second in", "second out"]


@pytest.mark.parametrize("limit", [Decimal("1")])
@pytest.mark.parametrize("nested", ["commit", "rollback"])
@pytest.mark.parametrize("outer", ["commit", "rollback"])
async def test_checks_inside_the_actions_own_savepoint(
    fake: FakeDriver, monkeypatch: pytest.MonkeyPatch, nested: str, outer: str
) -> None:
    """Cody L2 (R53): an action holds its own `begin_nested`, and inside it makes one model call whose check
    passes and one whose check fails. The check's savepoint opens and ends inside the action's, which then
    commits or rolls back as it chooses, and the action's transaction then commits or rolls back: only the
    action's own choices decide which of its rows are kept."""
    from bast.actions import Action
    from bast.errors import AiUnavailable
    from bast.organizations import Organization

    from bast._context import current_context

    real = DatabaseUsage._limit_for  # pyright: ignore[reportPrivateUsage]
    calls = 0

    async def second_fails(self: DatabaseUsage, organization_id: int | None) -> Decimal | None:
        nonlocal calls
        calls += 1
        if calls == 2:
            await current_context().session.execute(sa.text("SELECT no_such_column FROM bast_ai_totals"))
        return await real(self, organization_id)

    monkeypatch.setattr(DatabaseUsage, "_limit_for", second_fails)

    class Undone(Exception):
        pass

    class Nested(Action):
        """Writes around and inside a savepoint of its own, with model calls inside it."""

        policy = "public"

        async def handle(self, ctx: bast.Context) -> list[str]:
            from bast import ai

            answers: list[str] = []
            await Organization(name="A", slug="a").save()
            savepoint = await ctx.session.begin_nested()
            await Organization(name="B", slug="b").save()
            answers.append(await ai.generate("hi"))
            try:
                await ai.generate("hi")
            except AiUnavailable:
                answers.append("unavailable")
            await Organization(name="C", slug="c").save()
            await (savepoint.commit() if nested == "commit" else savepoint.rollback())
            await Organization(name="D", slug="d").save()
            if outer == "rollback":
                raise Undone
            return answers

    org = await new_organization("Acme")
    fake.script(reply())
    run = run_action(spec_for(Nested), {}, actor=bast.system("t"), organization_id=org, via="internal")
    if outer == "rollback":
        with pytest.raises(Undone):
            await run
        kept: list[str] = []
    else:
        assert await run == ["ok", "unavailable"]
        kept = ["a", "b", "c", "d"] if nested == "commit" else ["a", "d"]
    async with in_org(None, "test.read"):
        slugs = [o.slug for o in await Organization.query().order_by("slug").get() if o.slug != "acme"]
    assert slugs == kept
    assert calls == 2


@pytest.mark.parametrize("limit", [Decimal("0.00003")])
async def test_an_unflushed_change_survives_a_failed_check(fake: FakeDriver, monkeypatch: pytest.MonkeyPatch) -> None:
    """Quinn M1 (round 6): the check flushes the action's pending changes before its savepoint, as
    `begin_nested` does. Unflushed, the check's first SELECT would autoflush them inside the savepoint, its
    rollback would undo them, and the session, which thinks them written, would commit without them. An action
    renames a row without saving, makes a call whose check fails, and commits: the rename is kept."""
    from bast.actions import Action
    from bast.errors import AiUnavailable
    from bast.organizations import Organization

    from bast._context import current_context

    async def broken(self: DatabaseUsage, organization_id: int | None) -> None:
        await current_context().session.execute(sa.text("SELECT no_such_column FROM bast_ai_totals"))

    monkeypatch.setattr(DatabaseUsage, "_limit_for", broken)

    class Rename(Action):
        """Renames its organization without saving, then asks the model."""

        policy = "public"

        async def handle(self, ctx: bast.Context) -> str:
            from bast import ai

            organization = await Organization.where(slug="acme").first()
            assert organization is not None
            organization.name = "Renamed"  # pending: not flushed before the call
            try:
                return await ai.generate("hi")
            except AiUnavailable:
                return "fallback"

    org = await new_organization("Acme")
    fake.script(reply())
    assert await run_action(spec_for(Rename), {}, actor=bast.system("t"), organization_id=org, via="internal") == (
        "fallback"
    )
    async with in_org(None, "test.read"):
        organization = await Organization.where(slug="acme").first()
    assert organization is not None and organization.name == "Renamed"


# --- the stale delete's warning (Cody) ---------------------------------------------------------------------


async def test_a_conflicting_increment_is_retried_under_an_error_warning_filter(
    store: DatabaseUsage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An app's suite with `filterwarnings = ["error"]`, and a store built before this test's warning filters
    were set (the store's own filter long gone): the expected empty delete still neither shows nor raises, and
    the increment tries again at once instead of going to the retry queue."""
    import warnings

    import bast.ai.usage_store as usage_store
    from bast.ai.models import AiTotal

    org = await new_organization("Acme")
    await store.record(_row(org))
    await settled()  # CI run 49461863599: under load, read before the record's write had landed (NotFound)
    async with bast.context(actor=READER, org=None, label="test.read"):
        stale = await AiTotal.where(organization_id=org).first_or_fail()
    await store.record(_row(org))
    await settled()
    real = usage_store._current_total  # pyright: ignore[reportPrivateUsage]
    reads = 0

    async def stale_first(key: int, month: str) -> Any:
        nonlocal reads
        reads += 1
        return stale if reads == 1 else await real(key, month)

    monkeypatch.setattr(usage_store, "_current_total", stale_first)
    raised: list[str] = []
    real_delete = AiTotal.delete

    async def delete(total: Any) -> None:
        try:
            await real_delete(total)
        except Warning as warning:
            raised.append(type(warning).__name__)
            raise

    monkeypatch.setattr(AiTotal, "delete", delete)
    with warnings.catch_warnings():
        warnings.resetwarnings()
        warnings.simplefilter("error")
        await store.record(_row(org))
        await settled()  # the write, and its second attempt, finish under the filter
    assert raised == []  # the store's filter, installed again, hid the stale delete: it did not raise
    assert reads == 2  # tried again at once: not queued
    assert await _totals() == [(org, current_month(), 72)]


async def test_the_stale_delete_raised_as_an_error_is_a_conflict_tried_again_at_once(
    store: DatabaseUsage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Quinn L4: an "error" filter for the stale delete put ahead of the store's own (after it was installed),
    so the delete does raise it: that exact warning is the conflict it reports, and the increment is tried
    again at once with the new total."""
    import warnings

    import bast.ai.usage_store as usage_store
    from bast.ai.models import AiTotal
    from bast.ai.usage_store import STALE_DELETE

    org = await new_organization("Acme")
    await store.record(_row(org))  # the store's filter is installed by now
    await settled()  # under load, the record's write can still be running past its caller's wait
    async with bast.context(actor=READER, org=None, label="test.read"):
        stale = await AiTotal.where(organization_id=org).first_or_fail()
    await store.record(_row(org))
    await settled()
    real = usage_store._current_total  # pyright: ignore[reportPrivateUsage]
    reads = 0

    async def stale_first(key: int, month: str) -> Any:
        nonlocal reads
        reads += 1
        return stale if reads == 1 else await real(key, month)

    monkeypatch.setattr(usage_store, "_current_total", stale_first)
    raised: list[str] = []
    real_delete = AiTotal.delete

    async def delete(total: Any) -> None:
        try:
            await real_delete(total)
        except Warning as warning:
            raised.append(type(warning).__name__)
            raise

    monkeypatch.setattr(AiTotal, "delete", delete)
    with warnings.catch_warnings():
        warnings.filterwarnings("error", message=STALE_DELETE)  # ahead of the store's: the delete raises
        await store.record(_row(org))
        await settled()
    assert raised == ["SAWarning"]  # the branch ran: the stale delete arrived as an exception
    assert reads == 2  # and was a conflict, tried again at once: not queued
    assert store._pending == deque()  # pyright: ignore[reportPrivateUsage]
    assert await _totals() == [(org, current_month(), 72)]


def _another_warning(kind: str) -> Warning:
    """A warning that is not the stale delete: by its class, its message, or its module (Quinn L2)."""
    from bast.ai.usage_store import STALE_DELETE

    if kind == "deprecation":
        return DeprecationWarning("this delete is deprecated")
    if kind == "another-sawarning":
        return sa_exc.SAWarning("another SQLAlchemy warning")
    stale_message = STALE_DELETE.replace("\\(", "(").replace("\\)", ")")
    return type("SAWarning", (UserWarning,), {"__module__": "an_app.warnings"})(stale_message)


@pytest.mark.parametrize("kind", ["deprecation", "another-sawarning", "sawarning-of-another-module"])
async def test_another_warning_raised_during_the_increment_surfaces_at_once_and_is_not_retried(
    store: DatabaseUsage, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, kind: str
) -> None:
    """Cody L1: only the stale delete is a conflict. Any other warning raised as an error in the increment (a
    deprecation after an upgrade, under a suite's `filterwarnings = error`) ends the write at its first attempt,
    and the log names its type, not an outage. Quinn L2: so does an `SAWarning` with another message, and a
    warning with the stale delete's name and message from another module."""
    import re
    import warnings

    import bast.ai.usage_store as usage_store
    from bast.ai.models import AiTotal
    from bast.ai.usage_store import STALE_DELETE

    waiting_for_every_write(monkeypatch)  # the write's own error is what the caller and the log see
    raised = _another_warning(kind)
    if kind == "sawarning-of-another-module":
        assert re.match(STALE_DELETE, str(raised)) is not None  # only its module tells it apart

    org = await new_organization("Acme")
    await store.record(_row(org))
    real_delete = AiTotal.delete
    deprecated = [True]
    attempts = 0

    async def delete(total: Any) -> None:
        nonlocal attempts
        attempts += 1
        if deprecated[0]:
            warnings.warn(raised, stacklevel=1)
        await real_delete(total)

    monkeypatch.setattr(AiTotal, "delete", delete)
    monkeypatch.setattr(usage_store, "RETRY_FIRST_WAIT", 60.0)  # the queue stays queued for the test
    with warnings.catch_warnings():
        usage_store._ignore_stale_deletes()  # pyright: ignore[reportPrivateUsage]
        warnings.simplefilter("error")  # ahead of the store's filter: each kind arrives as an exception
        await store.record(_row(org))
    assert attempts == 1  # not retried as a conflict (TOTAL_ATTEMPTS times)
    assert len(store._pending) == 1  # pyright: ignore[reportPrivateUsage]
    logged = [(r.levelname, r.getMessage()) for r in caplog.records if r.name == "bast.ai.usage_store"]
    name = type(raised).__name__
    assert logged == [("ERROR", f"AI usage record failed ({name}), not an outage: it is queued for retry")]
    deprecated[0] = False  # the teardown's drain writes it


def test_the_stale_delete_filter_is_installed_once_and_resets_no_warning_registry() -> None:
    """Cody L2: `filterwarnings` clears every module's "shown once" registry each time it is called, so the
    store adds its filter only when it is missing: a warning shown once stays shown once across increments."""
    import warnings

    from bast.ai.usage_store import _ignore_stale_deletes  # pyright: ignore[reportPrivateUsage]

    def warn_here() -> None:
        warnings.warn("shown once per location", UserWarning, stacklevel=1)

    with warnings.catch_warnings(record=True) as shown:
        warnings.simplefilter("default")
        _ignore_stale_deletes()
        count = len(warnings.filters)
        warn_here()
        for _ in range(5):
            _ignore_stale_deletes()
            warn_here()
        assert len(warnings.filters) == count
    assert [str(w.message) for w in shown] == ["shown once per location"]


@pytest.mark.parametrize(
    "narrower",
    [{"category": DeprecationWarning}, {"module": "an_app"}, {"lineno": 7}],
    ids=["category", "module", "line"],
)
def test_a_narrower_filter_with_the_stale_deletes_message_does_not_stand_for_the_stores(
    narrower: dict[str, Any],
) -> None:
    """Cody S1 (round 4): an app's filter with the same message but a narrower category, module or line does not
    hide the stale delete, so the store still installs its own."""
    import warnings

    from bast.ai.usage_store import STALE_DELETE, _ignore_stale_deletes  # pyright: ignore[reportPrivateUsage]

    with warnings.catch_warnings():
        warnings.resetwarnings()
        warnings.filterwarnings("ignore", message=STALE_DELETE, **narrower)
        _ignore_stale_deletes()
        store_filter = ("ignore", STALE_DELETE, Warning, None, 0)
        assert [(a, m.pattern if m else None, c, mod, line) for a, m, c, mod, line in warnings.filters][0] == store_filter


# --- SQLite: the row and its total on the action's session (Quinn L2, M-e) ---------------------------------


@pytest.mark.skipif(not ON_SQLITE, reason="SQLite only: the row and its total go on the action's session")
async def test_on_sqlite_a_failed_total_on_the_actions_session_leaves_no_row_counted_without_it(
    fake: FakeDriver, store: DatabaseUsage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The row and its total are one savepoint in the action's transaction: a total that fails takes its row
    back with it, and the retry writes both once the action has let go of SQLite's write lock."""
    from bast.ai.models import AiTotal

    real = AiTotal.save
    fails = [1]

    async def save(total: Any) -> None:
        if fails[0]:
            fails[0] -= 1
            raise OSError("disk I/O error")
        await real(total)

    monkeypatch.setattr(AiTotal, "save", save)
    org = await new_organization("Acme")
    fake.script(reply())
    await run_action(spec_for(_write_then_ask()), {"fail": False}, actor=bast.system("t"), organization_id=org, via="internal")
    await asyncio.wait_for(store.drained(), timeout=10)
    assert len(await usage_rows()) == 1
    assert await _totals() == [(org, current_month(), 24)]


@pytest.mark.skipif(not ON_SQLITE, reason="SQLite only: the row and its total go on the action's session")
async def test_on_sqlite_a_total_on_the_actions_session_is_not_remembered(fake: FakeDriver, store: DatabaseUsage) -> None:
    """Quinn M-e: that total is not committed until the action is, and can still roll back with it."""
    org = await new_organization("Acme")
    fake.script(reply())
    await run_action(spec_for(_write_then_ask()), {"fail": False}, actor=bast.system("t"), organization_id=org, via="internal")
    assert store._remembered(org, current_month()) is None  # pyright: ignore[reportPrivateUsage]


# --- calls gathered in one action share its session (R48, Cody H1) -------------------------------------------


def _gather_in_one_action(write_first: bool) -> Any:
    from bast.actions import Action
    from bast.organizations import Organization

    class GatherCalls(Action):
        """Queries (or writes), then asks the model three times at once."""

        policy = "public"

        async def handle(self, ctx: bast.Context) -> list[str]:
            from bast import ai

            if write_first:
                await Organization(name="Gathered", slug="gathered").save()  # SQLite: the records go on this session
            else:
                await Organization.query().count()  # the checks read on this session (R36)
            answers = await asyncio.gather(*(ai.generate("hi") for _ in range(3)), return_exceptions=True)
            return [answer if isinstance(answer, str) else type(answer).__name__ for answer in answers]

    return GatherCalls


@pytest.mark.parametrize("write_first", [False, True], ids=["queried", "wrote"])
@pytest.mark.parametrize("limit", [None, Decimal(1)], ids=["no-limit", "limit"])
async def test_calls_gathered_in_an_action_that_holds_its_connection_all_answer(
    fake: FakeDriver,
    store: DatabaseUsage,
    write_first: bool,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cody H1: the checks (and on SQLite the records) of calls gathered in one action use the action's one
    session; they take turns on it (a lock kept on the context), so none is refused, and nothing is logged as an
    outage of the usage store. Each caller waits for its record however long it takes, so a slow machine's
    timeout is not taken for an outage."""
    waiting_for_every_write(monkeypatch)
    org = await new_organization("Acme")
    fake.script(reply("a"), reply("b"), reply("c"))
    answers = await run_action(
        spec_for(_gather_in_one_action(write_first)), {}, actor=bast.system("t"), organization_id=org, via="internal"
    )
    await asyncio.wait_for(store.drained(), timeout=10)
    assert sorted(answers) == ["a", "b", "c"]
    assert [r.getMessage() for r in caplog.records if r.name == "bast.ai.usage_store" and r.levelno >= 30] == []
    assert len(await usage_rows()) == 3
    assert await _totals() == [(org, current_month(), 72)]


@pytest.mark.parametrize("limit", [Decimal(1)])
async def test_a_check_error_that_is_not_an_outage_is_not_logged_as_one(
    fake: FakeDriver, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A misuse of the session (SQLAlchemy's `InvalidRequestError`, say) is Bast's fault, not the database's: the
    call is refused with an internal error, logged at error level by its type, never as the store being down."""
    from bast.errors import AiUnavailable, BastError

    async def misused(self: DatabaseUsage, organization_id: int | None) -> None:
        from sqlalchemy.exc import InvalidRequestError

        raise InvalidRequestError("concurrent operations are not permitted")

    monkeypatch.setattr(DatabaseUsage, "_limit_for", misused)
    fake.script(reply())
    with pytest.raises(BastError) as raised:
        async with in_org(None):
            from bast import ai

            await ai.generate("hi")
    assert not isinstance(raised.value, AiUnavailable)
    logged = [(r.levelname, r.getMessage()) for r in caplog.records if r.name == "bast.ai.usage_store"]
    assert logged == [("ERROR", "AI usage limit check failed (InvalidRequestError), not an outage: the call is refused")]
    assert fake.requests == []


# --- what counts as an outage (R51, Quinn M1 and L1) -----------------------------------------------------------


def _conflict() -> Exception:
    from bast.ai.usage_store import _Conflict  # pyright: ignore[reportPrivateUsage]

    return _Conflict()


def _named(name: str, module: str, base: type[Exception] = Exception) -> type[Exception]:
    return type(name, (base,), {"__module__": module})


@pytest.mark.parametrize(
    ("error", "outage"),
    [
        pytest.param(OSError("connection refused"), True, id="oserror"),
        pytest.param(TimeoutError(), True, id="builtin-timeout"),
        pytest.param(sa_exc.OperationalError("SELECT 1", {}, Exception("gone")), True, id="dbapi-error"),
        pytest.param(sa_exc.TimeoutError("QueuePool limit reached"), True, id="pool-timeout"),
        pytest.param(sa_exc.DisconnectionError("connection invalidated"), True, id="disconnection"),
        pytest.param(sa_exc.InvalidRequestError("concurrent operations"), False, id="misused-session"),
        pytest.param(_named("TimeoutError", "an_app.errors")(), False, id="timeout-of-another-module"),
        pytest.param(_named("DisconnectionError", "an_app.errors")(), False, id="disconnection-of-another-module"),
        pytest.param(InvalidInput("a unique key refused the row"), True, id="kept-conflicting-insert"),
        pytest.param(_conflict(), True, id="kept-conflicting-delete"),
        pytest.param(RuntimeError("a bug"), False, id="anything-else"),
    ],
)
def test_what_counts_as_an_outage(error: Exception, outage: bool) -> None:
    """The database could not be used (a connection, a driver's error, SQLAlchemy's pool giving up or a dropped
    connection, matched by name and module) is an outage; a misused session or any other error is a fault."""
    from bast.ai.usage_store import _outage  # pyright: ignore[reportPrivateUsage]

    assert _outage(error) is outage


async def test_an_increment_that_keeps_conflicting_is_queued_as_an_outage(
    store: DatabaseUsage, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Quinn L1: an increment that still conflicts after `TOTAL_ATTEMPTS` tries is contention on the database, not
    a fault: the record is queued, and the log says the store was unavailable, not that Bast has a bug."""
    import bast.ai.usage_store as usage_store

    real = usage_store._set_total  # pyright: ignore[reportPrivateUsage]
    conflicting = [True]
    tries = 0

    async def always_conflicting(key: int, month: str, current: Any, total_micros: int) -> None:
        nonlocal tries
        if conflicting[0]:
            tries += 1
            raise _conflict()
        await real(key, month, current, total_micros)

    monkeypatch.setattr(usage_store, "_set_total", always_conflicting)
    monkeypatch.setattr(usage_store, "TOTAL_ATTEMPTS", 3)
    waiting_for_every_write(monkeypatch)  # the log names the write's own error, never the caller's timeout
    monkeypatch.setattr(usage_store, "RETRY_FIRST_WAIT", 60.0)  # stays queued for the test
    org = await new_organization("Acme")
    await store.record(_row(org))
    await settled()
    assert tries == 3
    assert len(store._pending) == 1  # pyright: ignore[reportPrivateUsage]
    logged = [(r.levelname, r.getMessage()) for r in caplog.records if r.name == "bast.ai.usage_store"]
    assert logged == [(
        "WARNING",
        "AI usage store (database) unavailable during a record (_Conflict): the record is queued for retry"
        " (1 queued, 0 dropped as the queue was full, since the last warning)",
    )]
    conflicting[0] = False  # the teardown's drain writes it
