"""What an exception carries to the log call: the context it failed in, and `logged()`."""

import asyncio
import gc
import json
import logging
import logging.handlers
import pickle
import weakref
from collections.abc import Iterator
from typing import Any

import httpx
import pytest

from bast import Action, Actor, Bast, Context, InvalidInput, context, policy, system
from bast._context import origin_of
from bast.errors import LoggedError, caused_by, logged
from bast.logging import JsonFormatter
from bast.settings import Settings
from tests.support.error_reports import Events, reported, reporting_app

pytestmark = pytest.mark.usefixtures("fresh_process")  # only Bast's own models, as in an app of its own

MARK = "s3cret-mark"
SEED = {"action": "seed", "via": "internal", "actor_type": "system", "actor_id": "seed"}


@pytest.fixture
def reporting() -> Iterator[Events]:
    """An app whose errors are reported."""
    with reported() as events:
        reporting_app()
        yield events


async def failing(exc: BaseException, label: str = "seed") -> BaseException:
    try:
        async with context(actor=system("seed"), org=None, label=label):
            raise exc
    except BaseException as caught:  # noqa: BLE001
        return caught


async def test_an_exception_remembers_the_context_it_left(reporting: Events) -> None:
    assert origin_of(await failing(ValueError())) == SEED


async def test_the_innermost_context_wins(reporting: Events) -> None:
    exc = ValueError()
    try:
        async with context(actor=system("outer"), org=None, label="outer"):
            await _reraise(await failing(exc))
    except ValueError:
        pass
    assert origin_of(exc) == SEED


async def _reraise(exc: BaseException) -> None:
    raise exc


async def test_an_error_raised_from_another_finds_its_origin(reporting: Events) -> None:
    first = await failing(ValueError())
    for cut in (False, True):
        try:
            try:
                raise first
            except ValueError as caught:
                raise RuntimeError from (None if cut else caught)
        except RuntimeError as exc:
            assert origin_of(exc) == SEED


async def test_a_time_limit_around_the_context_finds_the_origin(reporting: Events) -> None:
    with pytest.raises(TimeoutError) as caught:
        async with asyncio.timeout(0.01):
            async with context(actor=system("seed"), org=None, label="seed"):
                await asyncio.sleep(5)
    assert origin_of(caught.value) == SEED


async def test_nothing_is_kept_while_the_context_is_open(reporting: Events) -> None:
    exc = ValueError()
    async with context(actor=system("seed"), org=None, label="seed"):
        try:
            raise exc
        except ValueError:
            assert vars(exc) == {} and origin_of(exc) == {}
    assert vars(exc) == {}  # handled inside: it never left the context


async def test_nothing_is_kept_without_reporting() -> None:
    exc = await failing(ValueError())
    assert origin_of(exc) == {} and vars(exc) == {}


async def test_what_is_kept_is_plain_values_and_not_the_context(reporting: Events) -> None:
    exc = ValueError()
    seen: list[Any] = []
    try:
        async with context(actor=Actor(type="user", id=7), org=None, label="seed") as ctx:
            seen.append(weakref.ref(ctx))
            raise exc
    except ValueError:
        pass
    exc.__traceback__ = None  # Python's own reference to the frames, which hold the context
    del ctx
    gc.collect()
    assert seen[0]() is None
    assert origin_of(exc) == {"action": "seed", "via": "internal", "actor_type": "user", "actor_id": 7}
    assert {type(value) for value in origin_of(exc).values()} <= {str, int}


async def test_a_class_that_refuses_attributes_remembers_too(reporting: Events) -> None:
    class Closed(Exception):
        def __setattr__(self, name: str, value: object) -> None:
            raise AttributeError(name)

    assert origin_of(await failing(Closed())) == SEED


async def test_a_loop_of_causes_ends() -> None:
    a, b = ValueError(), KeyError()
    a.__cause__, b.__cause__ = b, a
    assert origin_of(a) == {}


