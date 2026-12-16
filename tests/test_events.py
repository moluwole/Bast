import enum
import logging
from collections.abc import Callable
from datetime import datetime
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import text

from bast import events, on
from bast._context import Context, context, system
from bast.audit import AuditEntry
from bast.auth import User
from bast.database import Database
from bast.errors import ConfigurationError, InvalidInput, NotFound
from bast.events import QUEUED_EVENT, decode_payload, dispatch, encode_payload
from bast.organizations import Organization
from bast.testing import captured_events
from tests.support.log_output import log_output
from tests.support.shop_models import Customer, Order


async def _org(slug: str) -> int:
    """A saved organization: SQLite skips foreign keys, the server databases in CI do not."""
    async with context(actor=system("setup"), org=None, label="setup"):
        org = Organization(name=slug, slug=slug)
        await org.save()
        return org.id


async def test_events_dispatched_after_commit(database: Database) -> None:
    seen: list[Any] = []

    @on("order.approved")
    async def handler(payload: Any) -> None:
        seen.append(payload)

    async with context(actor=system("t"), org=1) as ctx:
        ctx.emit("order.approved", {"id": 1})
        assert seen == []  # not before commit
    assert seen == [{"id": 1}]


async def test_events_dropped_on_rollback(database: Database) -> None:
    seen: list[Any] = []

    @on("order.approved")
    async def handler(payload: Any) -> None:
        seen.append(payload)

    with pytest.raises(RuntimeError):
        async with context(actor=system("t"), org=1) as ctx:
            ctx.emit("order.approved", {"id": 1})
            raise RuntimeError("boom")
    assert seen == []


async def test_handler_exception_does_not_propagate(
    database: Database, caplog: pytest.LogCaptureFixture
) -> None:
    ran: list[str] = []

    @on("x")
    async def bad(payload: Any) -> None:
        raise ValueError("handler broke")

    @on("x")
    async def good(payload: Any) -> None:
        ran.append("good")

    with caplog.at_level(logging.ERROR, logger="bast.events"):
        async with context(actor=system("t"), org=1) as ctx:
            await ctx.session.execute(text("select 1"))
            ctx.emit("x", None)
    assert ran == ["good"]
    assert any(r.name == "bast.events" and r.exc_info for r in caplog.records)


async def test_handlers_run_in_registration_order_and_unknown_events_ignored() -> None:
    order: list[int] = []

    @on("e")
    async def first(payload: Any) -> None:
        order.append(1)

    @on("e")
    async def second(payload: Any) -> None:
        order.append(2)

    await dispatch([("nobody.listens", 0), ("e", None)])
    assert order == [1, 2]


def test_on_rejects_sync_handler() -> None:
    def sync_handler(payload: Any) -> None: ...

    with pytest.raises(ConfigurationError):
        on("e")(sync_handler)  # pyright: ignore[reportArgumentType]


async def test_registry_isolated_between_tests_a() -> None:
    @on("leak")
    async def h(payload: Any) -> None: ...


async def test_registry_isolated_between_tests_b() -> None:
    seen: list[Any] = []
    await dispatch([("leak", 1)])
    assert seen == []
    from bast import events

    assert events._handlers.get("leak") in (None, [])  # pyright: ignore[reportPrivateUsage]


def test_builtin_handlers_survive_registry_snapshots() -> None:
    from bast.mail.sending import MAIL_EVENT, register_handler
    from bast.mail.sending import _deliver  # pyright: ignore[reportPrivateUsage]

    register_handler()  # what the `mail` feature's install does
    with events._registry_snapshot():  # pyright: ignore[reportPrivateUsage]
        events._handlers.clear()  # pyright: ignore[reportPrivateUsage]
    assert events._handlers[MAIL_EVENT] == [_deliver]  # pyright: ignore[reportPrivateUsage]


async def test_failing_partial_handler_is_logged_and_others_still_run(caplog: pytest.LogCaptureFixture) -> None:
    """M-2: a functools.partial (no __qualname__) that raises is logged like any other handler."""
    import functools

    seen: list[Any] = []

    async def failing(tag: str, payload: Any) -> None:
        raise RuntimeError(tag)

    async def after(payload: Any) -> None:
        seen.append(payload)

    on("thing")(functools.partial(failing, "boom"))
    on("thing")(after)
    with caplog.at_level(logging.ERROR, logger="bast.events"):
        await dispatch([("thing", 1)])
    assert seen == [1]
    assert "failed for 'thing'" in caplog.text


