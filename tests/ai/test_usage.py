"""Usage records: one row per attempt that reached a provider, written in a transaction of its own (a rolled-back
action's calls still count, a cancelled caller's too), with no audit entry, stamped with its UTC month."""

import asyncio
import logging
from collections.abc import AsyncIterator, Iterator
from decimal import Decimal
from pathlib import Path

import pytest

import bast
from bast import Bast
from bast.actions import Action, spec_for
from bast.hooks import get_hooks
from bast.ai.driver import ModelReply, ModelRequest, TemporaryError
from bast.ai.drivers.fake import FakeDriver
from bast.ai.usage_store import UsageRow, from_micros, to_micros
from bast.pipeline import run_action
from bast.testing.ai import fake_ai
from tests.ai.usage_app import build, database_url, frozen, in_org, new_organization, reply, tables, usage_rows


@pytest.fixture(autouse=True)
def no_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    def immediately(attempt: int) -> float:
        return 0.0

    monkeypatch.setattr("bast.ai.calling.backoff", immediately)


@pytest.fixture
async def app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None) -> AsyncIterator[Bast]:
    async with tables(build(tmp_path, monkeypatch)) as built:
        yield built


@pytest.fixture
def fake(app: Bast) -> Iterator[FakeDriver]:
    with fake_ai(app) as driver:
        yield driver


def test_micros_round_trip() -> None:
    assert to_micros(Decimal("0.000024")) == 24
    assert to_micros(Decimal("0.0000245")) == 25  # rounded up, so a limit errs safe (R26)
    assert to_micros(Decimal("0.0000241")) == 25
    assert from_micros(24) == Decimal("0.000024")
    assert from_micros(30) == Decimal("0.00003")


async def test_one_row_per_attempt(fake: FakeDriver) -> None:
    from bast import ai

    org = await new_organization("Acme")
    fake.script(TemporaryError("try again"), reply("hello"))
    async with in_org(org):
        assert await ai.generate("hi") == "hello"
    assert [row.outcome for row in await usage_rows()] == ["failed", "succeeded"]


async def _ask_in_failing_action(*, write_first: bool) -> None:
    from bast import ai
    from bast.organizations import Organization

    org = await new_organization("Acme")

    class AskThenFail(Action):
        """Asks the model and writes a record (in either order), then fails: its transaction rolls back."""

        policy = "public"

        async def handle(self, ctx: bast.Context) -> None:
            if write_first:
                await Organization(name="Rolled back", slug="rolled-back").save()
            await ai.generate("hi")
            if not write_first:
                await Organization(name="Rolled back", slug="rolled-back").save()
            raise RuntimeError("the action fails after the call")

    with pytest.raises(RuntimeError):
        await run_action(spec_for(AskThenFail), {}, actor=bast.system("tester"), organization_id=org, via="internal")
    [row] = await usage_rows()
    assert row.outcome == "succeeded"
    assert row.action == "ask_then_fail"
    async with in_org(None, "test.read"):
        assert await Organization.where(slug="rolled-back").count() == 0  # the action's own write is gone


async def test_rolled_back_action_still_counts(fake: FakeDriver) -> None:
    """The usage row is written in a transaction of its own, nested inside the action's: it commits on its own
    and stays when the action rolls back."""
    fake.script(reply())
    await _ask_in_failing_action(write_first=False)


ON_SQLITE = database_url(Path(".")).startswith("sqlite")


@pytest.mark.skipif(
    ON_SQLITE, reason="Postgres and MySQL: the usage row is written on its own connection, beside the action's lock"
)
async def test_rolled_back_action_that_wrote_first_still_counts(fake: FakeDriver) -> None:
    fake.script(reply())
    await _ask_in_failing_action(write_first=True)


def write_then_ask() -> type[Action]:
    """An action, declared inside the test (`fresh_process` forgets the ones declared at collection)."""

    class WriteThenAsk(Action):
        """Writes a record, then asks the model."""

        policy = "public"

        async def handle(self, ctx: bast.Context, fail: bool) -> None:
            from bast import ai
            from bast.organizations import Organization

            await Organization(name="Written", slug="written").save()
            await ai.generate("hi")
            if fail:
                raise RuntimeError("the action fails after the call")

    return WriteThenAsk


