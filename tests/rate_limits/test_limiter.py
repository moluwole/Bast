"""The limiter: one action call becomes store hits, a refusal, a log line and (once per period) an audit entry."""

import dataclasses
import logging
from collections.abc import Mapping, Sequence
from types import EllipsisType
from typing import Any

import pytest
from starlette.datastructures import Headers

from bast._context import ANONYMOUS, Actor
from bast.errors import Busy, RateLimited, RateLimitUnavailable
from bast.hooks import AuditRecord, get_hooks, install
from bast.rate_limits.limiter import CallInfo, Limiter
from bast.rate_limits.limits import Fail, RateLimit, RateLimitResult
from bast.rate_limits.store import Decision, Hit, MemoryStore, Store, StoreUnavailable
from bast.rate_limits.table import LimiterConfig

USER = Actor(type="user", id="7")
PEER = "203.0.113.5"
PEER_NETWORK = "203.0.113.0"  # what the audit entry keeps of PEER: AUDIT_CLIENT_ADDRESS=truncate


class RecordingStore(MemoryStore):
    """A memory store on a fake clock that remembers every key it was handed."""

    def __init__(self, now: list[float]) -> None:
        super().__init__(clock=lambda: now[0])
        self.batches: list[list[Hit]] = []
        self.marker_keys: list[str] = []

    async def hit(self, hits: Sequence[Hit]) -> Decision:
        self.batches.append(list(hits))
        return await super().hit(hits)

    async def first_refusal(self, key: str, ttl: float) -> bool:
        self.marker_keys.append(key)
        return await super().first_refusal(key, ttl)


class DownStore(MemoryStore):
    async def hit(self, hits: Sequence[Hit]) -> Decision:
        raise StoreUnavailable("connection refused")


class Sink:
    def __init__(self) -> None:
        self.entries: list[AuditRecord] = []

    async def record(self, entry: AuditRecord) -> None:
        self.entries.append(entry)


@pytest.fixture
def now() -> list[float]:
    return [0.0]


@pytest.fixture
def store(now: list[float]) -> RecordingStore:
    return RecordingStore(now)


@pytest.fixture
def sink() -> Sink:
    sink = Sink()
    install(dataclasses.replace(get_hooks(), audit=sink))
    return sink


def limiter(
    store: Store,
    table: Mapping[str, tuple[RateLimit, ...]],
    *,
    fail: Fail = "open",
    digest_key: bytes | None = b"k" * 64,
) -> Limiter:
    return Limiter(LimiterConfig(table, store, fail, digest_key))


def call(
    action: str = "login",
    *,
    via: str = "rest",
    actor: Actor = ANONYMOUS,
    organization_id: int | None = None,
    headers: Mapping[str, str] | None = None,
    client: str | None = PEER,
    client_address: str | None | EllipsisType = ...,
    input: Mapping[str, Any] | None = None,  # noqa: A002
    audited: bool = True,
) -> CallInfo:
    """A call; its `client_address` the door resolved is `client` unless given (no trusted proxy)."""
    address = client if isinstance(client_address, EllipsisType) else client_address
    return CallInfo(action, via, actor, organization_id, headers or {}, client, address, input or {}, audited)


async def refused(lim: Limiter, info: CallInfo) -> RateLimited:
    with pytest.raises(RateLimited) as caught:
        await lim.check(info)
    return caught.value


async def test_no_limits_no_store_call(store: RecordingStore):
    lim = limiter(store, {"other": (RateLimit("1/minute", by="ip"),)})
    for _ in range(3):
        await lim.check(call("login"))
    assert store.batches == []


async def test_refuses_with_retry_after(store: RecordingStore, now: list[float], caplog: pytest.LogCaptureFixture):
    lim = limiter(store, {"login": (RateLimit("2/minute", by="ip"),)})
    await lim.check(call())
    await lim.check(call())
    now[0] = 0.5
    with caplog.at_level(logging.WARNING, logger="bast.rate_limits"):
        error = await refused(lim, call())
    assert error.retry_after == 30  # TAT 60 - tolerance 30 - now 0.5 = 29.5, rounded up
    [record] = [r for r in caplog.records if r.name == "bast.rate_limits"]
    assert record.levelno == logging.WARNING
    assert record.getMessage() == f"Rate limited login via rest: 2/minute by ip from {PEER}; retry after 30s"
    now[0] = 30.0
    await lim.check(call())


