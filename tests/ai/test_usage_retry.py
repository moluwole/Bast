"""A usage record that cannot be written in time (R37): bounded by its own short timeout, kept in a bounded queue
and written later by a background retry, so a record never holds its caller up and is not lost to a brief outage
or a starved pool. Shutdown makes one bounded last attempt and logs what was lost."""

import asyncio
import logging
from collections import deque
from collections.abc import AsyncGenerator, AsyncIterator, Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

import bast
from bast import Bast
from bast.actions import Action, spec_for
from bast.ai.drivers.fake import FakeDriver
from bast.ai.usage_store import RECORD_TIMEOUT, RETRY_QUEUE_SIZE, SHUTDOWN_DRAIN_TIMEOUT, DatabaseUsage, UsageRow
from bast.hooks import get_hooks
from bast.pipeline import run_action
from bast.testing.ai import fake_ai
from tests.ai.usage_app import (
    STARVED_POOL,
    build,
    database_url,
    holding_the_only_connection,
    in_org,
    new_organization,
    reply,
    settled,
    tables,
    usage_rows,
)

ON_SQLITE = database_url(Path(".")).startswith("sqlite")


@pytest.fixture
async def app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None) -> AsyncIterator[Bast]:
    async with tables(build(tmp_path, monkeypatch)) as built:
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
        await ai.usage.close()  # no retry left running past the test


class FlakySave:
    """`AiUsage.save` that fails (`OSError`) or hangs while told to, then writes for real; a record whose action
    is in `bad` always fails (a row the database refuses). A save that hangs carries on once `mode` changes, as
    a write stuck on a database that comes back does: a write is never cancelled for being slow (17tnw2btr75)."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, mode: str = "fail") -> None:
        from bast.ai.models import AiUsage

        self.resumed = asyncio.Event()
        self._mode: str | None = mode
        self.bad: set[str] = set()
        self.real = AiUsage.save
        self.saves = 0
        flaky = self

        async def save(record: Any) -> None:
            flaky.saves += 1
            if flaky.mode == "fail" or record.action in flaky.bad:
                raise OSError("connection refused")
            if flaky.mode == "hang":
                await flaky.resumed.wait()
            await flaky.real(record)

        monkeypatch.setattr(AiUsage, "save", save)

    @property
    def mode(self) -> str | None:
        return self._mode

    @mode.setter
    def mode(self, mode: str | None) -> None:
        self._mode = mode
        if mode != "hang":
            self.resumed.set()


def _row(organization_id: int | None = None, action: str = "test.call") -> UsageRow:
    return UsageRow(
        organization_id=organization_id, actor_type="system", actor_id="tester", action=action, via="internal",
        purpose="generate", named_model="default", provider="main", provider_model="m-1", input_tokens=1,
        output_tokens=1, cache_read_tokens=0, cache_write_tokens=0, duration_ms=1, outcome="succeeded",
        cost=Decimal("0.000024"),
    )


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        r.getMessage() for r in caplog.records if r.name == "bast.ai.usage_store" and r.levelno == logging.WARNING
    ]


def test_the_bounds_are_module_constants() -> None:
    import bast.ai.usage_store as usage_store

    assert (RECORD_TIMEOUT, RETRY_QUEUE_SIZE, SHUTDOWN_DRAIN_TIMEOUT) == (0.5, 1000, 5)  # R46: 0.5 s a record
    assert (usage_store.WRITES_MAX, usage_store.SHUTDOWN_CANCEL_GRACE) == (4, 1.0)


async def test_a_record_that_hangs_returns_at_its_timeout_and_lands_later(
    store: DatabaseUsage, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("bast.ai.usage_store.RECORD_TIMEOUT", 0.05)
    flaky = FlakySave(monkeypatch, "hang")
    await asyncio.wait_for(store.record(_row()), timeout=5)  # bounded by the record's timeout, not the store's
    assert await usage_rows(settle=False) == []  # its write still hangs
    flaky.mode = None
    await asyncio.wait_for(store.drained(), timeout=10)
    [row] = await usage_rows()
    assert (row.action, row.cost_micros) == ("test.call", 24)


async def test_a_failed_record_is_retried_until_it_lands(store: DatabaseUsage, monkeypatch: pytest.MonkeyPatch) -> None:
    flaky = FlakySave(monkeypatch)
    org = await new_organization("Acme")
    await store.record(_row(org, "first"))
    await store.record(_row(None, "second"))
    assert await usage_rows() == []
    flaky.mode = None
    await asyncio.wait_for(store.drained(), timeout=10)
    assert [(r.action, r.organization_id) for r in await usage_rows()] == [("first", org), ("second", None)]


async def test_a_retry_that_fails_for_another_reason_is_not_logged_as_an_outage(
    store: DatabaseUsage, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Quinn L1: the retry logs a failure that is not the database being down by its type, at error level, and
    tries again; only an outage is logged as one."""
    flaky = FlakySave(monkeypatch)
    await store.record(_row())  # an outage: queued
    real = flaky.real

    async def broken_once(self: Any) -> None:
        flaky.real = real
        raise RuntimeError("a bug")

    flaky.mode = None
    flaky.real = broken_once  # the retry's first write fails with a fault, the next one lands
    await asyncio.wait_for(store.drained(), timeout=10)
    assert len(await usage_rows()) == 1
    logged = [(r.levelname, r.getMessage()) for r in caplog.records if r.name == "bast.ai.usage_store"]
    assert logged == [
        ("WARNING", "AI usage store (database) unavailable during a record (OSError): the record is queued for retry"
                    " (1 queued, 0 dropped as the queue was full, since the last warning)"),
        ("ERROR", "AI usage retry failed (RuntimeError), not an outage: it is tried again"),
    ]