async def test_observer_sees_events_in_order_before_handlers() -> None:
    order: list[Any] = []

    @on("a")
    async def handler(payload: Any) -> None:
        order.append(("handler", payload))

    stop = events.observe(lambda name, payload: order.append(("observer", name, payload)))
    try:
        await dispatch([("a", 1), ("b", 2)])
    finally:
        stop()
    assert order == [("observer", "a", 1), ("handler", 1), ("observer", "b", 2)]


async def test_removing_an_observer_stops_it() -> None:
    seen: list[str] = []
    stop = events.observe(lambda name, payload: seen.append(name))
    await dispatch([("a", None)])
    stop()
    stop()  # removing twice is harmless
    await dispatch([("b", None)])
    assert seen == ["a"]


async def test_failing_observer_is_logged_and_handlers_still_run(caplog: pytest.LogCaptureFixture) -> None:
    ran: list[str] = []
    later: list[str] = []

    def bad(name: str, payload: Any) -> None:
        raise ValueError("observer broke")

    @on("x")
    async def handler(payload: Any) -> None:
        ran.append("handler")

    stop_bad = events.observe(bad)
    stop_later = events.observe(lambda name, payload: later.append(name))
    try:
        with caplog.at_level(logging.ERROR, logger="bast.events"):
            await dispatch([("x", None)])
    finally:
        stop_bad()
        stop_later()
    assert ran == ["handler"]
    assert later == ["x"]
    assert any(r.name == "bast.events" and r.exc_info for r in caplog.records)


async def test_observer_sees_events_dispatched_by_the_pipeline(database: Database) -> None:
    from bast import Action, Context, run_action
    from bast.actions import spec_for
    from bast.policies import policy

    @policy("events.ping")
    def anyone(actor: Any, record: Any | None) -> bool:  # pyright: ignore[reportUnusedFunction]
        return True

    class Ping(Action):
        """Emit one event."""

        policy = "events.ping"

        async def handle(self, ctx: Context) -> None:
            ctx.emit("test.pinged", {"n": 1})

    seen: list[tuple[str, Any]] = []
    stop = events.observe(lambda name, payload: seen.append((name, payload)))
    try:
        await run_action(spec_for(Ping), {}, actor=system("t"), organization_id=None, via="internal")
    finally:
        stop()
    assert seen == [("test.pinged", {"n": 1})]


# --- queued handlers: registration -------------------------------------------------------------


def test_queued_handler_registers_a_job_with_defaults() -> None:
    from bast.actions import spec_for
    from bast.events import queued_handlers

    @on("order.approved", queued=True)
    async def send_receipt(ctx: Any, order: Any) -> None: ...

    (qh,) = queued_handlers("order.approved")
    spec = spec_for(qh.job)
    assert (spec.name, qh.job.queue, qh.job.retries, qh.job.backoff, qh.job.timeout) == (
        "event.order.approved.send_receipt",
        "events",
        3,
        5.0,
        300.0,
    )
    assert spec.policy == "events.handle" and spec.internal and "jobs" in spec.requires
    assert qh.job_name == spec.name and qh.event == "order.approved" and qh.handler is send_receipt
    assert "order.approved" in (qh.job.__doc__ or "") and "send_receipt" in (qh.job.__doc__ or "")


def test_queued_handler_options_and_job_name_override() -> None:
    from bast.actions import spec_for
    from bast.events import queued_handlers

    @on("e", queued=True, queue="mail", retries=1, backoff=2.0, timeout=9.0, job_name="receipts")
    async def h(ctx: Any, payload: Any) -> None: ...

    (qh,) = queued_handlers("e")
    assert spec_for(qh.job).name == "receipts"
    assert (qh.job.queue, qh.job.retries, qh.job.backoff, qh.job.timeout) == ("mail", 1, 2.0, 9.0)


async def test_queued_handler_is_not_called_in_process_by_dispatch() -> None:
    seen: list[Any] = []

    @on("e", queued=True)
    async def h(ctx: Any, payload: Any) -> None:
        seen.append(payload)

    await dispatch([("e", 1)])
    assert seen == []