async def test_one_batch_per_call_keyed_by_action_and_limit(store: RecordingStore):
    lim = limiter(store, {"login": (RateLimit("5/minute", by="ip"), RateLimit("5/minute", by="input:email"))})
    await lim.check(call(input={"email": "a@x.com"}))
    [batch] = store.batches
    assert [h.key.split(":")[0] for h in batch] == ["login", "login"]
    assert batch[0].key != batch[1].key
    assert batch[0].interval == pytest.approx(12.0)
    assert batch[0].tolerance == pytest.approx(48.0)


V1 = (RateLimit("100/minute", by="ip"), RateLimit("1000/day", by="ip"))


async def reorder_then_call(store: Store) -> None:
    """30 calls under V1, then one under V1 reordered: each limit must keep its own counter."""
    for _ in range(30):
        await limiter(store, {"export": V1}).check(call("export"))
    await limiter(store, {"export": V1[::-1]}).check(call("export"))


async def test_reordering_limits_keeps_each_counter(store: RecordingStore):
    await reorder_then_call(store)


async def test_reordering_limits_keeps_each_counter_in_redis(redis_url: str):
    from bast.rate_limits.redis_store import RedisStore
    from tests.conftest import REDIS_PREFIX

    redis_store = RedisStore(redis_url, prefix=f"{REDIS_PREFIX}rl:", timeout=5.0)  # see test_redis_store.py's store
    try:
        await reorder_then_call(redis_store)
    finally:
        await redis_store.close()


@pytest.mark.parametrize("other", ["credential", "actor", "caller"])
async def test_limits_resolving_to_one_counter_charge_it_once(store: RecordingStore, other: str):
    # For an anonymous caller each of these counts the address, as `ip` does: one counter, charged once a call.
    await allows_exactly_ten(store, (RateLimit("10/minute", by="ip"), RateLimit("10/minute", by=other)), call("export"))


async def test_actor_and_caller_charge_a_signed_in_users_counter_once(store: RecordingStore):
    table = (RateLimit("10/minute", by="actor"), RateLimit("10/minute", by="caller"))
    await allows_exactly_ten(store, table, call("export", actor=USER))


async def test_limits_resolving_to_one_counter_charge_it_once_in_redis(redis_url: str):
    from bast.rate_limits.redis_store import RedisStore
    from tests.conftest import REDIS_PREFIX

    redis_store = RedisStore(redis_url, prefix=f"{REDIS_PREFIX}rl:", timeout=5.0)  # see test_redis_store.py's store
    try:
        await allows_exactly_ten(
            redis_store, (RateLimit("10/minute", by="ip"), RateLimit("10/minute", by="credential")), call("export")
        )
    finally:
        await redis_store.close()


async def allows_exactly_ten(store: Store, limits: tuple[RateLimit, ...], info: CallInfo) -> None:
    lim = limiter(store, {"export": limits})
    for _ in range(10):
        await lim.check(info)
    await refused(lim, info)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (RateLimit("1/minute", by="ip"), RateLimit("1/hour", by="ip")),  # the rate changed
        (RateLimit("2/minute", by="ip", burst=2), RateLimit("2/minute", by="ip", burst=1)),  # the burst changed
    ],
)
async def test_changed_limit_gets_a_fresh_counter(store: RecordingStore, old: RateLimit, new: RateLimit):
    await limiter(store, {"export": (old,)}).check(call("export"))
    await limiter(store, {"export": (new,)}).check(call("export"))  # not judged by the old limit's TAT


@pytest.mark.parametrize("rate", ["6/second", "7/minute", "3/second", "7/second", "11/minute", "13/15minutes"])
@pytest.mark.parametrize("at", [4980874.10, 0.3, 123456789.987654, 2.0**31 + 0.7])
async def test_full_burst_in_one_tick(rate: str, at: float):
    # Float GCRA lost a call of the burst at large clock values (6/second gave 5): the whole count, no more.
    store = MemoryStore(clock=lambda: at)
    limit = RateLimit(rate, by="ip")
    lim = limiter(store, {"export": (limit,)})
    for _ in range(limit.count):
        await lim.check(call("export"))
    await refused(lim, call("export"))


async def test_door_filter(store: RecordingStore):
    lim = limiter(store, {"login": (RateLimit("1/minute", by="ip", doors=("graphql",)),)})
    await lim.check(call(via="rest"))
    await lim.check(call(via="rest"))
    assert store.batches == []
    await lim.check(call(via="graphql"))
    await refused(lim, call(via="graphql"))


async def test_input_field_normalized(store: RecordingStore):
    lim = limiter(store, {"login": (RateLimit("1/minute", by="input:email"),)})
    await lim.check(call(input={"email": "A@x.com "}, client="198.51.100.1"))
    await refused(lim, call(input={"email": "a@x.com"}, client="198.51.100.2"))
    await lim.check(call(input={"email": "b@x.com"}))


