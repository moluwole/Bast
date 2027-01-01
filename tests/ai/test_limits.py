"""The monthly limit: checked before each call from the month's running total, `AI_USAGE_LIMIT` the default and
`set_ai_limit` the per-organization override, refused at startup when no store is shared between processes."""

import asyncio
import logging
from collections.abc import AsyncIterator, Iterator
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

import bast
from bast import Bast
from bast.actions import spec_for
from bast.ai.drivers.fake import FakeDriver
from bast.hooks import get_hooks
from bast.errors import AiLimitReached, AiUnavailable, ConfigurationError, InvalidInput, PolicyDenied
from bast.pipeline import run_action
from bast.testing.ai import fake_ai
from tests.ai.usage_app import (
    STARVED_POOL,
    build,
    database_url,
    frozen,
    holding_the_only_connection,
    in_org,
    new_organization,
    reply,
    settled,
    tables,
)

if TYPE_CHECKING:
    from bast.ai import AiRuntime

ADMIN = bast.system("admin")


@pytest.fixture
def limit() -> Decimal | None:
    return Decimal("0.00003")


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


def _runtime() -> "AiRuntime":
    from bast import ai

    return ai.runtime()


async def _ask(org: int | None) -> None:
    from bast import ai

    async with in_org(org):
        await ai.generate("hi")


async def _set_limit(org: int | None, limit: str | None) -> None:
    from bast.ai.actions import SetAiLimit

    await run_action(spec_for(SetAiLimit), {"limit": limit}, actor=ADMIN, organization_id=org, via="internal")


def _allow_setting_limits() -> None:
    @bast.policy("ai_limits.set")
    def _anyone(actor: bast.Actor, record: object) -> bool:  # pyright: ignore[reportUnusedFunction]
        return True


async def test_limit_refuses_next_call(fake: FakeDriver) -> None:
    org = await new_organization("Acme")
    fake.script(reply(), reply(), reply())
    await _ask(org)  # 0.000024: under 0.00003
    await _ask(org)  # starts under the limit, ends over it: a running call finishes
    with pytest.raises(AiLimitReached):
        await _ask(org)
    assert len(fake.requests) == 2  # the third was refused before any request


@pytest.mark.parametrize("limit", [Decimal(0)])
async def test_limit_zero_means_none(fake: FakeDriver) -> None:
    org = await new_organization("Acme")
    fake.script(*(reply(input=1000, output=1000) for _ in range(3)))
    for _ in range(3):
        await _ask(org)
    assert len(fake.requests) == 3


async def test_set_ai_limit_zero_lifts_the_cap_and_does_not_block(fake: FakeDriver) -> None:
    """Shadow L4: an organization's limit of `0` means no limit, even with `AI_USAGE_LIMIT` set. It never blocks:
    to stop an organization, deny it in the policy of the actions that call models."""
    _allow_setting_limits()
    org = await new_organization("Acme")
    await _set_limit(org, "0")
    fake.script(*(reply(input=1000, output=1000) for _ in range(3)))  # 0.024 each, far past 0.00003
    for _ in range(3):
        await _ask(org)
    assert len(fake.requests) == 3


N_CONCURRENT = 5