@pytest.mark.parametrize("fn_source", ["one", "three"])
def test_queued_handler_must_take_ctx_and_payload(fn_source: str) -> None:
    async def one(payload: Any) -> None: ...

    async def three(ctx: Any, payload: Any, extra: Any) -> None: ...

    with pytest.raises(ConfigurationError, match="ctx, payload"):
        on("e", queued=True)(one if fn_source == "one" else three)


def test_queued_handler_must_be_async() -> None:
    def sync(ctx: Any, payload: Any) -> None: ...

    with pytest.raises(ConfigurationError, match="must be an async function"):
        on("e", queued=True)(sync)  # pyright: ignore[reportArgumentType]


def test_job_options_without_queued_are_refused() -> None:
    with pytest.raises(ConfigurationError, match="queued=True"):
        on("e", queue="x")
    with pytest.raises(ConfigurationError, match="queued=True"):
        on("e", job_name="x")


def test_colliding_job_names_name_the_fix() -> None:
    from bast.events import queued_handlers

    def make() -> None:
        @on("e", queued=True)
        async def same(ctx: Any, payload: Any) -> None: ...

    make()
    with pytest.raises(ConfigurationError, match="job_name="):
        make()
    assert len(queued_handlers("e")) == 1


def test_overlong_job_name_is_refused() -> None:
    with pytest.raises(ConfigurationError, match="job_name="):

        @on("e", queued=True, job_name="x" * 201)
        async def h(ctx: Any, payload: Any) -> None: ...


def test_queued_registry_isolated_between_tests_a() -> None:
    @on("qleak", queued=True)
    async def h(ctx: Any, payload: Any) -> None: ...


def test_queued_registry_isolated_between_tests_b() -> None:
    from bast.events import queued_handlers

    assert queued_handlers("qleak") == []

    # the same name registers again: the action registry was restored too
    @on("qleak", queued=True)
    async def h(ctx: Any, payload: Any) -> None: ...


def test_explicit_default_job_option_without_queued_is_refused() -> None:
    for option in ({"queue": "events"}, {"retries": 3}, {"backoff": 5.0}, {"timeout": 300.0}):
        with pytest.raises(ConfigurationError, match="queued=True"):
            on("e", **option)  # pyright: ignore[reportArgumentType, reportCallIssue]


def test_empty_job_name_is_refused() -> None:
    with pytest.raises(ConfigurationError, match="job_name"):
        on("e", queued=True, job_name="")


@pytest.mark.parametrize(
    "option",
    [
        {"retries": -1},
        {"retries": True},
        {"retries": 1.5},
        {"backoff": -1.0},
        {"backoff": float("nan")},
        {"backoff": float("inf")},
        {"timeout": 0},
        {"timeout": -1.0},
        {"timeout": float("inf")},
        {"timeout": float("nan")},
        {"backoff": "5"},
        {"timeout": True},
        {"backoff": True},
    ],
)
def test_queued_job_options_are_validated(option: dict[str, Any]) -> None:
    key = next(iter(option))
    with pytest.raises(ConfigurationError, match=key):
        on("e", queued=True, **option)


def test_custom_job_name_colliding_with_a_default_name_names_the_fix() -> None:
    @on("e", queued=True)
    async def first(ctx: Any, payload: Any) -> None: ...

    with pytest.raises(ConfigurationError, match="job_name="):

        @on("other", queued=True, job_name="event.e.first")
        async def second(ctx: Any, payload: Any) -> None: ...


# --- queued handlers without jobs -----------------------------------------------------------------


async def test_queued_handler_runs_after_commit_with_a_context_as_the_emitter(database: Database) -> None:
    seen: list[tuple[Any, Any, Any]] = []

    @on("order.shipped", queued=True)
    async def record_it(ctx: Context, payload: Any) -> None:
        seen.append((ctx.actor, ctx.organization_id, payload))

    emitter = system("emitter")
    async with context(actor=emitter, org=1) as ctx:
        ctx.emit("order.shipped", {"n": 1})
        assert seen == []
    assert seen == [(emitter, 1, {"n": 1})]


async def test_queued_handler_not_run_on_rollback(database: Database) -> None:
    seen: list[Any] = []

    @on("order.shipped", queued=True)
    async def record_it(ctx: Context, payload: Any) -> None:
        seen.append(payload)

    with pytest.raises(RuntimeError):
        async with context(actor=system("t"), org=1) as ctx:
            ctx.emit("order.shipped", {"n": 1})
            raise RuntimeError("boom")
    assert seen == []


