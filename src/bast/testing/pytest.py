"""An opt-in pytest plugin: your app, a client onto it and the fakes, each test on clean tables.

Load it from your top-level `conftest.py` (it is not a `pytest11` entry point, so nothing changes for
a project that does not ask for it):

    pytest_plugins = ["bast.testing.pytest"]

and say where your app is built, in `pytest.ini` / `pyproject.toml` (default `app:create_app`):

    bast_app_factory = myshop.app:create_app

The factory takes the settings and answers the app: `def create_app(settings=None) -> Bast`.

Fixtures: `bast_settings`, `bast_app`, `client`, `mail`, `jobs`, `storage`, `bast_cache` and `events`, and the
overridable `bast_app_factory` (a string). Needs pytest-asyncio (the `testing` extra); set
`asyncio_mode = auto` in your pytest configuration, or mark the tests yourself.

Which database: `BAST_TEST_DATABASE_URL`, then `TEST_DATABASE_URL`, else SQLite under `tmp_path`.
SQLite gets its tables for each test. A server database gets them once per session and is emptied after
each test; it must have `test` in its name (see `bast.testing.database.check_safe_to_empty`). On a
server database use one app shape per session: the tables are created once per URL, and dropped at
the session's end from the model registry as last configured. Under pytest-xdist (`-n`) each worker
gets its own database, `<name>_gw0`, `<name>_gw1`, ... (created when missing).

`bast_settings` never reads `.env` and queue, mail, cache and storage are in memory or under `tmp_path`.
With the `cache` feature every store of `config/cache.py` is a memory store, new for each test, so each test
starts on an empty cache; the default store is `memory` (set `cache_store` in an overridden `bast_settings`
to make one of your stores the default). The
factory must build the app with the settings it is given: one that ignores them would fall back to the
environment and `.env`, so the plugin refuses it (a pytest.UsageError) before it writes anything. A
SQLite file passes the guard only under pytest's temporary directory or with `test` in its name.
"""

import importlib
import os
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import pytest
import pytest_asyncio
from pydantic import SecretStr

from bast.app import Bast
from bast.settings import Settings
from bast.testing.asserts import CapturedEvents, captured_events
from bast.testing.client import TestClient
from bast.testing.database import (
    URL_VARIABLES,
    check_safe_to_empty,
    create_tables,
    drop_tables,
    empty_tables,
    test_database_url,
    worker_database_url,
)
from bast.testing.factories import reset_all_sequences
from bast.testing.fakes import JobsFake, MailFake, StorageFake, test_storage_config

if TYPE_CHECKING:
    from bast.cache.runtime import CacheRuntime

__all__ = ["pytest_addoption"]

DEFAULT_FACTORY = "app:create_app"
TESTING_APP_KEY = "bast-testing-key-at-least-32-bytes-long!"


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addini(
        "bast_app_factory",
        "where the app is built, as `module:function` (the function takes the settings)",
        default=DEFAULT_FACTORY,
    )


def _import_factory(path: str) -> Callable[[Settings], Bast]:
    module_name, _, attribute = path.partition(":")
    if not module_name or not attribute:
        raise pytest.UsageError(f"bast_app_factory must be `module:function`, got {path!r}")
    try:
        module = importlib.import_module(module_name)
    except ModuleNotFoundError as exc:
        if exc.name is None or not (module_name == exc.name or module_name.startswith(f"{exc.name}.")):
            raise
        raise pytest.UsageError(
            f"bast_app_factory {path!r}: no module named {module_name!r}. Set bast_app_factory in your pytest "
            f"configuration to where your app is built (default {DEFAULT_FACTORY!r})."
        ) from exc
    factory = getattr(module, attribute, None)
    if not callable(factory):
        raise pytest.UsageError(f"bast_app_factory {path!r}: {module_name!r} has no function {attribute!r}")
    return cast("Callable[[Settings], Bast]", factory)


@pytest.fixture(autouse=True)
def _bast_clean_environment(monkeypatch: pytest.MonkeyPatch) -> None:  # pyright: ignore[reportUnusedFunction]
    """`DEBUG` and `GRAPHQL_IDE` in a developer's shell would turn the GraphiQL playground on."""
    for name in ("DEBUG", "GRAPHQL_IDE"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def _bast_reset_factory_sequences() -> None:  # pyright: ignore[reportUnusedFunction]
    reset_all_sequences()


@pytest.fixture
def bast_app_factory(request: pytest.FixtureRequest) -> str:
    """Where the app is built, `module:function`: the `bast_app_factory` ini option; override to change it."""
    return str(request.config.getini("bast_app_factory"))


def _backend_name(url: str) -> str:
    """`url`'s backend; RuntimeError without the URL (it may hold a password) when it cannot be read."""
    from sqlalchemy.engine import make_url
    from sqlalchemy.exc import ArgumentError

    name: str | None = None
    try:
        name = make_url(url).get_backend_name()
    except (ArgumentError, ValueError):
        pass
    if name is None:  # raised outside the `except`, so the exception has no __context__ (the URL text)
        raise RuntimeError("The test database URL could not be read (not shown: it may hold a password).")
    return name


def _worker_server_url(url: str | None, worker: str) -> str | None:
    """Under xdist, `url`'s own database for `worker` when `url` names a server database; None when the
    test database needs no splitting (no worker, no URL, or SQLite, which is per test already).

    The guard runs on `url` first, so no database is created on a server the tests may not touch."""
    if not url or not worker:
        return None
    if _backend_name(url) == "sqlite":
        return None
    check_safe_to_empty(url)
    return worker_database_url(url, worker)


@pytest.fixture(scope="session")
def _bast_worker_url() -> str | None:  # pyright: ignore[reportUnusedFunction]
    """This xdist worker's own server database URL (created when missing), else None."""
    url = next((value for name in URL_VARIABLES if (value := os.environ.get(name))), None)
    return _worker_server_url(url, os.environ.get("PYTEST_XDIST_WORKER", ""))


@pytest.fixture
def bast_settings(tmp_path: Path, _bast_worker_url: str | None) -> Settings:
    """The settings the app is built with: the test database, memory queue, mail and realtime broker, files
    under `tmp_path`. `.env` is not read."""
    return Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        database_url=_bast_worker_url or test_database_url(tmp_path),
        app_key=SecretStr(TESTING_APP_KEY),
        queue_driver="memory",
        mail_mailer="memory",
        realtime_broker="memory",
        cache_store="memory",
        storage_root=str(tmp_path / "storage"),
        app_url="http://test",
        app_env="test",  # the sign-in protections check is for deployed apps (`bast.auth.protections`)
    )