async def test_input_non_string_values_count_by_value(store: RecordingStore):
    lim = limiter(store, {"vote": (RateLimit("1/minute", by="input:choice"),)})
    await lim.check(call("vote", input={"choice": {"b": 1, "a": [2]}}))
    await refused(lim, call("vote", input={"choice": {"a": [2], "b": 1}}))
    await lim.check(call("vote", input={"choice": 3}))


async def test_input_missing_skips_limit(store: RecordingStore):
    lim = limiter(store, {"login": (RateLimit("1/minute", by="input:email"), RateLimit("5/minute", by="ip"))})
    await lim.check(call(input={}))
    await lim.check(call(input={"email": None}))
    ip_key = store.batches[0][0].key
    assert [[h.key for h in batch] for batch in store.batches] == [[ip_key], [ip_key]]


async def test_organization_none_skips(store: RecordingStore):
    lim = limiter(store, {"report": (RateLimit("1/minute", by="organization"),)})
    await lim.check(call("report"))
    await lim.check(call("report"))
    assert store.batches == []
    await lim.check(call("report", organization_id=4))
    await refused(lim, call("report", organization_id=4, client="198.51.100.9"))
    await lim.check(call("report", organization_id=5))


async def test_caller_counts_the_user_across_access_tokens(store: RecordingStore):
    # Refreshing mints a new access token: it must not reset the signed-in user's count.
    lim = limiter(store, {"export": (RateLimit("1/minute"),)})
    await lim.check(call("export", actor=USER, headers={"authorization": "Bearer token-one"}))
    await refused(lim, call("export", actor=USER, headers={"authorization": "Bearer token-two"}))


async def test_caller_counts_api_keys_apart(store: RecordingStore):
    # An API key is its own actor, so each key counts on its own; the same key twice counts together.
    lim = limiter(store, {"export": (RateLimit("1/minute"),)})
    key_one, key_two = Actor(type="api_key", id="1"), Actor(type="api_key", id="2")
    await lim.check(call("export", actor=key_one, headers={"x-api-key": "key-one"}))
    await lim.check(call("export", actor=key_two, headers={"x-api-key": "key-two"}))
    await refused(lim, call("export", actor=key_one, headers={"X-Api-Key": "key-one"}))


async def test_credential_counts_each_access_token(store: RecordingStore):
    lim = limiter(store, {"export": (RateLimit("1/minute", by="credential"),)})
    await lim.check(call("export", actor=USER, headers={"authorization": "Bearer token-one"}))
    await lim.check(call("export", actor=USER, headers={"authorization": "Bearer token-two"}))
    await refused(lim, call("export", actor=USER, headers={"authorization": "Bearer token-one"}))


async def test_caller_without_credential_counts_actor_then_ip(store: RecordingStore):
    lim = limiter(store, {"export": (RateLimit("1/minute"),)})
    await lim.check(call("export", actor=USER, client="198.51.100.1"))
    await refused(lim, call("export", actor=USER, client="198.51.100.2"))
    await lim.check(call("export", client="198.51.100.1"))  # anonymous: its address, not the user's counter
    await refused(lim, call("export", client="198.51.100.1"))


async def test_credential_counts_bearer_value(store: RecordingStore):
    lim = limiter(store, {"export": (RateLimit("1/minute", by="credential"),)})
    await lim.check(call("export", actor=USER, headers={"Authorization": "Bearer one"}))
    await lim.check(call("export", actor=USER, headers={"authorization": "Bearer two"}))
    await refused(lim, call("export", actor=USER, headers=Headers({"authorization": "Bearer one"})))


async def test_actor_part_anonymous_counts_ip(store: RecordingStore):
    lim = limiter(store, {"export": (RateLimit("1/minute", by="actor"),)})
    await lim.check(call("export", actor=Actor(type="api_key", id="7")))
    await lim.check(call("export", actor=USER))  # same id, other type: a separate counter
    await lim.check(call("export"))
    await refused(lim, call("export"))


async def test_spoofed_xff_counts_peer(store: RecordingStore):
    lim = limiter(store, {"login": (RateLimit("1/minute", by="ip"),)})
    await lim.check(call(headers={"x-forwarded-for": "192.0.2.1"}))
    await refused(lim, call(headers={"x-forwarded-for": "192.0.2.2"}))


async def test_ip_counts_the_resolved_address_not_the_peer(store: RecordingStore):
    # Behind one proxy (the peer), two clients count apart; one client through two proxies counts once.
    lim = limiter(store, {"login": (RateLimit("1/minute", by="ip"),)})
    await lim.check(call(client="10.0.0.1", client_address="192.0.2.1"))
    await lim.check(call(client="10.0.0.1", client_address="192.0.2.2"))
    await refused(lim, call(client="10.0.0.2", client_address="192.0.2.1"))