async def test_model_payload_is_reloaded_fresh(database: Database) -> None:
    org = await _org("acme")
    seen: list[tuple[str, str]] = []
    same_object: list[bool] = []

    @on("customer.renamed", queued=True)
    async def record_it(ctx: Context, payload: Customer) -> None:
        orders = await Order.query().where(customer_id=payload.id).get()
        seen.append((payload.name, str(len(orders))))
        same_object.append(payload is customer)

    async with context(actor=system("t"), org=org) as ctx:
        customer = Customer(name="Ada", email="ada@example.com")
        await customer.save()
        await Order(customer_id=customer.id, total=Decimal("5")).save()
        ctx.emit("customer.renamed", customer)
        customer.name = "Ada Lovelace"
        await customer.save()
        ctx.session.expunge(customer)  # detached, so the commit does not flush the change below
        customer.name = "Unsaved"  # in memory only: the handler must see the committed value
    assert seen == [("Ada Lovelace", "1")]
    assert same_object == [False]


async def test_queued_handler_can_load_a_relationship_of_a_reloaded_payload(database: Database) -> None:
    org = await _org("acme")
    related: list[Any] = []

    @on("order.placed", queued=True)
    async def record_it(ctx: Context, payload: Order) -> None:
        related.append(await payload.related("customer"))

    async with context(actor=system("t"), org=org) as ctx:
        customer = Customer(name="Ada", email="ada@example.com")
        await customer.save()
        order = Order(customer_id=customer.id, total=Decimal("5"))
        await order.save()
        ctx.emit("order.placed", order)
    assert len(related) == 1
    assert isinstance(related[0], Customer)
    assert related[0].id == customer.id
    assert related[0].name == "Ada"


async def test_captured_events_records_the_internal_queued_entry(database: Database) -> None:
    @on("order.shipped", queued=True)
    async def record_it(ctx: Context, payload: Any) -> None:
        pass

    with captured_events() as captured:
        async with context(actor=system("t"), org=1) as ctx:
            ctx.emit("order.shipped", {"n": 1})
    assert captured.names == ["order.shipped", QUEUED_EVENT]


class _Thing:
    pass


class _Level(enum.IntEnum):
    HIGH = 3


class _Name(enum.StrEnum):
    A = "secret-enum"


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param(lambda: datetime.now(), id="datetime"),
        pytest.param(lambda: {1}, id="set"),
        pytest.param(lambda: float("nan"), id="nan"),
        pytest.param(lambda: {"m": Customer(id=1, name="A", email="a@b.c")}, id="nested model"),
        pytest.param(lambda: Customer(name="A", email="a@b.c"), id="unsaved model"),
        pytest.param(lambda: {1: "a"}, id="int dict key"),
        pytest.param(lambda: {"a": [(1, 2)]}, id="nested tuple"),
        pytest.param(lambda: (1, 2), id="tuple"),
        pytest.param(lambda: _Level.HIGH, id="int enum"),
        pytest.param(lambda: {"k": _Name.A}, id="str enum"),
    ],
)
async def test_unencodable_payload_fails_the_action(database: Database, payload: Callable[[], Any]) -> None:
    org = await _org("acme")
    seen: list[Any] = []

    @on("order.shipped", queued=True)
    async def record_it(ctx: Context, payload: Any) -> None:
        seen.append(payload)

    with pytest.raises(ConfigurationError, match="order.shipped"):
        async with context(actor=system("t"), org=org) as ctx:
            await Customer(name="Kept?", email="k@example.com").save()
            ctx.emit("order.shipped", payload())
    assert seen == []
    async with context(actor=system("t"), org=org):
        assert await Customer.query().get() == []


async def test_failing_queued_handler_is_logged_and_others_run(
    database: Database, caplog: pytest.LogCaptureFixture
) -> None:
    ran: list[str] = []

    @on("x", queued=True)
    async def bad(ctx: Context, payload: Any) -> None:
        raise ValueError("handler broke")

    @on("x", queued=True)
    async def good(ctx: Context, payload: Any) -> None:
        ran.append("good")

    with caplog.at_level(logging.ERROR, logger="bast.events"):
        async with context(actor=system("t"), org=1) as ctx:
            ctx.emit("x", {"secret": "hunter2-payload"})
    assert ran == ["good"]
    assert "Event handler" in caplog.text and "event.x.bad" in caplog.text
    assert "hunter2-payload" not in caplog.text


