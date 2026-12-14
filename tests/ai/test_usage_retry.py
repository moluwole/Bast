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
from tests.ai.usage_app import build, database_url, in_org, new_organization, reply, tables, usage_rows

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
    """`AiUsage.save` that fails (`OSError`) or hangs while told to, then writes for real."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, mode: str = "fail") -> None:
        from bast.ai.models import AiUsage

        self.mode: str | None = mode
        self.real = AiUsage.save
        flaky = self

        async def save(record: Any) -> None:
            if flaky.mode == "fail":
                raise OSError("connection refused")
            if flaky.mode == "hang":
                await asyncio.Event().wait()
            await flaky.real(record)

        monkeypatch.setattr(AiUsage, "save", save)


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
    assert (RECORD_TIMEOUT, RETRY_QUEUE_SIZE, SHUTDOWN_DRAIN_TIMEOUT) == (2, 1000, 5)


async def test_a_record_that_hangs_returns_at_its_timeout_and_lands_later(
    store: DatabaseUsage, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("bast.ai.usage_store.RECORD_TIMEOUT", 0.05)
    flaky = FlakySave(monkeypatch, "hang")
    await asyncio.wait_for(store.record(_row()), timeout=5)  # bounded by the record's timeout, not the store's
    assert await usage_rows() == []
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
