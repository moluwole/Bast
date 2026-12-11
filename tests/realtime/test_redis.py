"""Fan-out through Redis: every process's connections get a publication made in any of them (needs
`TEST_REDIS_URL`). Pub/sub channels are not per Redis database, so each test uses a channel of its own."""

import asyncio
import uuid
from typing import Any

import pytest
from pydantic import SecretStr

from bast._context import context, system
from tests.realtime.conftest import ShopFactory


@pytest.fixture
def channel() -> str:
    return f"bast:realtime:test:{uuid.uuid4().hex}"


@pytest.fixture(autouse=True)
def patient_brokers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every Redis broker here, the app's included, gets a generous timeout: its production 2 s bounds the
    connect and how long `start` waits to be subscribed, and a full garbage collection or a busy CI runner
    stalling the event loop would otherwise miss a publication a test makes once (as with the rate limiter's
    store in `tests/rate_limits/test_redis_store.py`). A test that passes its own timeout keeps it."""
    from bast.realtime import broker, runtime

    class PatientBroker(broker.RedisBroker):
        def __init__(self, url: str, channel: str, deliver: Any, **options: Any) -> None:
            super().__init__(url, channel, deliver, **{"timeout": 5.0, **options})

    monkeypatch.setattr(broker, "RedisBroker", PatientBroker)  # the tests below import it when they run
    monkeypatch.setattr(runtime, "RedisBroker", PatientBroker)  # what the app builds


async def test_every_broker_on_the_channel_receives_a_publication(redis_url: str, channel: str) -> None:
    from bast.realtime.broker import RedisBroker

    received: list[list[dict[str, Any]]] = [[], []]

    def collector(index: int) -> Any:
        async def deliver(message: dict[str, Any]) -> None:
            received[index].append(message)

        return deliver

    one, two = RedisBroker(redis_url, channel, collector(0)), RedisBroker(redis_url, channel, collector(1))
    await one.start()
    await two.start()
    try:
        await one.publish({"kind": "topic", "organization": 1, "channel": "alerts", "event": "x", "data": [1]})
        async with asyncio.timeout(10):  # a bound, not a wait: generous for a busy runner
            while not (received[0] and received[1]):
                await asyncio.sleep(0.01)
    finally:
        await one.close()
        await two.close()
    assert received[0] == received[1] == [{"kind": "topic", "organization": 1, "channel": "alerts", "event": "x", "data": [1]}]


async def test_a_publication_in_another_process_reaches_this_ones_connections(
    shop: ShopFactory, redis_url: str, channel: str
) -> None:
    from bast.realtime.broker import RedisBroker

    async def ignore(message: dict[str, Any]) -> None:
        pass

    async with shop(realtime_broker="redis", redis_url=SecretStr(redis_url), realtime_redis_channel=channel) as client:
        runtime = client.app._hooks.realtime  # pyright: ignore[reportPrivateUsage]
        assert runtime is not None and runtime.broker._timeout == 5.0  # pyright: ignore[reportPrivateUsage]
        owner = await client.users.create(org="Acme")
        async with client.as_user(owner).websocket() as ws:
            await ws.subscribe("alerts")
            (await client.as_user(owner).call("announce", {"text": "here"})).ok()
            assert (await ws.next_message())["data"] == {"text": "here"}
            elsewhere = RedisBroker(redis_url, channel, ignore)  # another process's broker
            try:
                await elsewhere.publish(
                    {"kind": "topic", "organization": ws.ready["organization"], "channel": "alerts", "event": "e", "data": 2}
                )
                assert (await ws.next_message())["data"] == 2
            finally:
                await elsewhere.close()


async def test_a_re_check_from_another_process_closes_here(shop: ShopFactory, redis_url: str, channel: str) -> None:
    from bast.realtime import CloseCode
    from bast.realtime.broker import RedisBroker

    async def ignore(message: dict[str, Any]) -> None:
        pass

    async with shop(
        realtime_broker="redis", redis_url=SecretStr(redis_url), realtime_redis_channel=channel, realtime_recheck_interval=3600
    ) as client:
        key_owner = await client.users.create(org="Acme")
        from bast.organizations.models import Membership

        async with context(actor=system("t"), org=None, label="t"):
            membership = (await Membership.where(user_id=key_owner.id).get())[0]
        key = await client.api_keys.create(org=membership.organization_id)
        async with client.as_api_key(key).websocket() as ws:
            async with context(actor=system("t"), org=None, label="t"):
                await key.model.delete()  # revoked by another process, which announces it:
            elsewhere = RedisBroker(redis_url, channel, ignore)
            try:
                await elsewhere.publish(
                    {"kind": "recheck", "actor_type": "api_key", "actor_id": str(key.model.id), "organization": None}
                )
                assert await ws.closed(timeout=10) == CloseCode.REVOKED  # a bound: a round trip through Redis
            finally:
                await elsewhere.close()


async def test_a_broker_that_cannot_reach_redis_logs_and_carries_on(caplog: pytest.LogCaptureFixture) -> None:
    from bast.realtime.broker import RedisBroker

    async def ignore(message: dict[str, Any]) -> None:
        pass

    broker = RedisBroker("redis://127.0.0.1:1/0", "bast:realtime:nowhere", ignore, timeout=0.2)
    await broker.start()
    try:
        await broker.publish({"kind": "topic", "organization": None, "channel": "x", "event": "e", "data": 1})
    finally:
        await broker.close()
    assert "Redis" in caplog.text


async def test_an_unexpected_error_in_the_subscriber_is_retried(
    redis_url: str, channel: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from bast.realtime import broker as broker_module
    from bast.realtime.broker import RedisBroker

    monkeypatch.setattr(broker_module, "_BACKOFF_FIRST", 0.05)
    received: list[dict[str, Any]] = []

    async def deliver(message: dict[str, Any]) -> None:
        received.append(message)

    broker = RedisBroker(redis_url, channel, deliver)
    handle, failed = broker._handle, []  # pyright: ignore[reportPrivateUsage]

    async def once_broken(message: dict[str, Any]) -> None:
        if not failed:
            failed.append(1)
            raise RuntimeError("a bug in the subscriber")  # out of the listening loop, as redis-py's own might
        await handle(message)

    monkeypatch.setattr(broker, "_handle", once_broken)
    await broker.start()
    try:
        async with asyncio.timeout(10):  # a bound, as above
            while not received:
                await broker.publish({"n": 2})
                await asyncio.sleep(0.1)
    finally:
        await broker.close()
    assert received[0] == {"n": 2}
    assert "a bug in the subscriber" in caplog.text