async def test_queued_handler_writes_are_audited(database: Database) -> None:
    org = await _org("acme")
    @on("customer.welcome", queued=True)
    async def welcome(ctx: Context, payload: Any) -> None:
        await Customer(name="Welcomed", email="w@example.com").save()

    emitter = system("emitter")
    async with context(actor=emitter, org=org, label="emit-block") as ctx:
        ctx.emit("customer.welcome", {"n": 1})
    async with context(actor=system("reader"), org=org):
        found = await AuditEntry.for_current_org().where(action="event.customer.welcome.welcome").get()
    [entry] = found
    assert entry.actor_type == "system"
    assert entry.actor_id == "emitter"
    assert entry.outcome == "succeeded"


async def test_hidden_field_model_payload_is_reloaded_with_the_model(database: Database) -> None:
    seen: list[Any] = []
    same_object: list[bool] = []

    @on("user.signed_up", queued=True)
    async def record_it(ctx: Context, payload: User) -> None:
        seen.append((payload.id, payload.email))
        same_object.append(payload is user)

    async with context(actor=system("t"), org=None) as ctx:
        user = User(email="u@example.com", password_hash="hash-value", name="U")
        await user.save()
        ctx.emit("user.signed_up", user)
    assert seen == [(user.id, "u@example.com")]
    assert same_object == [False]
    assert encode_payload(user) == {"model": "User", "id": user.id}


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param(lambda: datetime.now(), id="datetime"),
        pytest.param(lambda: Customer(name="A", email="a@b.c"), id="unsaved model"),
    ],
)
async def test_emit_without_queued_handlers_appends_only_the_event(payload: Callable[[], Any]) -> None:
    ctx = Context(actor=system("t"), organization_id=None)
    value = payload()  # not encodable, but nobody queued: nothing is encoded
    ctx.emit("nobody.listens", value)
    assert len(ctx.pending_events) == 1
    name, emitted = ctx.pending_events[0]
    assert name == "nobody.listens" and emitted is value


def test_refusal_messages_name_the_type_never_the_value() -> None:
    with pytest.raises(ConfigurationError) as keyed:
        encode_payload({("secret-key",): 1}, "e")
    assert "dict key of type tuple" in str(keyed.value) and "secret-key" not in str(keyed.value)
    with pytest.raises(ConfigurationError) as tupled:
        encode_payload({"a": ("secret-item",)}, "e")
    assert "tuple" in str(tupled.value) and "secret-item" not in str(tupled.value)


def test_enum_refusal_names_the_type_never_the_value() -> None:
    with pytest.raises(ConfigurationError) as refused:
        encode_payload(_Name.A, "e")
    assert "enum member of type _Name" in str(refused.value) and "secret-enum" not in str(refused.value)


@pytest.mark.parametrize("shape", ["list", "dict"])
def test_deeply_nested_payload_is_refused_not_a_recursion_error(shape: str) -> None:
    value: Any = []
    for _ in range(10_000):
        value = [value] if shape == "list" else {"k": value}
    with pytest.raises(ConfigurationError, match="nested too deeply"):
        encode_payload(value, "e")


def test_encode_and_decode_shapes() -> None:
    assert encode_payload({"a": [1, None]}) == {"json": {"a": [1, None]}}
    assert encode_payload(None) == {"json": None}


async def test_decode_rejects_anything_else(database: Database) -> None:
    for not_a_dict in (None, "json"):
        with pytest.raises(InvalidInput):
            await decode_payload(not_a_dict)  # pyright: ignore[reportArgumentType]
    with pytest.raises(InvalidInput):
        await decode_payload({"nope": 1})
    with pytest.raises(InvalidInput):
        await decode_payload({"json": 1, "model": "x"})
    async with context(actor=system("t"), org=1):
        with pytest.raises(ConfigurationError):
            await decode_payload({"model": "NoSuchModel", "id": 1})
        with pytest.raises(NotFound):
            await decode_payload({"model": "Customer", "id": 99999})
        assert await decode_payload({"json": [1]}) == [1]


def _nested(depth: int, shape: str = "list") -> Any:
    """A payload of `depth` nested containers: `depth` lists (or dicts) around a 1."""
    value: Any = 1
    for _ in range(depth):
        value = [value] if shape == "list" else {"k": value}
    return value


