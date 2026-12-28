"""One failure through every way work reaches an app: one event, with what tells it apart and nothing it was given."""

import asyncio
import gc
import logging
import traceback
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any, get_args

import pytest
from pydantic import SecretStr

from bast import Bast
from bast.database import engine as bast_db
from bast.error_reports import ErrorEvent
from bast.error_reports.event import Include
from bast.jobs import run_pending, scheduler
from bast.jobs.schedule import Schedule
from bast.testing import TestClient
from tests.support import mcp as _mcp  # noqa: F401  # pyright: ignore[reportUnusedImport]  # registers the token actions
from tests.support.error_reports import Events, reported, reporting_settings
from tests.testing.conftest import create_tables, drop_tables, test_database_url

SHOP = "tests.error_reports.shop"
SECRET = SecretStr("error-tests-secret-key-at-least-32-bytes-long")

pytestmark = pytest.mark.usefixtures("fresh_process")


@dataclass
class Running:
    """The shop, serving, with a signed-in user who sends a value of theirs in every place a client can."""

    app: Bast
    client: TestClient
    shop: ModuleType
    events: Events
    user_id: str
    monkeypatch: pytest.MonkeyPatch

    def sent(self) -> list[ErrorEvent]:
        return self.events.sent()


@asynccontextmanager
async def running(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **settings: Any) -> AsyncIterator[Running]:
    import importlib

    with reported() as events:
        shop = importlib.import_module(SHOP)
        given: dict[str, Any] = {
            "database_url": test_database_url(tmp_path), "app_key": SECRET, "realtime_broker": "memory",
            "rate_limit_store": "memory", "queue_driver": "memory", **settings,
        }  # fmt: skip
        app = Bast(
            modules=[SHOP], features=shop.FEATURES, settings=reporting_settings(**given), middleware=[shop.BreakOnHeader]
        )
        await create_tables(app.database.engine)
        try:
            async with TestClient(app) as client:
                user = await client.users.create()
                signed_in = await client.as_user(user)._headers()  # pyright: ignore[reportPrivateUsage]
                sending = client.with_headers(
                    {
                        **signed_in,
                        "X-Shop": shop.MARKS["header"],
                        "Cookie": f"tracking={shop.MARKS['cookie']}",
                        "User-Agent": shop.MARKS["agent"],
                    }
                )
                yield Running(app, sending, shop, events, str(user.id), monkeypatch)
        finally:
            await drop_tables(app.database.engine)
            await app.database.engine.dispose()
            bast_db.reset()


def _call(via: Any, action: str = "explode") -> Callable[[Running], Awaitable[None]]:
    async def call(run: Running) -> None:
        answer = await run.client.call(action, {"given": run.shop.MARKS["input"]}, via=via)
        assert answer.error == "internal_error"

    return call


async def _page(run: Running) -> None:
    marks = run.shop.MARKS
    answer = await run.client.browser().get(
        "/explode", params={"given": marks["input"], "q": marks["query"]}, headers={"User-Agent": marks["agent"]}
    )
    assert answer.status == 500


async def _broken_page(run: Running) -> None:
    answer = await run.client.browser().get("/broken", params={"q": run.shop.MARKS["query"]})
    assert answer.status == 500


async def _subscription(run: Running) -> None:
    async with run.client.subscribe("subscription { alertsRaised }") as alerts:
        assert run.shop.MARKS["message"] not in str(await alerts.next(timeout=2))


async def _middleware(run: Running) -> None:
    with pytest.raises(RuntimeError):  # Starlette answers 500 and raises it again, for the server to log
        await run.client.rest.post(
            "/api/explode", json={"given": run.shop.MARKS["input"]}, headers={"X-Break": "1"},
            params={"q": run.shop.MARKS["query"]},
        )  # fmt: skip


async def _event_handler(run: Running) -> None:
    assert (await run.client.call("announce", {"event": "shop.exploded"})).status == 200


