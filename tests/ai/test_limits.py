"""The monthly limit: checked before each call from the month's usage rows, `AI_USAGE_LIMIT` the default and
`set_ai_limit` the per-organization override, refused at startup when no store is shared between processes."""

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
from bast.errors import AiLimitReached, ConfigurationError, InvalidInput, PolicyDenied
from bast.pipeline import run_action
from bast.testing.ai import fake_ai
from tests.ai.usage_app import build, frozen, in_org, new_organization, reply, tables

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
    for refused in ("0.0000001", "-1"):
        with pytest.raises(InvalidInput):
            await _set_limit(org, refused)


async def test_set_ai_limit_without_organization_sets_the_app_wide_row(app: Bast) -> None:
    from bast.ai.models import AiLimit

    _allow_setting_limits()
    await _set_limit(None, "2")
    await _set_limit(None, "3")
    async with in_org(None, "test.read"):
        [row] = await AiLimit.query().get()
    assert (row.organization_id, row.limit_micros) == (None, 3_000_000)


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


@pytest.mark.parametrize("limit", [None])
async def test_ai_usage_summary(fake: FakeDriver, monkeypatch: pytest.MonkeyPatch) -> None:
    from bast import ai
    from bast.ai.usage_store import UsageSummary

    _allow_setting_limits()
    frozen(monkeypatch)("2027-05-02T08:00:00")
    org = await new_organization("Acme")
    await _set_limit(org, "1.5")
    fake.script(reply())
    await _ask(org)
    async with in_org(org):
        assert await ai.usage() == UsageSummary(month="2027-05", total=Decimal("0.000024"), limit=Decimal("1.5"))
        assert await ai.usage(month="2027-04") == UsageSummary(month="2027-04", total=Decimal(0), limit=Decimal("1.5"))
    async with in_org(None):
        assert await ai.usage() == UsageSummary(month="2027-05", total=Decimal(0), limit=None)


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