@pytest.mark.skipif(not ON_SQLITE, reason="SQLite only: its one writer is the action, so the row goes on its session")
async def test_action_that_wrote_first_counts_on_sqlite(fake: FakeDriver) -> None:
    from bast.organizations import Organization

    org = await new_organization("Acme")
    fake.script(reply())
    await run_action(
        spec_for(write_then_ask()), {"fail": False}, actor=bast.system("tester"), organization_id=org, via="internal"
    )
    [row] = await usage_rows()  # committed with the action, with no wait on its lock
    assert (row.outcome, row.action, row.organization_id, row.cost_micros) == ("succeeded", "write_then_ask", org, 24)
    async with in_org(None, "test.read"):
        assert await Organization.where(slug="written").count() == 1


@pytest.mark.skipif(not ON_SQLITE, reason="SQLite only: the row is on the action's session, so it rolls back with it")
async def test_on_sqlite_a_rolled_back_action_that_wrote_first_takes_its_usage_with_it(fake: FakeDriver) -> None:
    org = await new_organization("Acme")
    fake.script(reply())
    with pytest.raises(RuntimeError):
        await run_action(
            spec_for(write_then_ask()), {"fail": True}, actor=bast.system("tester"), organization_id=org, via="internal"
        )
    assert await usage_rows() == []


async def test_row_fields(fake: FakeDriver, monkeypatch: pytest.MonkeyPatch) -> None:
    from bast import ai

    frozen(monkeypatch)("2027-03-15T12:00:00")
    org = await new_organization("Acme")
    fake.script(reply(input=1, output=1))
    async with in_org(org, "reports.summarise"):
        await ai.generate("hi")
    [row] = await usage_rows()
    assert row.organization_id == org
    assert row.month == "2027-03"
    assert (row.actor_type, row.actor_id) == ("system", "tester")
    assert (row.action, row.via, row.purpose) == ("reports.summarise", "internal", "generate")
    assert (row.named_model, row.provider, row.provider_model) == ("default", "main", "m-1")
    assert (row.input_tokens, row.output_tokens, row.cache_read_tokens, row.cache_write_tokens) == (1, 1, 0, 0)
    assert row.duration_ms >= 0
    assert row.outcome == "succeeded"
    assert row.cost_micros == 24
    assert from_micros(row.cost_micros) == Decimal("0.000024")
    assert row.agent_run_id is None


async def test_no_price_no_cost(fake: FakeDriver) -> None:
    from bast import ai

    fake.script(reply())
    async with in_org(None):
        await ai.generate("hi", model="free")
    [row] = await usage_rows()
    assert row.cost_micros is None
    assert row.organization_id is None


async def test_usage_write_makes_no_audit_entry(fake: FakeDriver) -> None:
    from bast import ai
    from bast.audit import AuditEntry

    fake.script(reply())
    async with in_org(None):
        await ai.generate("hi")
    assert len(await usage_rows()) == 1
    async with in_org(None, "test.read"):
        assert await AuditEntry.query().count() == 0


class SlowDriver(FakeDriver):
    def __init__(self) -> None:
        super().__init__("slow")
        self.started = asyncio.Event()

    async def generate(self, request: ModelRequest) -> ModelReply:
        self.started.set()
        await asyncio.sleep(30)
        return await super().generate(request)


async def test_cancelled_call_counted(app: Bast) -> None:
    from bast import ai
    from tests.ai.test_calling import swap_driver

    slow = SlowDriver()
    saved = swap_driver(slow)
    try:

        async def call() -> None:
            async with in_org(None):
                await ai.generate("hi")

        task = asyncio.create_task(call())
        await slow.started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        get_hooks().ai = saved
    [row] = await usage_rows()
    assert row.outcome == "cancelled"