async def test_the_context_cannot_reach_a_clients_response(policy_registry: None) -> None:
    @policy("origin.any")
    def anyone(actor: Actor, record: Any = None) -> bool:
        return True

    class OriginDeclared(Action):
        """Raises a declared error."""

        name = "origin_declared"
        policy = "origin.any"

        async def handle(self, ctx: Context) -> int:
            raise InvalidInput("Nothing left")

    class OriginBroken(Action):
        """Raises an unexpected error."""

        name = "origin_broken"
        policy = "origin.any"

        async def handle(self, ctx: Context) -> int:
            raise RuntimeError(MARK)

    async def answers(app: Bast) -> list[str]:
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            graphql = {"query": "mutation { originBroken }"}
            found = [
                await client.post("/api/origin-declared", json={}),
                await client.post("/api/origin-broken", json={}),
                await client.post("/graphql", json=graphql),
            ]
            return [f"{answer.status_code} {sorted(answer.headers)} {answer.text}" for answer in found]

    without = await answers(Bast(features=[], settings=Settings()))
    with reported() as events:
        with_reporting = await answers(reporting_app())
        assert [(e.door, e.action) for e in events.sent()] == [("rest", "origin_broken"), ("graphql", "origin_broken")]
    assert with_reporting == without
    assert "Nothing left" in without[0] and "internal_error" in without[1]
    assert "anonymous" not in "".join(with_reporting) and "__bast" not in "".join(with_reporting)


def test_logged_shows_only_the_class() -> None:
    value = logged(ValueError(MARK), job="orders.sync")["bast_error"]
    assert isinstance(value, LoggedError)
    assert (f"{value}", repr(value), json.dumps({"x": value}, default=str)) == ("ValueError", "ValueError", '{"x": "ValueError"}')
    assert (value.type, value.report, value.facts) == ("ValueError", True, {"job": "orders.sync"})


def test_logged_takes_a_name_where_there_is_no_exception() -> None:
    value = logged("AttemptsExhausted", report=False)["bast_error"]
    assert (value.error, value.type, str(value), value.report) == (None, "AttemptsExhausted", "AttemptsExhausted", False)


def test_json_log_lines_do_not_change() -> None:
    def line(**extra: Any) -> str:
        record = logging.makeLogRecord({"name": "bast.jobs", "levelno": 40, "msg": "x", "created": 1.0, **extra})
        return JsonFormatter().format(record)

    assert line(**logged(ValueError(MARK))) == line()


class _Unpicklable(Exception):
    def __reduce__(self) -> Any:
        raise TypeError("cannot be pickled")


@pytest.mark.parametrize("error", [ValueError("s3cret-mark"), _Unpicklable("s3cret-mark")])
def test_a_record_sent_to_another_process_holds_only_the_class(error: BaseException) -> None:
    """`SocketHandler` pickles with protocol 1, a `multiprocessing` queue with the default one."""
    record = logging.makeLogRecord({"name": "bast.auth", "levelno": 40, "msg": "x %s", "args": ("a",), **logged(error)})
    sent = [logging.handlers.SocketHandler("localhost", 1).makePickle(record)[4:]]
    sent += [pickle.dumps(record, protocol) for protocol in range(1, pickle.HIGHEST_PROTOCOL + 1)]
    for data in sent:
        assert b"s3cret-mark" not in data
        got = pickle.loads(data)
        assert (got if isinstance(got, dict) else vars(got))["bast_error"] == type(error).__name__


async def test_an_exception_raised_again_names_its_new_context(reporting: Events) -> None:
    """An app may keep one exception and raise it for ever."""
    kept = ValueError()
    async with context(actor=system("outer"), org=None, label="outer"):
        for label in ("first", "second"):
            await failing(kept, label)
            assert origin_of(kept)["action"] == label
    await failing(kept, "third")
    assert origin_of(kept)["action"] == "third"


async def test_the_innermost_context_wins_through_several(reporting: Events) -> None:
    exc = ValueError()
    with pytest.raises(ValueError):
        async with context(actor=system("a"), org=None, label="a"):
            async with context(actor=system("b"), org=None, label="b"):
                async with context(actor=system("c"), org=None, label="c"):
                    raise exc
    assert origin_of(exc)["action"] == "c"


async def test_a_cause_kept_for_reporting_holds_no_exception(reporting: Events) -> None:
    """Bast raises its own error so that the cause, whose text can quote a prompt, goes no further."""

    class Cause(Exception): ...

    async def fails() -> BaseException:
        held = Cause(MARK)
        gone.append(weakref.ref(held))
        try:
            raise held
        except Cause as exc:
            return caused_by(ValueError(), exc)

    gone: list[weakref.ref[Cause]] = []
    error = await fails()
    gc.collect()
    assert gone[0]() is None and MARK not in repr(vars(error))


def test_no_cause_is_kept_without_reporting() -> None:
    assert vars(caused_by(ValueError(), KeyError())) == {}