async def test_concurrent_calls_just_under_the_limit_all_pass_and_overshoot_by_at_most_their_cost(
    fake: FakeDriver, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Quinn M4, Shadow L1: nothing is reserved at the check, so N calls that start while the total is under the
    limit all pass it. The overshoot is at most N × the worst-case cost of one call (here one attempt, 24
    millionths); the next call is refused."""
    from bast import ai

    org = await new_organization("Acme")
    fake.script(*(reply() for _ in range(N_CONCURRENT + 1)))
    await _ask(org)  # 24 millionths: just under the limit of 30
    await settled()
    all_checked = asyncio.Barrier(N_CONCURRENT)
    answer = fake.generate

    async def after_every_check(request: object) -> object:
        await all_checked.wait()  # no reply (and so no record) until every call has passed its check
        return await answer(request)  # type: ignore[arg-type]

    monkeypatch.setattr(fake, "generate", after_every_check)
    await asyncio.wait_for(asyncio.gather(*(_ask(org) for _ in range(N_CONCURRENT))), timeout=10)
    await settled()
    async with in_org(org):
        total = (await ai.usage()).total
    limit, one_call = Decimal("0.00003"), Decimal("0.000024")
    assert total == one_call * (N_CONCURRENT + 1)
    assert total - limit <= N_CONCURRENT * one_call
    with pytest.raises(AiLimitReached):
        await _ask(org)


async def test_concurrent_calls_that_retry_overshoot_by_at_most_every_attempt_of_each(
    app: Bast, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Quinn L6: the documented worst case. N calls pass the check together, and each then fails `retries`
    times before it answers; every attempt is recorded at its cost, so the overshoot is at most N × (`retries`
    + 1) attempts (here 3 of 24 millionths each), and the next call is refused."""
    from bast import ai
    from bast.ai.driver import TemporaryError, Usage

    org = await new_organization("Acme")
    with fake_ai(app, no_backoff=True) as fake:
        fake.script(*(reply() for _ in range(N_CONCURRENT + 1)))
        await _ask(org)  # 24 millionths: just under the limit of 30
        await settled()
        all_checked = asyncio.Barrier(N_CONCURRENT)
        answer = fake.generate
        attempts: dict[object, int] = {}

        async def fail_twice_after_every_check(request: object) -> object:
            task = asyncio.current_task()
            attempts[task] = attempts.get(task, 0) + 1
            if attempts[task] == 1:
                await all_checked.wait()  # no record until every call has passed its check
            if attempts[task] <= 2:
                raise TemporaryError("overloaded", usage=Usage(input=1, output=1))
            return await answer(request)  # type: ignore[arg-type]

        monkeypatch.setattr(fake, "generate", fail_twice_after_every_check)
        await asyncio.wait_for(asyncio.gather(*(_ask(org) for _ in range(N_CONCURRENT))), timeout=10)
        await settled()
        async with in_org(org):
            total = (await ai.usage()).total
        limit, one_attempt, attempts_per_call = Decimal("0.00003"), Decimal("0.000024"), 3
        assert sorted(attempts.values()) == [attempts_per_call] * N_CONCURRENT
        assert total == one_attempt * (1 + N_CONCURRENT * attempts_per_call)
        assert total - limit <= N_CONCURRENT * attempts_per_call * one_attempt
        with pytest.raises(AiLimitReached):
            await _ask(org)


async def test_org_override_beats_default(fake: FakeDriver) -> None:
    from bast.ai.models import AiLimit
    from bast.ai.usage_store import to_micros

    _allow_setting_limits()
    roomy, unlimited, tight = [await new_organization(name) for name in ("Roomy", "Unlimited", "Tight")]
    await _set_limit(roomy, "1.00")
    await _set_limit(unlimited, "0")
    async with in_org(None, "test.seed"):
        await AiLimit(organization_id=tight, limit_micros=None).save()  # a row with no limit: the default
    fake.script(*(reply() for _ in range(8)))
    for org in (roomy, unlimited):
        for _ in range(3):
            await _ask(org)
    await _ask(tight)
    await _ask(tight)
    with pytest.raises(AiLimitReached):
        await _ask(tight)
    store = _runtime().usage
    assert await store.limit_for(roomy) == Decimal("1.00")
    assert await store.limit_for(unlimited) == Decimal(0)
    assert await store.limit_for(tight) == Decimal("0.00003")
    assert to_micros(Decimal("0.00003")) == 30


async def test_set_ai_limit_needs_policy(app: Bast) -> None:
    from bast.ai.models import AiLimit

    org = await new_organization("Acme")
    with pytest.raises(PolicyDenied):
        await _set_limit(org, "5")
    _allow_setting_limits()
    from bast.ai.actions import SetAiLimit

    assert await run_action(
        spec_for(SetAiLimit),
        {"limit": "0.00003"},
        actor=ADMIN,
        organization_id=org,
        via="internal",
    ) == {"limit": "0.00003"}
    async with in_org(None, "test.read"):
        [row] = await AiLimit.query().get()
    assert (row.organization_id, row.limit_micros) == (org, 30)
    await _set_limit(org, None)  # back to the default: the row stays, its limit cleared
    async with in_org(None, "test.read"):
        [row] = await AiLimit.query().get()
    assert row.limit_micros is None
    for refused in ("0.0000001", "-1", "1e30", "9000000000000.000001", "Infinity", "NaN"):
        with pytest.raises(InvalidInput):
            await _set_limit(org, refused)
    with pytest.raises(InvalidInput) as too_big:
        await _set_limit(org, "1e30")
    assert too_big.value.details == {"limit": [{"code": "above_maximum", "message": "At most 9000000000000"}]}
    with pytest.raises(InvalidInput) as too_fine:
        await _set_limit(org, "0.0000001")
    assert too_fine.value.details == {"limit": [{"code": "too_many_decimal_places", "message": "At most 6 decimal places"}]}
    await _set_limit(org, "9000000000000")  # the most: 9e18 millionths still fits a BIGINT


async def test_set_ai_limit_without_organization_sets_the_app_wide_row(app: Bast) -> None:
    from bast.ai.models import AiLimit
    from bast.ai.usage_store import NO_ORGANIZATION

    _allow_setting_limits()
    await _set_limit(None, "2")
    await _set_limit(None, "3")
    async with in_org(None, "test.read"):
        [row] = await AiLimit.query().get()
    assert (row.organization_id, row.limit_micros) == (NO_ORGANIZATION, 3_000_000)


async def test_concurrent_first_limits_with_no_organization_make_one_row(app: Bast) -> None:
    """Ticket 17tnw2btr1c: the app-wide row is keyed `NO_ORGANIZATION`, not NULL, so its unique key holds on every
    database: N first `set_ai_limit` calls at once with no organization leave one row, whose limit is one of
    theirs. A call that loses the race is refused, asked to try again, never a second row; its retry updates the row."""
    from bast.ai.models import AiLimit
    from bast.ai.usage_store import NO_ORGANIZATION

    _allow_setting_limits()
    limits = [str(n) for n in range(1, 13)]
    results = await asyncio.gather(*(_set_limit(None, limit) for limit in limits), return_exceptions=True)
    refused = [result for result in results if isinstance(result, BaseException)]
    assert all(isinstance(error, InvalidInput) and "try again" in str(error) for error in refused), refused
    assert len(refused) < len(limits)
    async with in_org(None, "test.read"):
        [row] = await AiLimit.query().get()
    assert row.organization_id == NO_ORGANIZATION
    assert row.limit_micros in {int(limit) * 1_000_000 for limit in limits}
    assert await _runtime().usage.limit_for(None) == Decimal(row.limit_micros) / 1_000_000
    await _set_limit(None, "13")  # a retry after the race updates the one row
    async with in_org(None, "test.read"):
        assert [(r.organization_id, r.limit_micros) for r in await AiLimit.query().get()] == [(NO_ORGANIZATION, 13_000_000)]


async def test_first_limits_that_all_read_no_row_still_make_one(app: Bast, monkeypatch: pytest.MonkeyPatch) -> None:
    """The race forced (Cody L3, Quinn L5): every call reads no row before any inserts, so all but one insert is
    refused by the key, on every database."""
    from bast.ai.models import AiLimit
    from bast.ai.usage_store import NO_ORGANIZATION

    _allow_setting_limits()
    callers = 4
    all_read = asyncio.Barrier(callers)
    save = AiLimit.save

    async def after_every_read(self: AiLimit) -> None:
        if self.id is None:  # an insert: every caller has read by now
            await asyncio.wait_for(all_read.wait(), timeout=10)
        await save(self)

    monkeypatch.setattr(AiLimit, "save", after_every_read)
    results = await asyncio.gather(*(_set_limit(None, str(n)) for n in range(1, callers + 1)), return_exceptions=True)
    refused = [result for result in results if isinstance(result, BaseException)]
    assert len(refused) == callers - 1, results
    assert all(isinstance(error, InvalidInput) and "try again" in str(error) for error in refused), refused
    assert all(
        isinstance(error, InvalidInput)
        and error.details == {"limit": [{"code": "concurrent_change", "message": "Set at the same time as another: try again"}]}
        for error in refused
    ), refused
    monkeypatch.undo()
    async with in_org(None, "test.read"):
        [row] = await AiLimit.query().get()
    assert row.organization_id == NO_ORGANIZATION


async def test_a_refusal_that_is_not_the_databases_is_not_called_a_race(app: Bast, monkeypatch: pytest.MonkeyPatch) -> None:
    from bast.ai.models import AiLimit

    _allow_setting_limits()

    async def refuse(self: AiLimit) -> None:
        raise InvalidInput("Some other reason")

    monkeypatch.setattr(AiLimit, "save", refuse)
    with pytest.raises(InvalidInput, match="Some other reason"):
        await _set_limit(None, "1")


async def test_an_organizations_limit_and_the_app_wide_one_are_apart(fake: FakeDriver) -> None:
    """With `organizations` on: each call reads its own row, the app-wide row (key 0) only for calls with none."""
    _allow_setting_limits()
    acme = await new_organization("Acme")
    await _set_limit(None, "0.00001")  # under one call's 24 millionths
    await _set_limit(acme, "0")  # no limit for Acme
    usage = _runtime().usage
    assert await usage.limit_for(None) == Decimal("0.00001")
    assert await usage.limit_for(acme) == Decimal(0)
    fake.script(*(reply() for _ in range(3)))
    await _ask(None)  # starts under the app-wide limit, ends over it
    with pytest.raises(AiLimitReached):
        await _ask(None)
    await _ask(acme)
    await _ask(acme)  # Acme is not capped by the app-wide row
    assert len(fake.requests) == 3


async def test_the_app_wide_row_overrides_the_default_for_calls_with_no_organization(fake: FakeDriver) -> None:
    _allow_setting_limits()
    fake.script(*(reply() for _ in range(3)))
    await _ask(None)
    await _ask(None)
    with pytest.raises(AiLimitReached):  # the default, 0.00003, is reached
        await _ask(None)
    await _set_limit(None, "0")  # the app-wide row lifts it
    await _ask(None)
    assert len(fake.requests) == 3


def test_the_app_wide_limit_row_is_keyed_no_organization(app: Bast) -> None:
    """The key is NOT NULL and unique: a NULL key would let many app-wide rows in (NULL never equals NULL)."""
    from bast.ai.models import AiLimit

    column = AiLimit.__table__.c.organization_id
    assert not column.nullable
    assert column.unique


async def test_the_database_refuses_a_second_app_wide_limit_row(app: Bast) -> None:
    """On every database: the unique key itself keeps one app-wide row, whatever writes it."""
    from bast.ai.models import AiLimit
    from bast.ai.usage_store import NO_ORGANIZATION

    async with in_org(None, "test.write"):
        await AiLimit(organization_id=NO_ORGANIZATION, limit_micros=1).save()
    with pytest.raises(InvalidInput):
        async with in_org(None, "test.write"):
            await AiLimit(organization_id=NO_ORGANIZATION, limit_micros=2).save()
    async with in_org(None, "test.read"):
        assert [row.limit_micros for row in await AiLimit.query().get()] == [1]


async def test_only_set_ai_limit_is_served(app: Bast) -> None:
    names = {spec.name for spec in app.specs}
    assert "set_ai_limit" in names
    assert [name for name in names if "ai_usage" in name or "ai_limit" in name] == ["set_ai_limit"]
    schema = app.graphql_schema.as_str()
    assert "setAiLimit" in schema
    assert "AiUsage" not in schema
    assert "AiLimit " not in schema and "type AiLimit" not in schema
    assert "costMicros" not in schema and "limitMicros" not in schema


async def test_limit_seen_across_processes(fake: FakeDriver) -> None:
    """Two stores with nothing in memory between them, as two workers have: the limit is read from the table."""
    from bast.ai.usage_store import DatabaseUsage

    org = await new_organization("Acme")
    first, second = DatabaseUsage(limit=Decimal("0.00003")), DatabaseUsage(limit=Decimal("0.00003"))
    runtime = _runtime()
    hooks = get_hooks()
    fake.script(reply(), reply())
    from dataclasses import replace

    hooks.ai = replace(runtime, usage=first)
    await _ask(org)
    await _ask(org)
    await settled()  # the other process sees only what landed: under load a write can outlast its caller's wait
    hooks.ai = replace(runtime, usage=second)
    with pytest.raises(AiLimitReached):
        await _ask(org)
    hooks.ai = runtime


async def test_limit_seen_across_processes_on_redis(redis_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from bast.ai.usage_store import RedisUsage
    from tests.ai.test_usage import _row  # pyright: ignore[reportPrivateUsage]

    frozen(monkeypatch)("2027-01-10T00:00:00")
    first = RedisUsage(redis_url, limit=Decimal("0.00003"), prefix="bast:test:ai:")
    second = RedisUsage(redis_url, limit=Decimal("0.00003"), prefix="bast:test:ai:")
    try:
        await first.record(_row())
        await second.check(7)
        await first.record(_row())
        with pytest.raises(AiLimitReached):
            await second.check(7)
        await second.check(8)  # another organization's month is its own
    finally:
        await first.close()
        await second.close()


async def test_ai_usage_summary(fake: FakeDriver, monkeypatch: pytest.MonkeyPatch) -> None:
    from bast import ai
    from bast.ai.usage_store import UsageSummary

    _allow_setting_limits()
    frozen(monkeypatch)("2027-05-02T08:00:00")
    org = await new_organization("Acme")
    await _set_limit(org, "1.5")
    fake.script(reply())
    await _ask(org)
    await settled()
    async with in_org(org):
        assert await ai.usage() == UsageSummary(month="2027-05", total=Decimal("0.000024"), limit=Decimal("1.5"))
        assert await ai.usage(month="2027-04") == UsageSummary(month="2027-04", total=Decimal(0), limit=Decimal("1.5"))
    async with in_org(None):
        assert await ai.usage() == UsageSummary(month="2027-05", total=Decimal(0), limit=Decimal("0.00003"))  # the default


def test_limit_without_store_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None) -> None:
    with pytest.raises(
        ConfigurationError, match=r"^AI_USAGE_LIMIT needs a shared store: turn on 'database', or run jobs on Redis$"
    ):
        build(tmp_path, monkeypatch, features=("ai",), ai_usage_limit=Decimal("5"))


def test_store_chosen_by_features(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None) -> None:
    from pydantic import SecretStr

    from bast.ai.usage_store import DatabaseUsage, LogUsage, RedisUsage

    build(tmp_path, monkeypatch, features=("ai",), ai_usage_limit=Decimal(0))
    assert isinstance(_runtime().usage, LogUsage)
    build(tmp_path, monkeypatch, features=("ai",))
    assert isinstance(_runtime().usage, LogUsage)
    build(
        tmp_path, monkeypatch, features=("jobs", "ai"), ai_usage_limit=Decimal(5),
        redis_url=SecretStr("redis://127.0.0.1:1/0"),
    )
    assert isinstance(_runtime().usage, RedisUsage)
    build(tmp_path, monkeypatch, features=("jobs", "ai"), queue_driver="memory")
    assert isinstance(_runtime().usage, LogUsage)
    build(tmp_path, monkeypatch, features=("database", "ai"), url=f"sqlite+aiosqlite:///{tmp_path}/x.db")
    assert isinstance(_runtime().usage, DatabaseUsage)


# --- outages and cost -------------------------------------------------------------------------------------

CLOSED = "redis://bast:sekret-password@127.0.0.1:1/0"
"""A closed port, with credentials that must never reach a log line."""


def _warnings(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == "bast.ai.usage_store" and r.levelno == logging.WARNING]


async def test_unreachable_redis_with_a_limit_fails_closed(caplog: pytest.LogCaptureFixture) -> None:
    from bast.ai.usage_store import RedisUsage

    store = RedisUsage(CLOSED, limit=Decimal("5"))
    try:
        for _ in range(3):
            with pytest.raises(AiUnavailable) as raised:
                await store.check(7)
            assert raised.value.retry_after == 1
    finally:
        await store.close()
    [warning] = _warnings(caplog)  # once a minute at most
    assert "sekret" not in warning.getMessage()


async def test_unreachable_redis_without_a_limit_is_not_asked(caplog: pytest.LogCaptureFixture) -> None:
    from bast.ai.usage_store import RedisUsage

    for limit in (None, Decimal(0)):
        store = RedisUsage(CLOSED, limit=limit)
        try:
            await store.check(7)  # touches no store: a closed port would fail closed
        finally:
            await store.close()
    assert _warnings(caplog) == []


def test_redis_client_fails_fast() -> None:
    from bast.ai.usage_store import RedisUsage

    store = RedisUsage(CLOSED, limit=None)
    options = store._redis.connection_pool.connection_kwargs  # pyright: ignore[reportPrivateUsage]
    assert (options["socket_timeout"], options["socket_connect_timeout"]) == (0.5, 0.5)


def test_record_outage_keeps_the_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None, caplog: pytest.LogCaptureFixture
) -> None:
    from pydantic import SecretStr

    from bast import ai
    from bast.ai.usage_store import RedisUsage

    built = build(
        tmp_path, monkeypatch, features=("jobs", "ai"), ai_usage_limit=Decimal(5), redis_url=SecretStr(CLOSED)
    )
    store = _runtime().usage
    assert isinstance(store, RedisUsage)

    async def call() -> str:
        async with in_org(None):
            return await ai.generate("hi")

    async def unchecked(organization_id: int | None, *, priced: bool = True) -> Decimal | None:
        return None

    monkeypatch.setattr(store, "check", unchecked)  # the record alone meets the outage
    with fake_ai(built) as fake:
        fake.script(reply("kept"))
        assert asyncio.run(call()) == "kept"
    [warning] = _warnings(caplog)
    assert "sekret" not in warning.getMessage()
    assert warning.getMessage().endswith(": the record is skipped (1 skipped since the last warning)")