@pytest.mark.parametrize("shape", ["list", "dict"])
def test_payload_at_the_depth_cap_is_accepted(shape: str) -> None:
    assert events.MAX_PAYLOAD_DEPTH == 100
    assert encode_payload(_nested(100, shape), "e") == {"json": _nested(100, shape)}


@pytest.mark.parametrize("shape", ["list", "dict"])
def test_payload_past_the_depth_cap_is_refused(shape: str) -> None:
    with pytest.raises(ConfigurationError, match="nested too deeply"):
        encode_payload(_nested(101, shape), "e")


async def test_each_queued_handler_gets_its_own_copy_of_the_payload(
    database: Database, caplog: pytest.LogCaptureFixture
) -> None:
    mutated: list[Any] = []
    seen: list[Any] = []

    @on("order.shipped", queued=True)
    async def mutate(ctx: Context, payload: Any) -> None:
        payload["lines"].append("added by mutate")
        payload["status"] = "changed"
        mutated.append(payload)

    @on("order.shipped", queued=True)
    async def record_it(ctx: Context, payload: Any) -> None:
        seen.append(payload)

    with caplog.at_level(logging.ERROR, logger="bast.events"):
        async with context(actor=system("t"), org=1) as ctx:
            ctx.emit("order.shipped", {"status": "new", "lines": ["a"]})
    assert mutated == [{"status": "changed", "lines": ["a", "added by mutate"]}]  # the mutation happened
    assert seen == [{"status": "new", "lines": ["a"]}]
    assert [r for r in caplog.records if r.name == "bast.events" and r.levelno >= logging.ERROR] == []


async def test_deferred_events_passed_to_dispatch_unchanged_reach_queued_handlers(database: Database) -> None:
    """`defer_events=True` leaves `ctx.pending_events` to the caller: the event, then one internal entry per
    queued handler. Passed to `dispatch` unchanged, they run the queued handler."""
    seen: list[Any] = []

    @on("order.shipped", queued=True)
    async def record_it(ctx: Context, payload: Any) -> None:
        seen.append(payload)

    async with context(actor=system("t"), org=1, defer_events=True) as ctx:
        ctx.emit("order.shipped", {"n": 1})
    assert [name for name, _ in ctx.pending_events] == ["order.shipped", QUEUED_EVENT]
    assert ctx.pending_events[0][1] == {"n": 1}
    assert seen == []

    await dispatch(ctx.pending_events)
    assert seen == [{"n": 1}]


async def test_queued_handler_of_a_deactivated_emitter_is_skipped_without_jobs(
    database: Database, caplog: pytest.LogCaptureFixture
) -> None:
    """As with jobs (parked "denied"), the emitter is looked up again before the handler runs."""
    from bast._context import Actor

    seen: list[Any] = []

    @on("user.left", queued=True)
    async def record_it(ctx: Context, payload: Any) -> None:
        seen.append(payload)

    async with context(actor=system("t"), org=None):
        user = User(email="leaver@example.com", password_hash="hash-value", name="Leaver", is_active=True)
        await user.save()
    leaver = Actor(type="user", id=str(user.id), roles=frozenset())
    with caplog.at_level(logging.DEBUG, logger="bast.events"):
        async with context(actor=leaver, org=None) as ctx:
            me = await User.find(int(user.id or 0))
            me.is_active = False
            await me.save()
            ctx.emit("user.left", {"secret": "hunter2-payload"})
    assert seen == []
    [record] = [r for r in caplog.records if r.name == "bast.events"]
    assert record.levelno == logging.WARNING
    assert record.getMessage() == "Event handler event.user.left.record_it skipped for 'user.left': Unauthenticated"
    assert "hunter2-payload" not in caplog.text


async def test_queued_handler_of_a_system_emitter_still_runs_without_jobs(
    database: Database, caplog: pytest.LogCaptureFixture
) -> None:
    seen: list[Any] = []

    @on("order.shipped", queued=True)
    async def record_it(ctx: Context, payload: Any) -> None:
        seen.append((ctx.actor, payload))

    with caplog.at_level(logging.WARNING, logger="bast.events"):
        async with context(actor=system("emitter"), org=None) as ctx:
            ctx.emit("order.shipped", {"n": 1})
    assert seen == [(system("emitter"), {"n": 1})]
    assert caplog.records == []