async def test_audit_first_refusal_only(store: RecordingStore, sink: Sink, caplog: pytest.LogCaptureFixture):
    lim = limiter(store, {"login": (RateLimit("1/hour", by="ip"),)})
    await lim.check(call(actor=USER))
    with caplog.at_level(logging.WARNING, logger="bast.rate_limits"):
        for _ in range(3):
            await refused(lim, call(actor=USER, via="graphql"))
    assert sink.entries == [
        AuditRecord(USER, None, "login", "graphql", None, {}, "denied", "RateLimited", client_address=PEER_NETWORK)
    ]
    assert len([r for r in caplog.records if r.name == "bast.rate_limits"]) == 3


async def test_audit_again_after_the_period(store: RecordingStore, sink: Sink, now: list[float]):
    lim = limiter(store, {"login": (RateLimit("1/hour", by="ip", burst=1),)})
    await lim.check(call())
    await refused(lim, call())
    now[0] = 3599.0
    await refused(lim, call())
    assert len(sink.entries) == 1
    now[0] = 3600.5
    await lim.check(call())
    await refused(lim, call())
    assert len(sink.entries) == 2


async def test_unaudited_action_logs_not_audits(
    store: RecordingStore, sink: Sink, caplog: pytest.LogCaptureFixture
):
    lim = limiter(store, {"search": (RateLimit("1/minute", by="ip"),)})
    await lim.check(call("search", audited=False))
    with caplog.at_level(logging.WARNING, logger="bast.rate_limits"):
        await refused(lim, call("search", audited=False))
    assert sink.entries == []
    assert store.marker_keys == []
    assert len([r for r in caplog.records if r.name == "bast.rate_limits"]) == 1


async def test_no_audit_sink_still_refuses(store: RecordingStore):
    lim = limiter(store, {"login": (RateLimit("1/minute", by="ip"),)})
    await lim.check(call())
    await refused(lim, call())
    assert store.marker_keys == []


async def test_audit_failure_still_refuses(store: RecordingStore, caplog: pytest.LogCaptureFixture):
    class Broken:
        async def record(self, entry: AuditRecord) -> None:
            raise RuntimeError("audit table gone")

    install(dataclasses.replace(get_hooks(), audit=Broken()))
    lim = limiter(store, {"login": (RateLimit("1/minute", by="ip"),)})
    await lim.check(call())
    with caplog.at_level(logging.WARNING, logger="bast.rate_limits"):
        await refused(lim, call())
    assert any("audit" in r.getMessage() for r in caplog.records if r.name == "bast.rate_limits")


async def test_first_refusal_failure_still_refuses(now: list[float], sink: Sink):
    class MarkerDown(RecordingStore):
        async def first_refusal(self, key: str, ttl: float) -> bool:
            raise StoreUnavailable("gone")

    lim = limiter(MarkerDown(now), {"login": (RateLimit("1/minute", by="ip"),)})
    await lim.check(call())
    await refused(lim, call())
    assert sink.entries == []


async def test_store_down_open(caplog: pytest.LogCaptureFixture):
    lim = limiter(DownStore(), {"login": (RateLimit("1/minute", by="ip"),)})
    with caplog.at_level(logging.WARNING, logger="bast.rate_limits"):
        await lim.check(call())
        await lim.check(call())
    assert len([r for r in caplog.records if r.name == "bast.rate_limits"]) == 1


async def test_store_down_warning_repeats_after_a_minute(caplog: pytest.LogCaptureFixture):
    clock = [100.0]
    lim = Limiter(
        LimiterConfig({"login": (RateLimit("1/minute", by="ip"),)}, DownStore(), "open", None),
        clock=lambda: clock[0],
    )
    with caplog.at_level(logging.WARNING, logger="bast.rate_limits"):
        await lim.check(call())
        clock[0] = 159.0
        await lim.check(call())
        clock[0] = 160.0
        await lim.check(call())
    assert len([r for r in caplog.records if r.name == "bast.rate_limits"]) == 2


async def test_store_down_closed():
    lim = limiter(DownStore(), {"login": (RateLimit("1/minute", by="ip", fail="closed"),)})
    with pytest.raises(RateLimitUnavailable) as caught:
        await lim.check(call())
    assert isinstance(caught.value, Busy)  # answered as Busy: 503 `busy`, Retry-After 1
    assert (caught.value.code, caught.value.retry_after) == ("busy", 1)
    assert caught.value.message == "Rate limiting is unavailable; try again in a moment"


