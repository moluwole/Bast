"""End-to-end fixtures: the reference shop app (examples/shop), served over both doors.

The shared test domain (tests/support, ruling R7) declares models, actions and policies with the
same names as the shop (`Customer`, `Order`, `approve_order`, `orders.approve`, ...), and every
registry is process-wide. So this package imports the shop once, in registries of its own: the
package fixture sets the non-framework registrations aside, imports the shop, and restores
everything when the package's tests are done. The per-test registry snapshots (tests/conftest.py)
then restore to the shop's state after each test.
"""

import asyncio
import os
import re
import sys
from collections.abc import AsyncGenerator, AsyncIterator, Iterator, Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from pydantic import SecretStr

from bast import Bast, Settings, actions, events, policies
from bast.database import engine as bast_db
from bast import settings as bast_settings
from bast.hooks import get_hooks
from bast.mcp import PATH
from bast.mail.transports.memory import MemoryTransport
from bast.models import registry as models_registry
from bast.models.base import Model
from tests.e2e.doors import Door, Via, tool_headers

SECRET = SecretStr("e2e-tests-secret-key-at-least-32-bytes-long")
SHOP_PACKAGE = "examples.shop"


def _is_framework(module: str) -> bool:
    return module == "bast" or module.startswith("bast.")


def _framework_model(model: type[Model]) -> bool:
    return _is_framework(model.__module__)


def _framework_action(spec: actions.ActionSpec) -> bool:
    crud_model: type[Model] | None = getattr(spec.action_cls, "__bast_crud_model__", None)
    owner = crud_model.__module__ if crud_model is not None else spec.action_cls.__module__
    return _is_framework(owner)


def _forget_shop_modules() -> None:
    for name in [name for name in sys.modules if name == SHOP_PACKAGE or name.startswith(f"{SHOP_PACKAGE}.")]:
        del sys.modules[name]


@pytest.fixture(scope="package", autouse=True)
def shop() -> Iterator[ModuleType]:
    """`examples.shop.app`, imported in registries holding only Bast's own registrations and the shop's."""
    with (
        models_registry._registry_snapshot(keep=_framework_model),  # pyright: ignore[reportPrivateUsage]
        actions._registry_snapshot(),  # pyright: ignore[reportPrivateUsage]
        policies._registry_snapshot(),  # pyright: ignore[reportPrivateUsage]
        events._registry_snapshot(),  # pyright: ignore[reportPrivateUsage]
    ):
        for name, spec in list(actions.registry.items()):
            if not _framework_action(spec):
                del actions.registry[name]
        for name in list(policies._policies):  # pyright: ignore[reportPrivateUsage]
            if name not in policies._BUILTINS:  # pyright: ignore[reportPrivateUsage]
                del policies._policies[name]  # pyright: ignore[reportPrivateUsage]
        policies._scopes.clear()  # pyright: ignore[reportPrivateUsage]
        events._handlers.clear()  # pyright: ignore[reportPrivateUsage]
        for event, handlers in events._builtin_handlers.items():  # pyright: ignore[reportPrivateUsage]
            events._handlers[event] = list(handlers)  # pyright: ignore[reportPrivateUsage]

        # Importing the app module builds its module-level `app` from the settings: give it some.
        saved_settings = bast_settings._settings  # pyright: ignore[reportPrivateUsage]
        bast_settings.configure_settings(Settings(database_url="sqlite+aiosqlite://", app_key=SECRET, queue_driver="memory", mail_mailer="memory"))
        _forget_shop_modules()
        try:
            import examples.shop.app as shop_app

            yield shop_app
        finally:
            _forget_shop_modules()
            bast_settings._settings = saved_settings  # pyright: ignore[reportPrivateUsage]
            bast_db.reset()


@pytest.fixture
async def app(shop: ModuleType, tmp_path: Path) -> AsyncIterator[Bast]:
    """A fresh shop app (built by its `create_app` factory) on a fresh database file."""
    url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/shop.db"
    built: Bast = shop.create_app(
        Settings(
            database_url=url,
            app_key=SECRET,
            queue_driver="memory",
            mail_mailer="memory",
            storage_root=str(tmp_path / "storage"),
        )
    )
    engine = built.database.engine
    try:
        async with engine.begin() as conn:
            await conn.run_sync(models_registry.metadata.create_all)
        yield built
    finally:
        async with engine.begin() as conn:
            await conn.run_sync(models_registry.metadata.drop_all)
        await engine.dispose()
        bast_db.reset()


@pytest.fixture
def outbox(app: Bast) -> MemoryTransport:
    """Mail sent by the app (invitation tokens are read from `outbox.sent`): the memory mailer of the shop."""
    mailers = get_hooks().mail
    assert mailers is not None
    transport = mailers.get().transport
    assert isinstance(transport, MemoryTransport)
    return transport


@pytest.fixture
async def client(app: Bast) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://shop.test") as c:
        yield c


@asynccontextmanager
async def _running(app: Bast) -> AsyncGenerator[None]:
    """`app`'s lifespan, as an ASGI server runs it (the tool door needs it), started in a task of its own."""
    inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    sent: list[dict[str, Any]] = []
    started = asyncio.Event()

    async def receive() -> dict[str, Any]:
        return await inbox.get()

    async def send(message: Mapping[str, Any]) -> None:
        sent.append(dict(message))
        if message["type"].startswith("lifespan.startup."):
            started.set()

    task = asyncio.create_task(app({"type": "lifespan", "asgi": {"version": "3.0"}, "state": {}}, receive, send))
    await inbox.put({"type": "lifespan.startup"})
    await asyncio.wait_for(started.wait(), timeout=10)
    assert sent[-1]["type"] == "lifespan.startup.complete", sent
    try:
        yield
    finally:
        await inbox.put({"type": "lifespan.shutdown"})
        await asyncio.wait_for(task, timeout=10)


@pytest.fixture(params=["rest", "graphql", "tool"])
async def door(request: pytest.FixtureRequest, app: Bast, client: httpx.AsyncClient) -> AsyncIterator[Door]:
    """The shop through one door; the tool door holds one MCP client for the test (its other ops use REST)."""
    via: Via = request.param
    if via != "tool":
        yield Door(client, via)
        return
    # The SDK client's task group must be entered and left in one task, which pytest-asyncio's setup
    # and teardown are not: one task of ours owns the lifespan and the client for the whole test.
    ready: asyncio.Future[Door] = asyncio.get_running_loop().create_future()
    done = asyncio.Event()

    async def hold() -> None:
        try:
            async with (
                _running(app),
                httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://shop.test", event_hooks={"request": [tool_headers]}) as http,
                Client(streamable_http_client(f"http://shop.test{PATH}", http_client=http)) as tools,
            ):
                ready.set_result(Door(client, via, tools))
                await done.wait()
        except BaseException as exc:
            if not ready.done():
                ready.set_exception(exc)
            raise

    holder = asyncio.create_task(hold())
    try:
        yield await ready
    finally:
        done.set()
        await holder


def token_in(body: str) -> str:
    """The token quoted in an invitation email."""
    found = re.search(r"token: (\S+)", body)
    assert found is not None, body
    return found.group(1)