async def test_database_outage_on_check_fails_closed(fake: FakeDriver, monkeypatch: pytest.MonkeyPatch) -> None:
    from bast.ai.usage_store import DatabaseUsage

    async def down(*args: object) -> None:
        raise OSError("connection refused")

    monkeypatch.setattr(DatabaseUsage, "_limit_for", down)
    fake.script(reply())
    with pytest.raises(AiUnavailable) as raised:
        await _ask(None)
    assert raised.value.retry_after == 1  # R38: the same hint as a check the deadline ends
    assert fake.requests == []


async def test_database_outage_on_record_keeps_the_answer(
    fake: FakeDriver, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from bast import ai
    from bast.ai.models import AiUsage
    from bast.ai.usage_store import DatabaseUsage

    async def down(self: object) -> None:
        raise OSError("connection refused")

    monkeypatch.setattr(AiUsage, "save", down)
    fake.script(reply("kept"))
    async with in_org(None):
        assert await ai.generate("hi") == "kept"
    [warning] = _warnings(caplog)
    assert "the record is queued for retry" in warning.getMessage()
    store = _runtime().usage
    assert isinstance(store, DatabaseUsage)
    await store.close()  # the retry stops; the record it could not write is logged as lost


@pytest.mark.parametrize("limit", [None])
async def test_unlimited_check_reads_only_the_limit(fake: FakeDriver, monkeypatch: pytest.MonkeyPatch) -> None:
    from bast.ai.usage_store import DatabaseUsage

    async def no_sum(*args: object) -> Decimal:
        raise AssertionError("an unlimited check summed the month")

    monkeypatch.setattr(DatabaseUsage, "_total", no_sum)
    fake.script(reply(), reply())
    org = await new_organization("Acme")
    await _ask(org)
    await _ask(None)


@pytest.mark.parametrize("limit", [None])
async def test_set_ai_limit_refuses_a_limit_while_a_model_is_unpriced(app: Bast) -> None:
    """Without `AI_USAGE_LIMIT` startup does not check prices, so an organization's own limit would count
    nothing for an unpriced model: a positive limit is refused; none or 0 is still accepted."""
    _allow_setting_limits()
    org = await new_organization("Acme")
    with pytest.raises(InvalidInput, match="AI limits need a price on every model") as unpriced:
        await _set_limit(org, "5")
    assert unpriced.value.details == {"limit": [{"code": "prices_missing", "message": "Every model needs a price first"}]}
    await _set_limit(org, "0")
    await _set_limit(org, None)


@pytest.mark.parametrize("limit", [None])
async def test_an_unpriced_model_under_an_organizations_limit_is_refused_at_call_time(fake: FakeDriver) -> None:
    """A limit row written before a model lost its price (or by hand) is caught when the call is made: the
    unpriced model's calls would count nothing against it."""
    from bast import ai
    from bast.ai.models import AiLimit

    limited, unlimited = await new_organization("Limited"), await new_organization("Unlimited")
    async with in_org(None, "test.seed"):
        await AiLimit(organization_id=limited, limit_micros=5_000_000).save()
        await AiLimit(organization_id=unlimited, limit_micros=0).save()
    fake.script(reply(), reply())
    async with in_org(limited):
        with pytest.raises(ConfigurationError, match="'free'"):
            await ai.generate("hi", model="free")
    assert fake.requests == []
    async with in_org(limited):
        await ai.generate("hi")  # the priced model is counted against the limit as usual
    async with in_org(unlimited):
        await ai.generate("hi", model="free")  # no limit: an unpriced model is fine
    assert len(fake.requests) == 2


async def test_set_ai_limit_refuses_a_limit_while_a_caching_model_has_no_cache_prices(app: Bast) -> None:
    """R25: a model whose driver reports cache tokens needs cache_read and cache_write prices for a limit."""
    from dataclasses import replace

    from bast.ai.driver import Capabilities

    _allow_setting_limits()
    org = await new_organization("Acme")
    runtime = get_hooks().ai
    assert runtime is not None
    caching = Capabilities(True, True, True, True, cache_tokens=True)
    get_hooks().ai = replace(runtime, model_capabilities={"default": caching})
    try:
        with pytest.raises(InvalidInput, match="cache") as uncached:
            await _set_limit(org, "5")
        assert uncached.value.details == {
            "limit": [{"code": "cache_prices_missing", "message": "Every model whose driver reports cache tokens needs cache prices first"}]
        }
        await _set_limit(org, "0")
    finally:
        get_hooks().ai = runtime


@pytest.mark.parametrize("limit", [Decimal(1)])
async def test_calls_that_always_time_out_still_reach_the_limit(fake: FakeDriver) -> None:
    """Shadow M1, R23: an attempt that outlasts its timeout may still be billing at the provider, so it is
    recorded at a conservative estimate (input from the request, output the model's max_output), and repeated
    timeouts reach the limit after a bounded number of calls."""
    from dataclasses import replace

    from bast.ai.driver import ModelReply, ModelRequest
    from bast.errors import AiUnavailable

    class Outlasts(FakeDriver):
        async def generate(self, request: ModelRequest) -> ModelReply:
            self.requests.append(request)
            await asyncio.sleep(30)
            raise AssertionError("never reached")

    runtime = get_hooks().ai
    assert runtime is not None
    models = dict(runtime.config.models)
    models["default"] = replace(models["default"], timeout=0.02)
    slow = Outlasts("slow")
    get_hooks().ai = replace(
        runtime, config=replace(runtime.config, models=models), drivers={n: slow for n in runtime.drivers}
    )
    org = await new_organization("Acme")
    calls = 0
    try:
        with pytest.raises(AiLimitReached):
            for _ in range(10):
                calls += 1
                with pytest.raises(AiUnavailable):
                    await _ask(org)
    finally:
        get_hooks().ai = runtime
    assert calls == 5  # each estimate is 1 × 4 + 16,000 × 20 per million = 0.320004: four reach 1.00
    assert len(slow.requests) == 4


# --- R36: the check reads on the context's own session once it holds a connection ------------------


async def test_a_check_after_a_query_reads_on_the_contexts_own_session(
    fake: FakeDriver, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A context that has queried holds a connection: the check reads in its transaction instead of opening a
    context (and taking a second connection) of its own."""
    from bast import ai
    from bast.organizations import Organization

    def no_second_context() -> object:
        raise AssertionError("the check opened a context of its own")

    org = await new_organization("Acme")
    monkeypatch.setattr("bast.ai.usage_store._reading", no_second_context)
    fake.script(reply())
    async with in_org(org):
        assert await Organization.query().count() >= 1  # the context now holds its connection
        assert await ai.generate("hi") == "ok"


async def test_a_check_in_its_own_transaction_counts_the_actions_usage(fake: FakeDriver) -> None:
    """Read in the action's transaction, the check sees the committed usage and the action's own (here, the
    first call's row, which on SQLite is written on the action's session after a write)."""
    from bast import ai
    from bast.organizations import Organization

    org = await new_organization("Acme")
    fake.script(reply(input=5, output=1), reply())  # 5 × 4 + 1 × 20 = 40 millionths: past 0.00003
    async with in_org(org):
        await Organization(name="Written", slug="written").save()
        await ai.generate("hi")
        with pytest.raises(AiLimitReached):
            await ai.generate("again")


async def test_a_check_before_any_query_leaves_the_session_without_a_connection(fake: FakeDriver) -> None:
    """A context that has not queried holds no connection across the model call: the check keeps out of it."""
    from bast import ai

    org = await new_organization("Acme")
    fake.script(reply())
    async with in_org(org) as ctx:
        await ai.generate("hi")
        assert not ctx.session.in_transaction()


ON_SQLITE = database_url(Path(".")).startswith("sqlite")


@pytest.mark.skipif(ON_SQLITE, reason="server databases: SQLite keeps its own pool")
async def test_a_check_after_a_query_needs_no_second_connection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None
) -> None:
    """With a pool of one, an action that has queried holds the only connection: the check still passes."""
    from bast import ai
    from bast.organizations import Organization

    built = build(
        tmp_path, monkeypatch, ai_usage_limit=Decimal(5), database_pool_size=1, database_max_overflow=0,
        database_pool_timeout=1,
    )
    async with tables(built):
        org = await new_organization("Acme")
        with fake_ai(built) as fake:
            fake.script(reply())
            async with in_org(org):
                await Organization.query().count()
                assert await ai.generate("hi") == "ok"


@pytest.mark.skipif(ON_SQLITE, reason="server databases: SQLite keeps its own pool")
async def test_a_starved_pool_at_the_check_is_an_outage_not_a_bug(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None, caplog: pytest.LogCaptureFixture
) -> None:
    """Quinn M1 (R51): a check that cannot get a pooled connection meets SQLAlchemy's pool `TimeoutError`, which
    is not a driver error: it is still the database being unusable, so the call fails closed with
    `AiUnavailable` (retry after `OUTAGE_RETRY_AFTER`), logged as the store being down, not as a bug in Bast."""
    from bast.ai.usage_store import OUTAGE_RETRY_AFTER

    class AskOnce(bast.Action):
        """Asks the model once, without querying first: its limit check needs a connection of its own."""

        policy = "public"
        mutates = False

        async def handle(self, ctx: bast.Context) -> str:
            from bast import ai

            return await ai.generate("hi")

    built = build(tmp_path, monkeypatch, ai_usage_limit=Decimal(5), **STARVED_POOL)
    async with tables(built):
        org = await new_organization("Acme")
        with fake_ai(built) as fake:
            fake.script(reply())
            async with holding_the_only_connection():
                with pytest.raises(AiUnavailable) as raised:
                    await run_action(spec_for(AskOnce), {}, actor=ADMIN, organization_id=org, via="internal")
            assert raised.value.retry_after == OUTAGE_RETRY_AFTER
            assert fake.requests == []
    logged = [(r.levelname, r.getMessage()) for r in caplog.records if r.name == "bast.ai.usage_store"]
    assert logged == [
        ("WARNING", "AI usage store (database) unavailable during a limit check (TimeoutError): the call is refused")
    ]
