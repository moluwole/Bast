"""A usage record that cannot be written in time (R37): bounded by its own short timeout, kept in a bounded queue
and written later by a background retry, so a record never holds its caller up and is not lost to a brief outage
or a starved pool. Shutdown makes one bounded last attempt and logs what was lost."""

import asyncio
import logging
from collections.abc import AsyncIterator, Iterator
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
    assert (RECORD_TIMEOUT, RETRY_QUEUE_SIZE, SHUTDOWN_DRAIN_TIMEOUT) == (0.5, 1000, 5)  # R46: 0.5 s a record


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

    monkeypatch.setattr("bast.ai.usage_store.RECORD_TIMEOUT", 0.2)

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

    async def held(self: DatabaseUsage, batch: list[dict[str, Any]], **kwargs: Any) -> Any:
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

    async def counted(self: DatabaseUsage, batch: list[dict[str, Any]], **kwargs: Any) -> Any:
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