async def test_store_down_closed_by_app_default():
    lim = limiter(DownStore(), {"login": (RateLimit("1/minute", by="ip"),)}, fail="closed")
    with pytest.raises(Busy):
        await lim.check(call())


async def test_store_down_limit_opens_despite_closed_default():
    lim = limiter(DownStore(), {"login": (RateLimit("1/minute", by="ip", fail="open"),)}, fail="closed")
    await lim.check(call())


async def test_store_down_closed_only_counts_applicable_limits():
    table = {"login": (RateLimit("1/minute", by="input:email", fail="closed"), RateLimit("1/minute", by="ip"))}
    lim = limiter(DownStore(), table)
    await lim.check(call(input={}))  # the closed limit does not apply: the open one decides
    with pytest.raises(Busy):
        await lim.check(call(input={"email": "a@x.com"}))


class WrongIndexStore(MemoryStore):
    """A broken store: it refuses, naming a hit it was never given."""

    async def hit(self, hits: Sequence[Hit]) -> Decision:
        return Decision(False, 5.0, len(hits) + 3)


@pytest.mark.parametrize(("fail", "outcome"), [("open", None), ("closed", RateLimitUnavailable)])
async def test_refusal_naming_no_hit_is_an_outage(
    fail: Fail, outcome: type[Exception] | None, caplog: pytest.LogCaptureFixture
):
    lim = limiter(WrongIndexStore(), {"login": (RateLimit("1/minute", by="ip"),)}, fail=fail)
    with caplog.at_level(logging.WARNING, logger="bast.rate_limits"):
        if outcome is None:
            await lim.check(call())
        else:
            with pytest.raises(outcome):
                await lim.check(call())
    assert any("store unavailable" in r.getMessage() for r in caplog.records)


async def test_unkeyed_digest_still_works(store: RecordingStore):
    lim = limiter(store, {"login": (RateLimit("1/minute", by="ip"),)}, digest_key=None)
    await lim.check(call())
    await refused(lim, call())


async def test_no_secret_in_keys_or_logs(store: RecordingStore, sink: Sink, caplog: pytest.LogCaptureFixture):
    email, api_key, bearer = "Victim@Example.com", "sk_live_supersecret", "Bearer tok_supersecret"
    table = {
        "login": (
            RateLimit("1/minute", by=("input:email", "ip")),
            RateLimit("1/minute", by="credential"),
            RateLimit("1/minute", by="caller"),
        )
    }
    lim = limiter(store, table)
    with caplog.at_level(logging.DEBUG):
        presented = (
            (Actor(type="api_key", id="3"), {"x-api-key": api_key}, "198.51.100.1"),
            (USER, {"authorization": bearer}, "198.51.100.2"),
        )
        for actor, headers, client in presented:
            await lim.check(call(actor=actor, headers=headers, client=client, input={"email": email}))
            await refused(lim, call(actor=actor, headers=headers, client=client, input={"email": email}))
    keys = [h.key for batch in store.batches for h in batch] + store.marker_keys
    texts = keys + [r.getMessage() for r in caplog.records] + [repr(e) for e in sink.entries]
    secrets = (email, email.casefold(), api_key, bearer, "tok_supersecret")
    assert not [text for text in texts for secret in secrets if secret in text]
    assert all(r.getMessage() for r in caplog.records if r.name == "bast.rate_limits")


async def test_bearer_scheme_case_and_spacing_share_a_counter(store: RecordingStore):
    lim = limiter(store, {"export": (RateLimit("2/minute", by="credential"),)})
    await lim.check(call("export", actor=USER, headers={"authorization": "Bearer tok"}))
    await lim.check(call("export", actor=USER, headers={"authorization": "bearer tok"}))
    await refused(lim, call("export", actor=USER, headers={"authorization": "BEARER  tok "}))


async def test_api_key_whitespace_shares_a_counter(store: RecordingStore):
    lim = limiter(store, {"export": (RateLimit("1/minute", by="credential"),)})
    await lim.check(call("export", actor=USER, headers={"x-api-key": "key"}))
    await refused(lim, call("export", actor=USER, headers={"x-api-key": " key "}))


@pytest.mark.parametrize("by", ["caller", "credential"])
async def test_anonymous_credential_headers_are_ignored(store: RecordingStore, by: str):
    lim = limiter(store, {"export": (RateLimit("1/minute", by=by),)})
    await lim.check(call("export", headers={"x-api-key": "random-1"}))
    await refused(lim, call("export", headers={"x-api-key": "random-2"}))
    await refused(lim, call("export", headers={"authorization": "Bearer random-3"}))