@pytest.fixture(scope="session")
def _bast_server_tables() -> Iterator[set[str]]:  # pyright: ignore[reportUnusedFunction]
    """The server databases whose tables this session created (by URL); they are dropped at its end."""
    created: set[str] = set()
    yield created
    if created:
        import asyncio

        asyncio.run(_drop_all(sorted(created)))


async def _drop_all(urls: list[str]) -> None:
    from bast.database.engine import create_engine

    for url in urls:
        engine = create_engine(url)
        try:
            await drop_tables(engine)  # server databases only: the guard needs no allowed root
        finally:
            await engine.dispose()


@pytest_asyncio.fixture
async def bast_app(
    bast_settings: Settings,
    bast_app_factory: str,
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    _bast_server_tables: set[str],  # pyright: ignore[reportUnusedParameter]
) -> AsyncIterator[Bast]:
    """The app, built by the factory with `bast_settings`, on clean tables (see the module docstring)."""
    from bast import config
    from bast.database import engine as bast_db
    from bast.database.engine import connection_url

    url = bast_settings.database_url
    assert url is not None
    factory = _import_factory(bast_app_factory)

    real_load: Callable[..., dict[str, dict[str, Any]] | None] = config.load_storage_config

    def load_storage_config(*args: Any, **kwargs: Any) -> dict[str, dict[str, Any]]:
        return test_storage_config(tmp_path, real_load(*args, **kwargs))

    real_cache_load: Callable[..., dict[str, dict[str, Any]] | None] = config.load_cache_config

    def load_cache_config(*args: Any, **kwargs: Any) -> dict[str, dict[str, Any]] | None:
        stores = real_cache_load(*args, **kwargs)
        if stores is None:
            return None
        return {name: {"driver": "memory"} for name in (*stores, "memory")}  # no Redis, nothing shared between tests

    monkeypatch.setattr(config, "load_storage_config", load_storage_config)
    monkeypatch.setattr(config, "load_cache_config", load_cache_config)
    app = factory(bast_settings)
    if "database" not in app.features:
        yield app  # no database: nothing to create, empty or dispose
        await _clear_cache()
        return
    engine = app.database.engine
    if engine.url != connection_url(url):
        raise pytest.UsageError(
            "your bast_app_factory did not use the settings it was given: the app's database is not the test "
            "database the plugin chose (it probably built Bast without settings=, so it fell back to the "
            "environment and .env). Build the app with the `settings` argument, "
            "`Bast(..., settings=settings)`. Nothing was written."
        )
    base_temp = tmp_path_factory.getbasetemp()
    check_safe_to_empty(engine.url.render_as_string(hide_password=False), allowed_root=base_temp)
    on_server = engine.dialect.name != "sqlite"
    try:
        if not on_server:
            await create_tables(engine)
        elif url not in _bast_server_tables:
            _bast_server_tables.add(url)  # before creating: a partial create is dropped too
            await create_tables(engine)
        yield app
    finally:
        try:
            if on_server:
                await empty_tables(engine, allowed_root=base_temp)
            else:
                await drop_tables(engine, allowed_root=base_temp)
        finally:
            await engine.dispose()
            bast_db.reset()
            await _clear_cache()


async def _clear_cache() -> None:
    """Empty the app's cache after a test. Belt and braces: each test's app builds new memory stores anyway, so a
    cache whose hooks were already reset (nothing to clear) is fine."""
    from bast.hooks import get_hooks

    runtime = get_hooks().cache
    if runtime is not None:
        await runtime.clear_all()


@pytest_asyncio.fixture
async def client(bast_app: Bast) -> AsyncIterator[TestClient]:
    """A running `TestClient` onto the app."""
    async with TestClient(bast_app) as running:
        yield running


@pytest.fixture
def mail(bast_app: Bast) -> MailFake:
    return MailFake.for_app(bast_app)


@pytest.fixture
def jobs(bast_app: Bast) -> JobsFake:
    return JobsFake.for_app(bast_app)


@pytest.fixture
def storage(bast_app: Bast) -> StorageFake:
    return StorageFake.for_app(bast_app)


@pytest.fixture
def bast_cache(bast_app: Bast) -> "CacheRuntime":
    """The app's cache (its stores, all in memory), empty at the start of the test. Use `bast.cache.cache`
    to read and write it as the app does; this is for looking inside, e.g. `bast_cache.stores`."""
    from bast.hooks import get_hooks

    runtime = get_hooks().cache
    if runtime is None:
        raise pytest.UsageError("bast_cache needs the 'cache' feature in the app")
    return runtime


@pytest.fixture
def events() -> Iterator[CapturedEvents]:
    """The events the test dispatches, recorded."""
    with captured_events() as captured:
        yield captured
