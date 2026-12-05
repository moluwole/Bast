"""An opt-in pytest plugin: your app, a client onto it and the fakes, each test on clean tables.

Load it from your top-level `conftest.py` (it is not a `pytest11` entry point, so nothing changes for
a project that does not ask for it):

    pytest_plugins = ["bast.testing.pytest"]

and say where your app is built, in `pytest.ini` / `pyproject.toml` (default `app:create_app`):

    bast_app_factory = myshop.app:create_app

The factory takes the settings and answers the app: `def create_app(settings=None) -> Bast`.

Fixtures: `bast_settings`, `bast_app`, `client`, `mail`, `jobs`, `storage` and `events`, and the
overridable `bast_app_factory` (a string). Needs pytest-asyncio (the `testing` extra); set
`asyncio_mode = auto` in your pytest configuration, or mark the tests yourself.

Which database: `BAST_TEST_DATABASE_URL`, then `TEST_DATABASE_URL`, else SQLite under `tmp_path`.
SQLite gets its tables for each test. A server database gets them once per session and is emptied after
each test; it must have `test` in its name (see `bast.testing.database.check_safe_to_empty`). On a
server database use one app shape per session: the tables are created once per URL, and dropped at
the session's end from the model registry as last configured.
The tests never read `.env`, queue to memory, send mail to memory and store files under `tmp_path`.
"""

import importlib
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
from typing import Any, cast

import pytest
import pytest_asyncio
from pydantic import SecretStr

from bast.app import Bast
from bast.settings import Settings
from bast.testing.asserts import CapturedEvents, captured_events
from bast.testing.client import TestClient
from bast.testing.database import (
    check_safe_to_empty,
    create_tables,
    drop_tables,
    empty_tables,
    test_database_url,
)
from bast.testing.factories import reset_all_sequences
from bast.testing.fakes import JobsFake, MailFake, StorageFake, test_storage_config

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


@pytest.fixture
def bast_settings(tmp_path: Path) -> Settings:
    """The settings the app is built with: the test database, memory queue and mail, files under
    `tmp_path`. `.env` is not read."""
    return Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        database_url=test_database_url(tmp_path),
        app_key=SecretStr(TESTING_APP_KEY),
        queue_driver="memory",
        mail_mailer="memory",
        storage_root=str(tmp_path / "storage"),
        app_url="http://test",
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
            await drop_tables(engine)
        finally:
            await engine.dispose()


@pytest_asyncio.fixture
async def bast_app(
    bast_settings: Settings,
    bast_app_factory: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _bast_server_tables: set[str],  # pyright: ignore[reportUnusedParameter]
) -> AsyncIterator[Bast]:
    """The app, built by the factory with `bast_settings`, on clean tables (see the module docstring)."""
    from bast import config
    from bast.database import engine as bast_db

    url = bast_settings.database_url
    assert url is not None
    factory = _import_factory(bast_app_factory)

    real_load: Callable[..., dict[str, dict[str, Any]] | None] = config.load_storage_config

    def load_storage_config(*args: Any, **kwargs: Any) -> dict[str, dict[str, Any]]:
        return test_storage_config(tmp_path, real_load(*args, **kwargs))

    monkeypatch.setattr(config, "load_storage_config", load_storage_config)
    app = factory(bast_settings)
    if "database" not in app.features:
        yield app  # no database: nothing to create, empty or dispose
        return
    check_safe_to_empty(url)
    engine = app.database.engine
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
                await empty_tables(engine)
            else:
                await drop_tables(engine)
        finally:
            await engine.dispose()
            bast_db.reset()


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
def events() -> Iterator[CapturedEvents]:
    """The events the test dispatches, recorded."""
    with captured_events() as captured:
        yield captured