@pytest.mark.parametrize("value", [2**70, {1: "a"}, {"a": 1, 2: "b"}])
async def test_input_values_the_canonical_form_cannot_write_are_counted(store: RecordingStore, value: object):
    lim = limiter(store, {"vote": (RateLimit("1/minute", by="input:choice"),)})
    await lim.check(call("vote", input={"choice": value}))
    await refused(lim, call("vote", input={"choice": value}))


async def test_big_int_dict_counts_the_same_in_any_key_order(store: RecordingStore):
    lim = limiter(store, {"vote": (RateLimit("1/minute", by="input:choice"),)})
    await lim.check(call("vote", input={"choice": {"a": 2**70, "b": 1}}))
    await refused(lim, call("vote", input={"choice": {"b": 1, "a": 2**70}}))


async def test_big_ints_count_apart(store: RecordingStore):
    lim = limiter(store, {"vote": (RateLimit("1/minute", by="input:choice"),)})
    await lim.check(call("vote", input={"choice": 2**70}))
    await lim.check(call("vote", input={"choice": 2**70 + 1}))
    await refused(lim, call("vote", input={"choice": 2**70}))


# --- refuse="pass": being over the limit is handed to the action ----------------------------------------------


async def test_pass_returns_the_result_instead_of_raising(store: RecordingStore, now: list[float]):
    passing = RateLimit("2/minute", by="ip", refuse="pass")
    lim = limiter(store, {"login": (passing,)})
    assert await lim.check(call()) is None
    assert await lim.check(call()) is None
    now[0] = 0.5
    result = await lim.check(call())
    assert result == RateLimitResult(retry_after=30, limit=passing)  # as the refusal would say: 29.5, rounded up


async def test_pass_result_retry_after_is_at_least_one(store: RecordingStore, now: list[float]):
    lim = limiter(store, {"login": (RateLimit("1/second", by="ip", refuse="pass"),)})
    await lim.check(call())
    now[0] = 0.9999
    result = await lim.check(call())
    assert result is not None and result.retry_after == 1


async def test_raise_wins_over_pass_when_both_are_over(store: RecordingStore):
    lim = limiter(
        store,
        {"login": (RateLimit("1/minute", by="ip"), RateLimit("1/hour", by="input:email", refuse="pass"))},
    )
    assert await lim.check(call(input={"email": "a@x.io"})) is None
    error = await refused(lim, call(input={"email": "a@x.io"}))
    assert error.retry_after == 3600  # the longest wait over all the limits that are over


async def test_pass_with_raise_within_its_limit(store: RecordingStore):
    passing = RateLimit("1/hour", by="input:email", refuse="pass")
    lim = limiter(store, {"login": (RateLimit("10/minute", by="ip"), passing)})
    await lim.check(call(input={"email": "a@x.io"}))
    result = await lim.check(call(input={"email": "a@x.io"}))
    assert result is not None and result.limit == passing and result.retry_after == 3600


async def test_a_passed_call_is_not_charged(store: RecordingStore):
    lim = limiter(
        store,
        {"login": (RateLimit("2/hour", by="ip"), RateLimit("1/hour", by="input:email", refuse="pass"))},
    )
    await lim.check(call(input={"email": "a@x.io"}))
    for _ in range(3):  # passed: the per-address limit is charged by none of them
        assert await lim.check(call(input={"email": "a@x.io"})) is not None
    assert await lim.check(call(input={"email": "b@x.io"})) is None  # the address's second slot is still free
    await refused(lim, call(input={"email": "c@x.io"}))


async def test_pass_dedup_still_passes(store: RecordingStore):
    # `ip` and `caller` for an anonymous caller are one counter at one rate: charged once, and still passed.
    lim = limiter(
        store,
        {"login": (RateLimit("1/hour", by="ip", refuse="pass"), RateLimit("1/hour", by="caller", refuse="pass"))},
    )
    await lim.check(call())
    assert len(store.batches[-1]) == 1
    assert await lim.check(call()) is not None


async def test_pass_logs_as_a_refusal(store: RecordingStore, caplog: pytest.LogCaptureFixture):
    lim = limiter(store, {"login": (RateLimit("1/hour", by="ip", refuse="pass"),)})
    await lim.check(call())
    with caplog.at_level(logging.WARNING, logger="bast.rate_limits"):
        await lim.check(call())
    [record] = [r for r in caplog.records if r.name == "bast.rate_limits"]
    assert record.getMessage() == f"Rate limited login via rest: 1/hour by ip from {PEER}; retry after 3600s"


