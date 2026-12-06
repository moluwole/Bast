import logging
from typing import Any

import pytest
from sqlalchemy import text

from bast import events, on
from bast._context import context, system
from bast.database import Database
from bast.errors import ConfigurationError
from bast.events import dispatch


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