async def test_month_rolls_over(fake: FakeDriver, monkeypatch: pytest.MonkeyPatch) -> None:
    from bast import ai

    org = await new_organization("Acme")
    freeze = frozen(monkeypatch)
    fake.script(reply(), reply())
    freeze("2027-01-31T23:59:59")
    async with in_org(org):
        await ai.generate("hi")
    freeze("2027-02-01T00:00:00")
    async with in_org(org):
        await ai.generate("hi")
    assert [row.month for row in await usage_rows()] == ["2027-01", "2027-02"]
    store = ai.runtime().usage
    assert await store.total(org, "2027-01") == Decimal("0.000024")
    assert await store.total(org, "2027-02") == Decimal("0.000024")
    assert await store.total(org, "2027-03") == Decimal(0)


def _row(**fields: object) -> UsageRow:
    values: dict[str, object] = {
        "organization_id": 7, "actor_type": "system", "actor_id": "tester", "action": "a", "via": "internal",
        "purpose": "generate", "named_model": "default", "provider": "main", "provider_model": "m-1",
        "input_tokens": 1, "output_tokens": 1, "cache_read_tokens": 0, "cache_write_tokens": 0, "duration_ms": 3,
        "outcome": "succeeded", "cost": Decimal("0.000024"),
    }
    values.update(fields)
    return UsageRow(**values)  # type: ignore[arg-type]


async def test_log_usage_logs_the_row(caplog: pytest.LogCaptureFixture) -> None:
    from bast.ai.usage_store import LogUsage

    store = LogUsage()
    with caplog.at_level(logging.INFO, logger="bast.ai.usage_store"):
        await store.record(_row())
    [record] = [r for r in caplog.records if r.name == "bast.ai.usage_store"]
    assert record.levelno == logging.INFO
    assert getattr(record, "organization_id") == 7  # noqa: B009
    assert getattr(record, "cost") == "0.000024"  # noqa: B009
    assert getattr(record, "outcome") == "succeeded"  # noqa: B009
    assert await store.total(7, "2027-01") == Decimal(0)
    assert await store.limit_for(7) is None
    await store.check(7)  # no limit: never raises


async def test_redis_usage_totals(
    redis_url: str, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    import redis.asyncio as aioredis

    from bast.ai.usage_store import RedisUsage

    frozen(monkeypatch)("2027-01-10T00:00:00")
    store = RedisUsage(redis_url, limit=None, prefix="bast:test:ai:")
    try:
        with caplog.at_level(logging.INFO, logger="bast.ai.usage_store"):
            await store.record(_row())
            await store.record(_row())
            await store.record(_row(cost=None))
            await store.record(_row(organization_id=None))
        assert len([r for r in caplog.records if r.name == "bast.ai.usage_store"]) == 4
        assert await store.total(7, "2027-01") == Decimal("0.000048")
        assert await store.total(None, "2027-01") == Decimal("0.000024")
        assert await store.total(7, "2027-02") == Decimal(0)
        client = aioredis.from_url(redis_url)
        try:
            ttl = await client.ttl("bast:test:ai:7:2027-01")
            assert 39 * 86400 < ttl <= 40 * 86400
            assert await client.exists("bast:test:ai:app:2027-01") == 1
            assert await client.get("bast:test:ai:7:2027-01") == b"48"  # integer millionths, exact
        finally:
            await client.aclose()
    finally:
        await store.close()


def test_redis_key_shape() -> None:
    from bast.ai.usage_store import redis_key

    assert redis_key(7, "2027-01") == "bast:ai:total:7:2027-01"
    assert redis_key(None, "2027-01") == "bast:ai:total:app:2027-01"


def test_single_writer_is_sqlite_only() -> None:
    from bast.ai.usage_store import single_writer

    assert single_writer("sqlite+aiosqlite:///app.db")
    assert single_writer("sqlite://")
    assert not single_writer("postgresql+asyncpg://u:p@h/db")
    assert not single_writer("mysql+asyncmy://u:p@h/db")
    assert not single_writer(None)