async def _queued_handler(run: Running) -> None:
    assert (await run.client.call("announce", {"event": "shop.queued"})).status == 200
    assert await run_pending(queues=["events"]) == 1


async def _job(run: Running) -> None:
    await run.shop.ExplodeInAJob.dispatch(given=run.shop.MARKS["input"])
    assert await run_pending() == 1


async def _scheduler(run: Running) -> None:
    async def refuse(*_: Any, **__: Any) -> None:
        raise RuntimeError(run.shop.MARKS["message"])

    run.monkeypatch.setattr(scheduler, "queue_as", refuse)
    entry = Schedule("tick", run.shop.ExplodeInAJob, cron="* * * * *", inputs={"given": run.shop.MARKS["input"]})
    now = 1_796_000_040.0
    await scheduler.run_due([entry], since=now - 60, until=now)


@dataclass(frozen=True)
class Door:
    fail: Callable[[Running], Awaitable[None]]
    raised_in: str
    """The function that raises, last in the event's frames."""
    door: str | None = None
    action: str | None = None
    actor: str | None = None
    job: str | None = None
    request: bool = True
    """Whether a request was being served."""


HANDLER = "event.shop.queued.explode_later"
DOORS = {
    "rest": Door(_call("rest"), "fail", "rest", "explode", "user"),
    "graphql": Door(_call("graphql"), "fail", "graphql", "explode", "user"),
    "tool": Door(_call("tool"), "fail", "tool", "explode", "user"),
    "websocket": Door(_call("websocket"), "fail", "websocket", "explode", "user", request=False),
    "nested_action": Door(_call("rest", "explode_inside"), "fail", "rest", "explode", "user"),
    "policy": Door(_call("rest", "broken_policy"), "_broken", "rest", "broken_policy", "user"),
    "page_action": Door(_page, "fail", "page", "explode", "anonymous"),
    "page": Door(_broken_page, "broken_page", "page"),
    "subscription": Door(_subscription, "_alerts", "websocket", "graphql.subscribe alertsRaised", "user", request=False),
    "middleware": Door(_middleware, "__call__"),
    "event_handler": Door(_event_handler, "explode_now"),
    "queued_handler": Door(_queued_handler, "fail", "job", HANDLER, "user", job=HANDLER, request=False),
    "job": Door(_job, "fail", "job", "explode_in_a_job", "system", job="explode_in_a_job", request=False),
    "scheduler": Door(_scheduler, "refuse", request=False),
}
EVERYTHING = get_args(Include.__value__)


