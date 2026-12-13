"""GraphQL subscriptions across processes, through Redis (needs `TEST_REDIS_URL`): an event published by another
process reaches a subscriber here, and another process's re-check closes it. The other process is a broker on the
same channel, publishing what the app there would. Pub/sub channels are not per Redis database, so each test uses
a channel of its own."""

import uuid
from typing import Any

import pytest
from pydantic import SecretStr

from bast._context import context, system
from bast.realtime import CloseCode
from tests.realtime.test_redis import patient_brokers as patient_brokers  # noqa: F401  (autouse: same 5 s brokers)
from tests.subscriptions.conftest import AppFactory
from tests.subscriptions.support import team


@pytest.fixture
def channel() -> str:
    return f"bast:realtime:test:{uuid.uuid4().hex}"


async def ignore(message: dict[str, Any]) -> None:
    pass


async def test_an_event_published_by_another_process_reaches_a_subscriber_here(
    shop: AppFactory, redis_url: str, channel: str
) -> None:
    from bast.realtime.broker import RedisBroker

    async with shop(realtime_broker="redis", redis_url=SecretStr(redis_url), realtime_redis_channel=channel) as client:
        owner, _, _ = await team(client)
        async with client.as_user(owner).subscribe("subscription { alertsRaised }") as alerts:
            organization = (await client.as_user(owner)._credential())["organization"]  # pyright: ignore[reportPrivateUsage]
            elsewhere = RedisBroker(redis_url, channel, ignore)  # another process's broker
            try:
                await elsewhere.publish(
                    {"kind": "graphql", "organization": organization, "key": "event/alerts.raised", "data": {"text": "far"}}
                )
                assert (await alerts.next(timeout=5.0))["data"] == {"alertsRaised": {"text": "far"}}
            finally:
                await elsewhere.close()


async def test_a_commit_of_another_process_arrives_as_one_message_in_order(
    shop: AppFactory, redis_url: str, channel: str
) -> None:
    from bast.realtime.broker import RedisBroker

    async with shop(realtime_broker="redis", redis_url=SecretStr(redis_url), realtime_redis_channel=channel) as client:
        owner, _, _ = await team(client)
        async with client.as_user(owner).subscribe("subscription { alertsRaised }") as alerts:
            organization = (await client.as_user(owner)._credential())["organization"]  # pyright: ignore[reportPrivateUsage]
            elsewhere = RedisBroker(redis_url, channel, ignore)  # another process's broker
            try:
                alert = {"kind": "graphql", "organization": organization, "key": "event/alerts.raised"}
                await elsewhere.publish({"kind": "graphql.batch", "messages": [
                    {**alert, "data": 1}, {**alert, "organization": None, "data": 2}, {**alert, "data": 3},
                ]})
                got = [(await alerts.next(timeout=5.0))["data"] for _ in range(2)]
                assert got == [{"alertsRaised": 1}, {"alertsRaised": 3}]
            finally:
                await elsewhere.close()


async def test_a_re_check_from_another_process_closes_the_subscriber(shop: AppFactory, redis_url: str, channel: str) -> None:
    from bast.organizations.models import Membership
    from bast.realtime.broker import RedisBroker

    async with shop(
        realtime_broker="redis", redis_url=SecretStr(redis_url), realtime_redis_channel=channel, realtime_recheck_interval=3600
    ) as client:
        owner, _, _ = await team(client)
        async with context(actor=system("t"), org=None, label="t"):
            membership = (await Membership.where(user_id=owner.id).get())[0]
        key = await client.api_keys.create(org=membership.organization_id, role="owner")
        async with client.as_api_key(key).graphql_socket() as socket:
            alerts = await socket.subscribe("subscription { alertsRaised }")
            async with context(actor=system("t"), org=None, label="t"):
                await key.model.delete()  # revoked by another process, which announces it:
            elsewhere = RedisBroker(redis_url, channel, ignore)
            try:
                await elsewhere.publish(
                    {"kind": "recheck", "actor_type": "api_key", "actor_id": str(key.model.id), "organization": None}
                )
                assert await socket.closed(timeout=5.0) == CloseCode.REVOKED  # a bound: a round trip through Redis
            finally:
                await elsewhere.close()
            assert alerts.error is None