async def test_queued_handler_of_an_agent_emitter_fails_without_jobs(
    database: Database, caplog: pytest.LogCaptureFixture
) -> None:
    """An agent cannot be looked up again (ConfigurationError, as a job parks "failed"): logged at ERROR."""
    from bast._context import Actor

    seen: list[Any] = []

    @on("order.shipped", queued=True)
    async def record_it(ctx: Context, payload: Any) -> None:
        seen.append(payload)

    agent = Actor(type="agent", id="agent-7", roles=frozenset({"support"}))
    with caplog.at_level(logging.DEBUG, logger="bast.events"):
        async with context(actor=agent, org=None) as ctx:
            ctx.emit("order.shipped", {"secret": "hunter2-payload"})
    assert seen == []
    [record] = [r for r in caplog.records if r.name == "bast.events"]
    assert record.levelno == logging.ERROR
    assert record.getMessage() == "Event handler event.order.shipped.record_it failed for 'order.shipped'"
    assert record.exc_info is not None and record.exc_info[0] is ConfigurationError
    assert "hunter2-payload" not in caplog.text


def test_without_jobs_a_queued_handler_s_payload_is_not_capped() -> None:
    # Without the `jobs` feature the handler runs in-process: nothing is queued, so nothing is capped.
    from bast.events import deliveries
    from bast.hooks import get_hooks

    @on("big", queued=True)
    async def h(ctx: Any, payload: Any) -> None: ...

    assert get_hooks().jobs is None
    big = {"label": "x" * 2_000_000}  # over the 1 MiB default
    assert len(deliveries("big", big, system("test"), None)) == 1


async def test_a_built_in_handler_registered_first_runs_before_the_batchs_other_handlers() -> None:
    """`register_builtin(..., first=True)`: run for every event of a dispatch, in event order, before any other
    handler of that dispatch (the realtime re-checks, so a commit's data never reaches the broker ahead of them).
    Every other handler, and observers, keep event order; the first one is not run again with the rest."""
    ran: list[str] = []

    async def early(payload: Any) -> None:
        ran.append(f"first:{payload}")

    @on("test.first.data")
    async def data(payload: Any) -> None:
        ran.append(f"data:{payload}")

    @on("test.first.change")
    async def change(payload: Any) -> None:
        ran.append(f"change:{payload}")

    stop = events.observe(lambda name, payload: ran.append(f"observed:{payload}"))
    events.register_builtin("test.first.change", early, first=True)
    try:
        await dispatch([("test.first.data", 1), ("test.first.change", 2), ("test.first.change", 3)])
    finally:
        stop()
        events._first_handlers.pop("test.first.change")  # pyright: ignore[reportPrivateUsage]
    assert ran == ["first:2", "first:3", "observed:1", "data:1", "observed:2", "change:2", "observed:3", "change:3"]


async def test_a_failing_first_handler_is_logged_and_the_rest_still_run(caplog: pytest.LogCaptureFixture) -> None:
    ran: list[str] = []

    async def broken(payload: Any) -> None:
        raise RuntimeError("broken")

    @on("test.first.other")
    async def other(payload: Any) -> None:
        ran.append(f"other:{payload}")

    events.register_builtin("test.first.broken", broken, first=True)
    try:
        await dispatch([("test.first.other", 1), ("test.first.broken", 2)])
    finally:
        events._first_handlers.pop("test.first.broken")  # pyright: ignore[reportPrivateUsage]
    assert ran == ["other:1"]
    assert "failed for 'test.first.broken'" in caplog.text


async def test_a_failing_handler_is_logged_without_its_message(settings: Any) -> None:
    """LOG_EXCEPTION_MESSAGES is off by default: the class and the raising frame are logged, the message is not."""
    from bast.settings import configure_settings

    configure_settings(settings)

    class HandlerFailed(Exception):
        pass

    address = "ada" + "@example.com"  # built, so the raising source line does not hold it

    async def failing_handler(payload: Any) -> None:
        try:
            raise LookupError(f"row {payload} for {address}")
        except LookupError as exc:
            raise HandlerFailed(f"while handling {payload}") from exc

    on("thing")(failing_handler)
    with log_output() as out:
        await dispatch([("thing", "secret-row-77")])
    out.assert_withheld("secret-row-77", "HandlerFailed", 'in failing_handler')
    assert "ada@example.com" not in out.json.getvalue() + out.text.getvalue()
    assert "LookupError" in out.text.getvalue()  # the cause is there, as its class