@pytest.mark.parametrize("name", DOORS)
async def test_one_failure_is_one_event(name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    door = DOORS[name]
    async with running(tmp_path, monkeypatch) as run:
        await door.fail(run)
        [event] = run.sent()
    assert event.type == "RuntimeError" and event.exceptions[0].frames[-1].function == door.raised_in
    assert (event.door, event.action, event.actor_type, event.job) == (door.door, door.action, door.actor, door.job)
    assert (event.request_id is not None) == door.request


@pytest.mark.parametrize("name", DOORS)
@pytest.mark.parametrize("include", [(), EVERYTHING], ids=["defaults", "everything"])
async def test_no_value_reaches_an_event(
    name: str, include: tuple[str, ...], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with running(tmp_path, monkeypatch, error_reports_include=list(include)) as run:
        await DOORS[name].fail(run)
        [event] = run.sent()
        found = {mark for mark, value in run.shop.MARKS.items() if value in repr(event)}
    assert found <= ({"message", "sql"} if include else set())
    assert "127.0.0.1" not in repr(event) and "@" not in repr(event).replace("<", "")
    assert event.actor_id in ({None, run.user_id, "dispatch"} if include else {None})


async def test_what_is_asked_for_is_in_the_event(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with running(tmp_path, monkeypatch, error_reports_include=list(EVERYTHING)) as run:
        await DOORS["rest"].fail(run)
        [event] = run.sent()
        marks = run.shop.MARKS
    assert event.actor_id == run.user_id and event.message == "Unhandled error in action explode"
    assert marks["message"] in str(event.exceptions[0].message)
    assert event.exceptions[0].frames[-1].source == "raise error from exc" and event.server_name


@pytest.mark.parametrize("include", [(), ("log_arguments",)])
async def test_an_apps_own_log_call_hides_its_argument(
    include: tuple[str, ...], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = {"error_reports_include": list(include), "error_reports_loggers": ["errorshop"]}
    async with running(tmp_path, monkeypatch, **settings) as run:
        assert (await run.client.call("log_an_error", {"given": run.shop.MARKS["input"]})).status == 200
        [event] = run.sent()
        argument = run.shop.MARKS["argument"]
    assert (event.action, event.door) == ("log_an_error", "rest")
    assert event.message == f"The {argument if include else '%s'} could not be read"
    assert run.shop.MARKS["input"] not in repr(event)


def _as_granian_logs(error: BaseException) -> None:
    """Granian logs an error that left the app from Rust: the traceback is in the text, and no exception is given."""
    text = "".join(traceback.format_exception(error))
    logging.getLogger("_granian.utils").error(f"Application callable raised an exception\n{text}")


def _as_uvicorn_logs(error: BaseException) -> None:
    logging.getLogger("uvicorn.error").error("Exception in ASGI application\n", exc_info=error)


@pytest.mark.parametrize("server_logs", [_as_granian_logs, _as_uvicorn_logs])
async def test_a_middleware_error_logged_again_by_the_server_is_one_event(
    server_logs: Callable[[BaseException], None], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with running(tmp_path, monkeypatch) as run:
        with pytest.raises(RuntimeError) as caught:
            await run.client.rest.get("/health", headers={"X-Break": "1"})
        server_logs(caught.value)
        assert [event.logger for event in run.sent()] == ["bast.rest"]


@pytest.mark.parametrize("server_logs", [_as_granian_logs, _as_uvicorn_logs])
async def test_a_middleware_error_on_a_websocket_is_one_event(
    server_logs: Callable[[BaseException], None], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the server logs this one: Starlette's own error handling is for HTTP."""

    async def nothing(*_: object) -> Any:
        raise AssertionError("the app neither reads nor answers")

    async with running(tmp_path, monkeypatch) as run:
        scope = {"type": "websocket", "path": "/realtime", "headers": [(b"x-break", b"1")], "subprotocols": []}
        with pytest.raises(RuntimeError) as caught:
            await run.app(scope, nothing, nothing)
        server_logs(caught.value)
        [event] = run.sent()
    assert (event.logger, event.type, event.message) == ("bast", "RuntimeError", "An error left the app")
    assert event.exceptions[0].frames[-1].function == "__call__"
    assert run.shop.MARKS["message"] not in repr(event)


async def test_an_error_in_a_task_nobody_awaits_is_one_event(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with running(tmp_path, monkeypatch) as run:

        async def lost() -> None:
            raise RuntimeError(run.shop.MARKS["message"])

        task = asyncio.create_task(lost())
        await asyncio.sleep(0.01)
        del task
        gc.collect()
        [event] = run.sent()
    assert (event.logger, event.type) == ("asyncio", "RuntimeError")
    assert run.shop.MARKS["message"] not in repr(event)


async def test_a_clients_mistake_is_no_event(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with running(tmp_path, monkeypatch) as run:
        rest = run.client.rest
        json_type = {"Content-Type": "application/json"}
        answers = [
            await rest.post("/api/explode", content=b"{", headers=json_type),
            await rest.post("/api/explode", json={"given": ["x"]}),
            await rest.get("/api/nothing-here"),
            await rest.post("/api/log-an-error", json={"given": "x"}, headers={"Authorization": "Bearer wrong"}),
            await rest.post("/graphql", json={"query": "{ nothing }"}),
        ]
        assert [answer.status_code for answer in answers] == [422, 422, 404, 401, 200]
        assert run.sent() == []