async def test_pass_audits_once_with_the_marker(store: RecordingStore, sink: Sink):
    lim = limiter(store, {"login": (RateLimit("1/hour", by="ip", refuse="pass"),)})
    await lim.check(call(actor=USER))
    for _ in range(3):
        await lim.check(call(actor=USER, via="graphql"))
    assert sink.entries == [
        AuditRecord(
            USER, None, "login", "graphql", None, {"rate_limit": "passed"}, "denied", "RateLimited", client_address=PEER_NETWORK
        )
    ]


async def test_pass_store_down_closed_still_raises():
    lim = limiter(DownStore(), {"login": (RateLimit("1/minute", by="ip", fail="closed", refuse="pass"),)})
    with pytest.raises(RateLimitUnavailable):
        await lim.check(call())


async def test_pass_store_down_open_runs_without_a_result():
    lim = limiter(DownStore(), {"login": (RateLimit("1/minute", by="ip", refuse="pass"),)})
    assert await lim.check(call()) is None


async def test_var_reset_after_call(store: RecordingStore):
    # The middleware sets the hand-over only around `call_next()`: after the call (whatever came of it), the
    # task's next call starts with nothing handed over.
    from bast._action_chain import ActionCall
    from bast.rate_limits.limiter import PASSED, rate_limit_middleware

    lim = limiter(store, {"login": (RateLimit("1/hour", by="ip", refuse="pass"),)})
    middleware = rate_limit_middleware(lim, [])
    seen: list[RateLimitResult | None] = []

    async def action() -> None:
        seen.append(PASSED.get())
        raise ValueError("the action failed")

    info = ActionCall("login", "rest", ANONYMOUS, None, {}, PEER, PEER, {})
    for _ in range(2):
        with pytest.raises(ValueError, match="the action failed"):
            await middleware(info, action)
    assert seen[0] is None and seen[1] is not None
    assert PASSED.get() is None


@pytest.mark.parametrize("pass_first", [True, False], ids=["pass-then-raise", "raise-then-pass"])
@pytest.mark.parametrize("other", ["ip", "credential", "caller"])
async def test_a_raise_limit_sharing_a_pass_limits_counter_still_raises(
    store: RecordingStore, pass_first: bool, other: str
):
    # For an anonymous caller `credential` and `caller` count the address, as `ip` does: at one rate, the two
    # limits are one counter, charged once. Whichever is listed first, the raise limit must still refuse.
    passing, raising = RateLimit("1/hour", by="ip", refuse="pass"), RateLimit("1/hour", by=other)
    lim = limiter(store, {"login": (passing, raising) if pass_first else (raising, passing)})
    assert await lim.check(call()) is None
    assert len(store.batches[-1]) == 1  # still one counter: the keys are unchanged
    error = await refused(lim, call())
    assert error.retry_after == 3600


@pytest.mark.parametrize("pass_first", [True, False], ids=["pass-then-raise", "raise-then-pass"])
async def test_a_closed_limit_sharing_a_counter_with_a_pass_limit_fails_closed(pass_first: bool):
    # Store down: whichever of the two limits on the shared counter is kept, the closed one must still refuse.
    passing = RateLimit("1/hour", by="ip", refuse="pass", fail="closed")
    raising = RateLimit("1/hour", by="caller", fail="open")
    lim = limiter(DownStore(), {"login": (passing, raising) if pass_first else (raising, passing)})
    with pytest.raises(RateLimitUnavailable):
        await lim.check(call())


@pytest.mark.parametrize("pass_first", [True, False], ids=["pass-then-raise", "raise-then-pass"])
async def test_a_closed_raise_limit_sharing_a_counter_with_an_open_pass_limit_fails_closed(pass_first: bool):
    passing = RateLimit("1/hour", by="ip", refuse="pass", fail="open")
    raising = RateLimit("1/hour", by="caller", fail="closed")
    lim = limiter(DownStore(), {"login": (passing, raising) if pass_first else (raising, passing)})
    with pytest.raises(RateLimitUnavailable):
        await lim.check(call())


async def test_raise_only_limits_sharing_a_counter_keep_todays_outage_behaviour():
    # Unchanged by G22 (a follow-up ticket covers it): of two "raise" limits on one counter, the first listed is the
    # one whose `fail` applies.
    first_open = (RateLimit("1/hour", by="ip", fail="open"), RateLimit("1/hour", by="caller", fail="closed"))
    assert await limiter(DownStore(), {"login": first_open}).check(call()) is None
    with pytest.raises(RateLimitUnavailable):
        await limiter(DownStore(), {"login": first_open[::-1]}).check(call())


# --- scope: one counter several actions share (17tnw2bv7wf) ------------------------------------------------------

ONBOARDING = RateLimit("3/minute", by="ip", scope="onboarding")