async def test_a_full_queue_drops_the_oldest_and_says_how_many(
    store: DatabaseUsage, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr("bast.ai.usage_store.RETRY_QUEUE_SIZE", 2)
    flaky = FlakySave(monkeypatch)
    monkeypatch.setattr("bast.ai.usage_store.OUTAGE_LOG_EVERY", 0.0)  # every warning, to read each count
    for action in ("one", "two", "three"):
        await store.record(_row(action=action))
    assert _warnings(caplog)[-1].endswith(
        "the record is queued for retry (1 queued, 1 dropped as the queue was full, since the last warning)"
    )
    flaky.mode = None
    await asyncio.wait_for(store.drained(), timeout=10)
    assert [r.action for r in await usage_rows()] == ["two", "three"]


async def test_the_record_warning_counts_what_was_queued_since_the_last_one(
    store: DatabaseUsage, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    clock = [0.0]
    monkeypatch.setattr(store, "_outages", type(store._outages)("database", lambda: clock[0]))  # pyright: ignore[reportPrivateUsage]
    flaky = FlakySave(monkeypatch)
    await store.record(_row())
    await store.record(_row())
    await store.record(_row())
    clock[0] = 61.0
    await store.record(_row())
    first, second = _warnings(caplog)
    assert first == (
        "AI usage store (database) unavailable during a record (OSError): the record is queued for retry "
        "(1 queued, 0 dropped as the queue was full, since the last warning)"
    )
    assert second.endswith("(3 queued, 0 dropped as the queue was full, since the last warning)")
    flaky.mode = None
    await asyncio.wait_for(store.drained(), timeout=10)
    assert len(await usage_rows()) == 4


async def test_the_check_warning_says_the_call_is_refused(
    fake: FakeDriver, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from bast import ai
    from bast.errors import AiUnavailable

    async def down(*args: object) -> None:
        raise OSError("connection refused")

    monkeypatch.setattr(DatabaseUsage, "_limit_for", down)
    fake.script(reply())
    with pytest.raises(AiUnavailable):
        async with in_org(None):
            await ai.generate("hi")
    assert _warnings(caplog) == [
        "AI usage store (database) unavailable during a limit check (OSError): the call is refused"
    ]


async def test_shutdown_writes_what_is_queued(store: DatabaseUsage, monkeypatch: pytest.MonkeyPatch) -> None:
    flaky = FlakySave(monkeypatch)
    await store.record(_row(action="queued"))
    flaky.mode = None
    await asyncio.wait_for(store.close(), timeout=SHUTDOWN_DRAIN_TIMEOUT + 1)
    assert [r.action for r in await usage_rows()] == ["queued"]


async def test_shutdown_logs_what_it_could_not_write(
    store: DatabaseUsage, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr("bast.ai.usage_store.SHUTDOWN_DRAIN_TIMEOUT", 0.1)
    monkeypatch.setattr("bast.ai.usage_store.RECORD_TIMEOUT", 0.05)
    FlakySave(monkeypatch, "hang")
    await store.record(_row())
    await store.record(_row())
    await asyncio.wait_for(store.close(), timeout=5)
    assert _warnings(caplog)[-1] == (
        "AI usage store (database): 2 usage records could not be written before shutdown (TimeoutError) and are lost"
    )


@pytest.mark.skipif(ON_SQLITE, reason="server databases: SQLite keeps its own pool")
async def test_a_starved_pool_does_not_fail_the_group_and_every_row_lands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None
) -> None:
    """Vera's starvation case: a pool of 2 + 0 and 3 concurrent actions that wrote first. The checks read on each
    action's own connection (R36); a record that cannot get a connection times out, is queued, and is written once
    an action frees its connection (R37)."""
    from bast.organizations import Organization

    monkeypatch.setattr("bast.ai.usage_store.RECORD_TIMEOUT", 0)  # no caller waits: every record takes the slow path (Quinn F6)

    class WriteThenAsk(Action):
        """Writes a record, then asks the model."""

        policy = "public"

        async def handle(self, ctx: bast.Context, n: int) -> str:
            from bast import ai

            await Organization(name=f"Written {n}", slug=f"written-{n}").save()
            return await ai.generate("hi")

    built = build(
        tmp_path, monkeypatch, ai_usage_limit=Decimal(5), database_pool_size=2, database_max_overflow=0,
        database_pool_timeout=10,
    )
    async with tables(built):
        org = await new_organization("Acme")
        with fake_ai(built) as fake:
            fake.script(reply("a"), reply("b"), reply("c"))
            answers = await asyncio.wait_for(
                asyncio.gather(*(
                    run_action(spec_for(WriteThenAsk), {"n": n}, actor=bast.system("t"), organization_id=org,
                               via="internal")
                    for n in range(3)
                )),
                timeout=8,
            )
            assert sorted(answers) == ["a", "b", "c"]
            ai_runtime = get_hooks().ai
            assert ai_runtime is not None and isinstance(ai_runtime.usage, DatabaseUsage)
            await asyncio.wait_for(ai_runtime.usage.drained(), timeout=10)
            assert [r.outcome for r in await usage_rows()] == ["succeeded"] * 3
            await ai_runtime.usage.close()


@pytest.mark.skipif(ON_SQLITE, reason="server databases: SQLite keeps its own pool")
async def test_a_record_that_cannot_get_a_pooled_connection_is_queued_as_an_outage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None, caplog: pytest.LogCaptureFixture
) -> None:
    """Quinn M1 (R51), the record's side: SQLAlchemy's pool `TimeoutError` (here before the record's own timeout)
    is an outage, so the record is queued and logged as the store being down, and lands once the pool frees."""
    monkeypatch.setattr("bast.ai.usage_store.RECORD_TIMEOUT", 5.0)  # the pool gives up first, at 0.3 s
    monkeypatch.setattr("bast.ai.usage_store.RETRY_FIRST_WAIT", 60.0)  # no retry while the pool is held
    async with tables(build(tmp_path, monkeypatch, **STARVED_POOL)):
        ai_runtime = get_hooks().ai
        assert ai_runtime is not None and isinstance(ai_runtime.usage, DatabaseUsage)
        store = ai_runtime.usage
        try:
            async with holding_the_only_connection():
                await asyncio.wait_for(store.record(_row()), timeout=4)
                assert len(store._pending) == 1  # pyright: ignore[reportPrivateUsage]
            logged = [(r.levelname, r.getMessage()) for r in caplog.records if r.name == "bast.ai.usage_store"]
            assert logged == [(
                "WARNING",
                "AI usage store (database) unavailable during a record (TimeoutError): the record is queued for retry"
                " (1 queued, 0 dropped as the queue was full, since the last warning)",
            )]
        finally:
            await store.close()  # the shutdown drain writes it, the pool free again
        assert [r.action for r in await usage_rows()] == ["test.call"]


# --- the shutdown drain (Cody L1, L2; Quinn L3) ------------------------------------------------------------


async def test_shutdown_writes_each_queued_record_on_its_own_so_a_bad_one_loses_only_itself(
    store: DatabaseUsage, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    flaky = FlakySave(monkeypatch)
    monkeypatch.setattr("bast.ai.usage_store.RETRY_FIRST_WAIT", 60.0)  # the retry never runs: shutdown writes them
    for action in ("one", "bad", "three"):
        await store.record(_row(action=action))
    flaky.mode = None
    flaky.bad = {"bad"}
    await asyncio.wait_for(store.close(), timeout=SHUTDOWN_DRAIN_TIMEOUT + 1)
    assert [r.action for r in await usage_rows()] == ["one", "three"]
    assert _warnings(caplog)[-1] == (
        "AI usage store (database): 1 usage records could not be written before shutdown (OSError) and are lost"
    )


async def test_shutdown_writes_a_record_queued_while_it_drains(
    store: DatabaseUsage, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Quinn L3: a late writer (a job still running) queues a record while the drain is writing: the drain
    writes it too, rather than clearing it unlogged."""
    monkeypatch.setattr("bast.ai.usage_store.RECORD_TIMEOUT", 0.05)
    monkeypatch.setattr("bast.ai.usage_store.RETRY_FIRST_WAIT", 60.0)
    flaky = FlakySave(monkeypatch)
    await store.record(_row(action="early"))
    flaky.mode = None
    real = DatabaseUsage._write  # pyright: ignore[reportPrivateUsage]
    draining, release = asyncio.Event(), asyncio.Event()

    async def held(self: DatabaseUsage, batch: list[Any], **kwargs: Any) -> Any:
        if not draining.is_set():
            draining.set()
        await release.wait()  # every write waits: the drain's first, and the late record's (it times out)
        return await real(self, batch, **kwargs)

    monkeypatch.setattr(DatabaseUsage, "_write", held)
    closing = asyncio.ensure_future(store.close())
    await asyncio.wait_for(draining.wait(), timeout=5)
    await store.record(_row(action="late"))  # times out against the held write: queued during the drain
    release.set()
    await asyncio.wait_for(closing, timeout=SHUTDOWN_DRAIN_TIMEOUT + 1)
    assert sorted(r.action for r in await usage_rows()) == ["early", "late"]
    assert not any("are lost" in message for message in _warnings(caplog))


async def test_a_driver_that_fails_to_close_does_not_stop_the_usage_drain(
    app: Bast, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Cody L2: a driver's `close()` that raises is logged (its name and the error's type) and the shutdown
    carries on: the queued usage is still written."""
    flaky = FlakySave(monkeypatch)
    monkeypatch.setattr("bast.ai.usage_store.RETRY_FIRST_WAIT", 60.0)
    ai = get_hooks().ai
    assert ai is not None and isinstance(ai.usage, DatabaseUsage)
    await ai.usage.record(_row(action="queued"))
    flaky.mode = None

    async def broken_close(self: FakeDriver) -> None:
        raise RuntimeError("the SDK's client is already closed: sk-secret")

    monkeypatch.setattr(FakeDriver, "close", broken_close)
    for hook in get_hooks().shutdown:
        await hook()
    assert [r.action for r in await usage_rows()] == ["queued"]
    failures = [r.getMessage() for r in caplog.records if r.name == "bast.modules.ai"]
    assert failures == ["AI driver main failed to close (RuntimeError); shutdown carries on"]
    assert "sk-secret" not in caplog.text


# --- the retry's own rules (Quinn L4) ----------------------------------------------------------------------


async def test_the_retry_waits_double_after_each_failure_up_to_its_cap(
    store: DatabaseUsage, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("bast.ai.usage_store.RETRY_FIRST_WAIT", 1.0)
    monkeypatch.setattr("bast.ai.usage_store.RETRY_MAX_WAIT", 5.0)
    flaky = FlakySave(monkeypatch)
    waits: list[float] = []
    real_sleep = asyncio.sleep

    async def sleep(seconds: float) -> None:
        waits.append(seconds)
        if len(waits) >= 6:
            flaky.mode = None  # the database comes back
        await real_sleep(0)

    monkeypatch.setattr("bast.ai.usage_store.asyncio.sleep", sleep)
    await store.record(_row())
    await asyncio.wait_for(store.drained(), timeout=10)
    assert waits == [1.0, 2.0, 4.0, 5.0, 5.0, 5.0]
    assert len(await usage_rows()) == 1


async def test_the_retry_writes_the_queue_a_batch_at_a_time(store: DatabaseUsage, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("bast.ai.usage_store.RETRY_BATCH", 2)
    flaky = FlakySave(monkeypatch)
    for n in range(5):
        await store.record(_row(action=f"r{n}"))
    batches: list[int] = []
    real = DatabaseUsage._write  # pyright: ignore[reportPrivateUsage]

    async def counted(self: DatabaseUsage, batch: list[Any], **kwargs: Any) -> Any:
        batches.append(len(batch))
        return await real(self, batch, **kwargs)

    monkeypatch.setattr(DatabaseUsage, "_write", counted)
    flaky.mode = None
    await asyncio.wait_for(store.drained(), timeout=10)
    assert batches == [2, 2, 1]
    assert [r.action for r in await usage_rows()] == [f"r{n}" for n in range(5)]


async def test_a_write_out_of_conflict_attempts_is_queued(store: DatabaseUsage, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every attempt conflicts (`InvalidInput`, as a unique key's refusal is): after `TOTAL_ATTEMPTS`, the
    record goes to the retry queue like any failed write, and lands once the conflicts stop."""
    from bast.ai.models import AiTotal
    from bast.errors import InvalidInput

    monkeypatch.setattr("bast.ai.usage_store.TOTAL_ATTEMPTS", 3)
    real = AiTotal.save
    conflicts = [0]
    conflicting = True

    async def save(total: Any) -> None:
        if conflicting:
            conflicts[0] += 1
            raise InvalidInput("unique")
        await real(total)

    monkeypatch.setattr(AiTotal, "save", save)
    await store.record(_row())
    await settled()  # CI run 49461863599: under load the caller stopped waiting before its first attempt ran
    assert conflicts[0] == 3
    assert await usage_rows() == []  # each attempt rolled its row back
    conflicting = False
    await asyncio.wait_for(store.drained(), timeout=10)
    assert len(await usage_rows()) == 1


async def test_shutdown_says_how_many_were_dropped_from_a_full_queue_since_start_up(
    store: DatabaseUsage, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr("bast.ai.usage_store.RETRY_QUEUE_SIZE", 1)
    flaky = FlakySave(monkeypatch)
    for action in ("one", "two", "three"):
        await store.record(_row(action=action))
    flaky.mode = None
    await asyncio.wait_for(store.close(), timeout=SHUTDOWN_DRAIN_TIMEOUT + 1)
    assert _warnings(caplog)[-1] == (
        "AI usage store (database): 2 usage records were dropped from a full retry queue since start-up"
    )


# --- a record that outlasts its timeout is not cancelled (17tnw2btr75) -------------------------------------


async def test_a_write_that_outlasts_the_record_timeout_is_not_cancelled_and_lands(
    store: DatabaseUsage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The caller stops waiting at `RECORD_TIMEOUT`, but its write is not cancelled mid-transaction: cancelled
    inside the driver, a write's connection is torn down rather than rolled back, and on SQLite that left its
    write lock held for good (CI run 49459926138). The record counts as queued meanwhile (R44), and lands."""
    import bast.ai.usage_store as usage_store

    monkeypatch.setattr(usage_store, "RECORD_TIMEOUT", 0.05)
    real = usage_store._save_records  # pyright: ignore[reportPrivateUsage]
    release, cancelled = asyncio.Event(), list[bool]()

    async def slow(batch: list[dict[str, Any]], **kwargs: Any) -> Any:
        try:
            await release.wait()  # inside the write's transaction, past the caller's timeout
        except asyncio.CancelledError:
            cancelled.append(True)
            raise
        return await real(batch, **kwargs)

    monkeypatch.setattr(usage_store, "_save_records", slow)
    org = await new_organization("Acme")
    await asyncio.wait_for(store.record(_row(org)), timeout=5)  # returns at the record's timeout
    assert await store.total(org, usage_store.current_month()) == Decimal("0.000024")  # counted while in flight
    release.set()
    await asyncio.wait_for(store.drained(), timeout=10)
    assert cancelled == []
    assert [r.cost_micros for r in await usage_rows()] == [24]
    assert await store.total(org, usage_store.current_month()) == Decimal("0.000024")  # once, not twice
    assert store._pending == deque()  # pyright: ignore[reportPrivateUsage]
    assert store._unwritten == set()  # pyright: ignore[reportPrivateUsage]


@pytest.mark.skipif(not ON_SQLITE, reason="SQLite: one write lock for the whole file")
async def test_on_sqlite_concurrent_records_past_their_timeout_all_land_and_leave_the_lock_free(
    store: DatabaseUsage, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """CI run 49459926138: concurrent records on SQLite wait their turn for its one write lock, and those that ran
    past their timeout were cancelled inside the driver. A cancelled connection was torn down, not rolled back,
    and could stay open in SQLite with its transaction and the write lock held: every later write failed with
    "database is locked", the queue never drained and teardown could not drop the tables. A timeout short
    enough that most writes outlast it: they must all land, and leave the lock free."""
    import sqlite3

    import bast.ai.usage_store as usage_store

    monkeypatch.setattr(usage_store, "RECORD_TIMEOUT", 0.02)
    org = await new_organization("Acme")

    async def one(n: int) -> None:
        async with in_org(org, "test.concurrent"):
            await store.record(_row(org, action=f"r{n}"))

    await asyncio.gather(*(one(n) for n in range(20)))
    await asyncio.wait_for(store.drained(), timeout=10)
    assert len(await usage_rows()) == 20
    probe = sqlite3.connect(database_url(tmp_path).split("///", 1)[1], timeout=0)
    try:
        probe.execute("BEGIN IMMEDIATE")  # nobody holds the write lock any more
        probe.rollback()
    finally:
        probe.close()


# --- round 2: the late-write cap, the drain, the counts, other loops (17tnw2btr75) -------------------------


class HeldSaves:
    """`AiUsage.save` held until `release` is set, counting the first writes (not retries) inside it at once.
    `fail_first` saves fail (`OSError`) once released, as a write that ends badly after its caller left."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, fail_first: int = 0) -> None:
        import bast.ai.usage_store as usage_store
        from bast.ai.models import AiUsage

        self.release = asyncio.Event()
        self.saves = 0
        self.first_writes = 0
        self.peak_first_writes = 0
        self.fail_first = fail_first
        real_save, real_records = AiUsage.save, usage_store._save_records  # pyright: ignore[reportPrivateUsage]
        held = self

        async def save(record: Any) -> None:
            held.saves += 1
            await held.release.wait()
            if held.fail_first:
                held.fail_first -= 1
                raise OSError("connection reset")
            await real_save(record)

        async def records(batch: list[dict[str, Any]], *, landed_check: bool) -> Any:
            first = not landed_check
            if first:
                held.first_writes += 1
                held.peak_first_writes = max(held.peak_first_writes, held.first_writes)
            try:
                return await real_records(batch, landed_check=landed_check)
            finally:
                if first:
                    held.first_writes -= 1

        monkeypatch.setattr(AiUsage, "save", save)
        monkeypatch.setattr(usage_store, "_save_records", records)
        monkeypatch.setattr(usage_store, "RECORD_TIMEOUT", 0)  # no caller waits: every write outlasts its caller


async def test_writes_are_capped_and_the_rest_wait_their_turn(
    store: DatabaseUsage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Vera H1 and H2, Cody M1: with the database slow, at most `WRITES_MAX` writes run at once, those of
    callers still waiting and those past them alike, however many callers arrive together; the other records
    wait their turn (or, past their callers' wait, the queue), are counted, and all land once it is fast
    again. (Past the wait, the queue: the hung-write tests.)"""
    import bast.ai.usage_store as usage_store

    monkeypatch.setattr(usage_store, "WRITES_MAX", 2)
    held = HeldSaves(monkeypatch)
    monkeypatch.setattr(usage_store, "RECORD_TIMEOUT", None)  # every caller waits, all at once, with no clock
    org = await new_organization("Acme")
    records = [asyncio.ensure_future(store.record(_row(org))) for _ in range(10)]
    async def eight_waiting() -> None:
        while store._waiting_turn < 8:  # pyright: ignore[reportPrivateUsage]
            await store.changed()

    await asyncio.wait_for(eight_waiting(), timeout=5)
    assert len(store._first_writes) == 2  # pyright: ignore[reportPrivateUsage]
    assert await store.total(org, usage_store.current_month()) == Decimal("0.000240")  # all ten counted
    held.release.set()
    await asyncio.wait_for(asyncio.gather(*records), timeout=10)
    await asyncio.wait_for(store.drained(), timeout=10)
    assert held.peak_first_writes == 2
    assert len(await usage_rows()) == 10
    assert await store.total(org, usage_store.current_month()) == Decimal("0.000240")  # once each


async def test_shutdown_lets_running_writes_finish_then_writes_the_queue_and_loses_nothing(
    store: DatabaseUsage, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Vera M1: writes still running when shutdown begins (as 38bd2301's drain had none: it had cancelled
    them) must finish, and the queue behind them be written, within the bound: nothing is lost."""
    monkeypatch.setattr("bast.ai.usage_store.RETRY_FIRST_WAIT", 60.0)  # the retry never runs: shutdown writes it
    held = HeldSaves(monkeypatch)
    for _ in range(6):
        await store.record(_row())  # 4 late writes running (`WRITES_MAX`), 2 queued behind them
    pending = store._pending  # pyright: ignore[reportPrivateUsage]
    untried = {q.fields["record_id"] for q in pending if q.writing is None}
    assert len(untried) == 2
    real = DatabaseUsage._write  # pyright: ignore[reportPrivateUsage]
    drained: set[str] = set()

    async def write(self: DatabaseUsage, batch: list[Any], *, retrying: bool = False) -> Any:
        if retrying:
            drained.update(q.fields["record_id"] for q in batch)
        return await real(self, batch, retrying=retrying)

    monkeypatch.setattr(DatabaseUsage, "_write", write)
    closing = asyncio.ensure_future(store.close())
    await asyncio.sleep(0)  # the drain has begun (its first step is synchronous): it waits on the running writes
    assert store._draining  # pyright: ignore[reportPrivateUsage]
    assert not closing.done()
    held.release.set()
    await asyncio.wait_for(closing, timeout=SHUTDOWN_DRAIN_TIMEOUT + 1)
    assert untried <= drained  # it wrote the queued records (and, alongside, those whose write still ran)
    assert len(await usage_rows()) == 6  # each once
    assert not any("are lost" in message for message in _warnings(caplog))


async def test_shutdown_cancels_a_write_still_running_at_its_bound_and_counts_it_lost(
    store: DatabaseUsage, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Quinn F3: a write that never ends is cancelled once the drain's bound has passed, waited for, and its
    record counted in the loss (the bound holds by construction: the write is never released)."""
    monkeypatch.setattr("bast.ai.usage_store.SHUTDOWN_DRAIN_TIMEOUT", 0.05)
    HeldSaves(monkeypatch)
    await store.record(_row())
    [write] = store._first_writes  # pyright: ignore[reportPrivateUsage]
    await asyncio.wait_for(store.close(), timeout=5)
    assert write.cancelled()
    assert store._first_writes == set()  # pyright: ignore[reportPrivateUsage]
    assert _warnings(caplog)[-1] == (
        "AI usage store (database): 1 usage records could not be written before shutdown (TimeoutError) and are lost"
    )


async def test_a_write_that_fails_after_its_caller_left_is_retried_and_lands_once(
    store: DatabaseUsage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Quinn F5: the caller has stopped waiting, then its write fails: the record, queued and counted all along,
    is written by the retry, once."""
    import bast.ai.usage_store as usage_store

    held = HeldSaves(monkeypatch, fail_first=1)
    org = await new_organization("Acme")
    await store.record(_row(org))
    assert len(store._pending) == 1  # pyright: ignore[reportPrivateUsage]
    assert await store.total(org, usage_store.current_month()) == Decimal("0.000024")
    held.release.set()
    await asyncio.wait_for(store.drained(), timeout=10)
    assert held.saves == 2  # the first write, which failed, and the retry's
    assert [r.cost_micros for r in await usage_rows()] == [24]
    assert await store.total(org, usage_store.current_month()) == Decimal("0.000024")
    assert store._pending == deque()  # pyright: ignore[reportPrivateUsage]


async def test_a_record_dropped_from_a_full_queue_while_its_write_runs_still_counts(
    store: DatabaseUsage, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Vera M2: a full queue drops its oldest record, but that record's write is still running: it is still
    counted, not reported dropped, and lands."""
    import bast.ai.usage_store as usage_store

    monkeypatch.setattr(usage_store, "RETRY_QUEUE_SIZE", 1)
    held = HeldSaves(monkeypatch)
    org = await new_organization("Acme")
    await store.record(_row(org))
    await store.record(_row(org))  # the queue is full: the first record leaves it, its write still running
    assert len(store._pending) == 1  # pyright: ignore[reportPrivateUsage]
    assert await store.total(org, usage_store.current_month()) == Decimal("0.000048")  # both counted
    held.release.set()
    await asyncio.wait_for(store.drained(), timeout=10)
    assert len(await usage_rows()) == 2
    assert await store.total(org, usage_store.current_month()) == Decimal("0.000048")
    await store.close()
    assert not any("dropped" in message and "since start-up" in message for message in _warnings(caplog))


async def test_a_check_in_the_commit_of_a_record_counts_it_once(
    store: DatabaseUsage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Quinn F2, Vera M2: between a record's commit and its leaving the counts, a check reads the new total; it
    must not add the record again."""
    import contextlib

    import bast.ai.usage_store as usage_store

    real = usage_store._writing  # pyright: ignore[reportPrivateUsage]
    org = await new_organization("Acme")
    seen: list[Decimal] = []

    @contextlib.asynccontextmanager
    async def checked_after_commit() -> AsyncGenerator[Any]:
        async with real() as ctx:
            yield ctx
        # committed, and the record still counted as unwritten: a check now reads the table's 24
        seen.append(await store.total(org, usage_store.current_month()))

    monkeypatch.setattr(usage_store, "_writing", checked_after_commit)
    await store.record(_row(org))
    await settled()  # the write may outlast the caller's wait
    assert seen == [Decimal("0.000024")]


def test_a_late_write_of_a_closed_event_loop_neither_breaks_the_drain_nor_loses_its_record(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Cody M2: a record's late write was left running on an event loop that has since closed (per-run loops).
    On the next loop, shutdown must not wait on that write (`ValueError`), and must write the record."""
    import bast.ai.usage_store as usage_store

    store = DatabaseUsage(limit=None)
    written: list[str] = []

    async def write(self: DatabaseUsage, batch: list[Any], *, retrying: bool = False) -> dict[Any, int]:
        if not retrying:
            await asyncio.Event().wait()  # the first write never ends on its loop
        written.extend(queued.fields["action"] for queued in batch)
        self._landed(batch, {})  # pyright: ignore[reportPrivateUsage]
        return {}

    monkeypatch.setattr(DatabaseUsage, "_write", write)
    monkeypatch.setattr(usage_store, "RECORD_TIMEOUT", 0)
    monkeypatch.setattr(usage_store, "RETRY_FIRST_WAIT", 60.0)
    first = asyncio.new_event_loop()
    try:
        first.run_until_complete(store.record(_row(action="left behind")))
    finally:
        first.close()  # its write never finished, and never will
    assert len(store._late) == 1  # pyright: ignore[reportPrivateUsage]
    asyncio.run(store.close())
    assert written == ["left behind"]
    assert not any("are lost" in message for message in _warnings(caplog))


async def test_the_retry_ends_cleanly_when_its_queue_empties_while_it_sleeps(
    store: DatabaseUsage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A late write lands while the retry sleeps: the retry wakes to an empty queue and simply ends (it once
    waited on an empty set of writes, a `ValueError`)."""
    monkeypatch.setattr("bast.ai.usage_store.RETRY_FIRST_WAIT", 0.5)
    held = HeldSaves(monkeypatch)
    await store.record(_row())
    retrier = store._retrier  # pyright: ignore[reportPrivateUsage]
    assert retrier is not None
    held.release.set()
    await settled()  # the late write lands, well inside the retry's first wait
    assert store._pending == deque()  # pyright: ignore[reportPrivateUsage]
    await asyncio.wait_for(retrier, timeout=5)  # ends without an error
    assert len(await usage_rows()) == 1


# --- round 3: one hung write holds up only itself; the drain waits for records at the cap (17tnw2btr75) ----


class OneHungSave:
    """`AiUsage.save` hangs, until `release`, for the record whose action is "hung" (its first save only, if
    `once`); the others save at once."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, once: bool = False) -> None:
        from bast.ai.models import AiUsage

        self.release = asyncio.Event()
        real = AiUsage.save
        hung = self
        hangs = [0]

        async def save(record: Any) -> None:
            if record.action == "hung" and not (once and hangs[0]):
                hangs[0] += 1
                await hung.release.wait()
            await real(record)

        monkeypatch.setattr(AiUsage, "save", save)


async def _rows_until(count: int, store: DatabaseUsage) -> None:
    """Wait, on the store's own events, until `count` usage rows are in the table."""
    while len(await usage_rows(settle=False)) < count:
        await store.changed()


async def test_one_hung_write_does_not_hold_up_the_retry_of_the_queue(
    store: DatabaseUsage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cody M1, Vera M1: the retry finds every queued record's first write running (one of them hung) and
    waits; records queued after it, behind the cap, are still written while the hung write runs on."""
    import bast.ai.usage_store as usage_store

    monkeypatch.setattr(usage_store, "WRITES_MAX", 1)
    monkeypatch.setattr(usage_store, "RECORD_TIMEOUT", 0)
    monkeypatch.setattr(usage_store, "RETRY_FIRST_WAIT", 0)
    hung = OneHungSave(monkeypatch)
    try:
        await store.record(_row(action="hung"))  # takes the one slot, and keeps it
        for _ in range(10):
            await asyncio.sleep(0)  # the retry wakes and finds only the hung record, its write running
        for _ in range(3):
            await store.record(_row())  # at the cap: queued, with no write of their own
        await asyncio.wait_for(_rows_until(3, store), timeout=10)
        assert len(store._first_writes) == 1  # pyright: ignore[reportPrivateUsage]  # still hung
    finally:
        hung.release.set()
    await asyncio.wait_for(store.drained(), timeout=10)
    assert len(await usage_rows()) == 4


async def test_shutdown_writes_the_queue_alongside_a_hung_write_and_loses_nothing(
    store: DatabaseUsage, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Vera M1 (round 2): one first write hangs through the whole drain; the queued records are written anyway
    (and then the hung one, alongside its write): nothing is lost."""
    import bast.ai.usage_store as usage_store

    monkeypatch.setattr(usage_store, "WRITES_MAX", 1)
    monkeypatch.setattr(usage_store, "RECORD_TIMEOUT", 0)
    monkeypatch.setattr(usage_store, "RETRY_FIRST_WAIT", 60.0)  # the retry never runs: shutdown writes them
    OneHungSave(monkeypatch, once=True)  # never released
    await store.record(_row(action="hung"))
    for _ in range(5):
        await store.record(_row())
    await asyncio.wait_for(store.close(), timeout=SHUTDOWN_DRAIN_TIMEOUT + 2)
    assert len(await usage_rows(settle=False)) == 6
    assert not any("are lost" in message for message in _warnings(caplog))


async def test_shutdown_writes_the_records_still_waiting_their_turn(
    store: DatabaseUsage, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Cody L1 (round 2): at `WRITES_MAX` 4, two of six records wait their turn when shutdown begins; they are
    written, and nothing is logged lost."""
    import bast.ai.usage_store as usage_store

    held = HeldSaves(monkeypatch)
    monkeypatch.setattr(usage_store, "RECORD_TIMEOUT", None)  # the callers wait as long as it takes
    records = [asyncio.ensure_future(store.record(_row())) for _ in range(6)]
    async def two_waiting() -> None:
        while store._waiting_turn < 2:  # pyright: ignore[reportPrivateUsage]
            await store.changed()

    await asyncio.wait_for(two_waiting(), timeout=5)
    assert len(store._first_writes) == 4  # pyright: ignore[reportPrivateUsage]
    closing = asyncio.ensure_future(store.close())

    async def queued_for_the_drain() -> None:
        while store._waiting_turn:  # pyright: ignore[reportPrivateUsage]
            await store.changed()

    await asyncio.wait_for(queued_for_the_drain(), timeout=5)  # they queue themselves, writes still held
    held.release.set()
    await asyncio.wait_for(closing, timeout=SHUTDOWN_DRAIN_TIMEOUT + 1)
    await asyncio.wait_for(asyncio.gather(*records), timeout=5)
    assert len(await usage_rows(settle=False)) == 6
    assert not any("are lost" in message for message in _warnings(caplog))


async def test_a_dropped_record_whose_write_is_cancelled_stops_counting(
    store: DatabaseUsage, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Cody L2 (round 2): a record dropped from the full queue while its write ran, then that write cancelled
    (a loop's end, say): it is lost, counted as dropped, and no longer in the checks."""
    import bast.ai.usage_store as usage_store

    monkeypatch.setattr(usage_store, "RETRY_QUEUE_SIZE", 1)
    monkeypatch.setattr(usage_store, "RETRY_FIRST_WAIT", 60.0)
    held = HeldSaves(monkeypatch)
    org = await new_organization("Acme")
    await store.record(_row(org))
    [write] = store._late  # pyright: ignore[reportPrivateUsage]
    await store.record(_row(org))  # the queue is full: the first record leaves it, its write still running
    write.cancel()
    await asyncio.gather(write, return_exceptions=True)
    assert await store.total(org, usage_store.current_month()) == Decimal("0.000024")  # the second only
    assert store._dropped == 1  # pyright: ignore[reportPrivateUsage]
    held.release.set()  # the second record's write lands
    await settled()
    assert [r.cost_micros for r in await usage_rows()] == [24]


async def test_shutdown_cancels_a_retry_hung_in_its_write_after_its_grace_so_the_rest_land(
    store: DatabaseUsage, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Vera M1 (round 2), SQLite's one write lock: the retry hangs inside its transaction, holding the lock
    every other write needs. Shutdown gives it `SHUTDOWN_RETRY_GRACE`, then cancels it (as 38bd2301 did), so
    the writes behind it land, and the drain then writes the hung record too: nothing is lost."""
    import bast.ai.usage_store as usage_store
    from bast.ai.models import AiUsage

    monkeypatch.setattr(usage_store, "RECORD_TIMEOUT", 0)
    monkeypatch.setattr(usage_store, "RETRY_FIRST_WAIT", 0)
    monkeypatch.setattr(usage_store, "SHUTDOWN_RETRY_GRACE", 0.05)
    real = AiUsage.save
    lock, in_retry, never = asyncio.Lock(), asyncio.Event(), asyncio.Event()
    hung_saves = 0

    async def save(record: Any) -> None:
        nonlocal hung_saves
        async with lock:  # the database's one write lock
            if record.action == "hung":
                hung_saves += 1
                if hung_saves == 1:
                    raise OSError("connection reset")  # its first write fails: the retry has it
                if hung_saves == 2:
                    in_retry.set()
                    await never.wait()  # the retry hangs, holding the lock
            await real(record)

    monkeypatch.setattr(AiUsage, "save", save)
    await store.record(_row(action="hung"))
    await asyncio.wait_for(in_retry.wait(), timeout=5)
    for _ in range(3):
        await store.record(_row())  # their writes wait for the lock
    await asyncio.wait_for(store.close(), timeout=SHUTDOWN_DRAIN_TIMEOUT + 2)
    assert len(await usage_rows(settle=False)) == 4
    assert not any("are lost" in message for message in _warnings(caplog))


async def test_shutdown_writes_a_record_whose_first_write_hangs_alongside_it(
    store: DatabaseUsage, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Vera M1 (round 2): a first write hangs and never ends; once the queue is written, the drain writes that
    record again alongside it (as 38bd2301's drain wrote every queued record), so it is not lost, and it is
    in the table once."""
    import bast.ai.usage_store as usage_store
    from bast.ai.models import AiUsage

    monkeypatch.setattr(usage_store, "RECORD_TIMEOUT", 0)
    monkeypatch.setattr(usage_store, "RETRY_FIRST_WAIT", 60.0)  # the retry never runs: shutdown writes it
    real, never, saves = AiUsage.save, asyncio.Event(), [0]

    async def save(record: Any) -> None:
        saves[0] += 1
        if saves[0] == 1:
            await never.wait()  # the first write hangs, forever
        await real(record)

    monkeypatch.setattr(AiUsage, "save", save)
    await store.record(_row())
    [hung] = store._first_writes  # pyright: ignore[reportPrivateUsage]
    await asyncio.wait_for(store.close(), timeout=5)
    assert hung.cancelled()  # the redundant write, cancelled once its record was written
    assert len(await usage_rows(settle=False)) == 1
    assert not any("are lost" in message for message in _warnings(caplog))