async def test_a_scope_is_one_budget_across_actions(store: RecordingStore):
    lim = limiter(store, {"update_step": (ONBOARDING,), "complete": (ONBOARDING,)})
    await lim.check(call("update_step"))
    await lim.check(call("update_step"))
    await lim.check(call("complete"))
    await refused(lim, call("complete"))
    await refused(lim, call("update_step"))


async def test_a_scoped_counter_is_keyed_by_its_scope_not_the_action(store: RecordingStore):
    await limiter(store, {"update_step": (ONBOARDING,)}).check(call("update_step"))
    [[hit]] = store.batches
    assert hit.key.startswith("scope:onboarding:")


async def test_identical_unscoped_limits_still_count_per_action(store: RecordingStore):
    same = RateLimit("1/minute", by="ip")
    lim = limiter(store, {"update_step": (same,), "complete": (same,)})
    await lim.check(call("update_step"))
    await lim.check(call("complete"))
    assert [h.key.split(":")[0] for [h] in store.batches] == ["update_step", "complete"]


async def test_different_scopes_count_apart(store: RecordingStore):
    lim = limiter(
        store,
        {"a": (RateLimit("1/minute", by="ip", scope="one"),), "b": (RateLimit("1/minute", by="ip", scope="two"),)},
    )
    await lim.check(call("a"))
    await lim.check(call("b"))


async def test_a_scope_counts_each_value_of_by_apart(store: RecordingStore):
    one = RateLimit("1/minute", by="ip", scope="onboarding")
    lim = limiter(store, {"update_step": (one,), "complete": (one,)})
    await lim.check(call("update_step", client="203.0.113.5"))
    await lim.check(call("complete", client="198.51.100.7"))
    await refused(lim, call("complete", client="203.0.113.5"))


async def test_a_scope_wins_over_a_shared_counter_name(store: RecordingStore):
    # `sign_in` counts under `login`'s name; a scoped limit on it counts under the scope, with every other action in it.
    config = LimiterConfig({"sign_in": (ONBOARDING,), "complete": (ONBOARDING,)}, store, "open", b"k" * 64)
    lim = Limiter(config)
    for _ in range(3):
        await lim.check(call("sign_in"))
    await refused(lim, call("complete"))


async def test_a_scope_shared_by_a_pass_action_and_a_raise_action(store: RecordingStore):
    passing = RateLimit("1/minute", by="ip", scope="onboarding", refuse="pass")
    raising = RateLimit("1/minute", by="ip", scope="onboarding")
    lim = limiter(store, {"update_step": (passing,), "complete": (raising,)})
    await lim.check(call("complete"))
    result = await lim.check(call("update_step"))
    assert result is not None and result.limit == passing
    await refused(lim, call("complete"))


async def test_a_scope_is_one_budget_across_actions_in_redis(redis_url: str):
    from bast.rate_limits.redis_store import RedisStore
    from tests.conftest import REDIS_PREFIX

    redis_store = RedisStore(redis_url, prefix=f"{REDIS_PREFIX}rl:", timeout=5.0)  # see test_redis_store.py's store
    try:
        lim = limiter(redis_store, {"update_step": (ONBOARDING,), "complete": (ONBOARDING,)})
        await lim.check(call("update_step"))
        await lim.check(call("complete"))
        await lim.check(call("update_step"))
        await refused(lim, call("complete"))
    finally:
        await redis_store.close()


async def test_an_action_named_like_a_scope_keeps_its_own_counter(store: RecordingStore):
    # An action's explicit `name` is free text: one called "scope:onboarding" must not draw on the scope's counter.
    unscoped = RateLimit("3/minute", by="ip")
    lim = limiter(store, {"scope:onboarding": (unscoped,), "complete": (ONBOARDING,)})
    for _ in range(3):
        await lim.check(call("complete"))
    await lim.check(call("scope:onboarding"))


async def test_a_scope_audits_each_actions_first_refusal(store: RecordingStore, sink: Sink):
    # The coordinator's ruling: one audit entry per action, per shared counter, per period.
    lim = limiter(store, {"update_step": (ONBOARDING,), "complete": (ONBOARDING,)})
    for _ in range(3):
        await lim.check(call("update_step"))
    for _ in range(2):
        await refused(lim, call("update_step"))
        await refused(lim, call("complete"))
    assert [entry.action for entry in sink.entries] == ["update_step", "complete"]


async def test_an_unscoped_refusal_marker_is_the_counter_key(store: RecordingStore, sink: Sink):
    lim = limiter(store, {"login": (RateLimit("1/hour", by="ip"),)})
    await lim.check(call())
    await refused(lim, call())
    [[hit], _] = store.batches
    assert store.marker_keys == [hit.key]
