import gc
import os
import sys
from collections.abc import AsyncIterator, Iterator
from importlib import import_module
from pathlib import Path
from types import ModuleType
from typing import Any, Final, cast

import pytest
from pydantic import SecretStr
from sqlalchemy import event
from sqlalchemy.pool import Pool

from bast import settings as bast_settings
from bast import actions, events, hooks, policies, subscriptions
from bast.realtime import channels
from bast import audit as _audit  # noqa: F401  # registers the built-in models and actions before any snapshot
from bast import auth as _auth  # noqa: F401
from bast import notifications as _notifications  # noqa: F401
from bast import organizations as _organizations  # noqa: F401
from bast.views import signin as _signin  # noqa: F401  # the cookie sign-in's internal actions and session model
from bast.app import Bast
from bast.database import engine as bast_db
from bast.models import registry
from bast.models.base import Model
from bast.modules import install_modules
from bast.testing.database import worker_database_url

from tests.support.selection import is_serial, parse_shard, shard_of

APP_PACKAGES: Final = ("tests.apps.", "bench.ladder.bast_rungs.")
"""The modules `fresh_process` evicts: the test apps' and the benchmark ladder's Bast modules."""

PROJECT_PACKAGES: Final = ("tests.", "bench.", "examples.")
"""The repository's own non-framework modules: the only ones besides Bast's that declare models, actions,
policies or event handlers at import. `fresh_process` evicts every one of them first imported inside it."""

jobs_runtime: Any = import_module("bast.jobs.runtime")  # `bast.jobs.runtime` the attribute is the function

LOCK_TIMEOUT_MS: Final = 10_000
"""How long a statement may wait on a lock in the test suite on Postgres and SQL Server, which wait forever by default."""


def _bounded_lock_waits(dbapi_connection: Any, connection_record: Any) -> None:
    """Every new Postgres or SQL Server connection waits at most LOCK_TIMEOUT_MS for a lock.

    Both wait forever by default, so a request that blocked on a lock (its own, say) hung the job silently;
    with this the test that does it fails, named (SQL Server: error 1222; Postgres: lock_timeout).
    MySQL and MariaDB time lock waits out on their own (`innodb_lock_wait_timeout`, 50 s by default);
    SQLite has no row locks. Test-only, for every engine in the process: an app sets `DATABASE_LOCK_TIMEOUT`."""
    driver = type(dbapi_connection).__module__.lower()
    if "odbc" in driver:
        statement = f"SET LOCK_TIMEOUT {LOCK_TIMEOUT_MS}"
    elif "asyncpg" in driver:
        statement = f"SET lock_timeout = {LOCK_TIMEOUT_MS}"
    else:
        return
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute(statement)
    finally:
        cursor.close()
    dbapi_connection.commit()  # a Postgres SET inside a transaction that rolls back would be undone


event.listen(Pool, "connect", _bounded_lock_waits)

ENVIRONMENT_CLEARED: Final = ("DEBUG", "GRAPHQL_IDE", "APP_KEY_NEXT", "APP_KEY_PREVIOUS")
"""Environment variables the `settings` fixture removes for every test: they change what the app serves."""

REDIS_PREFIX: Final = "bast:test:"
"""The key prefix tests give Redis queue drivers; the `redis_url` fixture deletes its keys."""

ALL_FEATURES: Final = ("database", "auth", "organizations", "audit", "mail")
"""Every feature module the 0001 suite runs with. `jobs` is not among them: it is opt-in, and the
suite proves that with it off nothing changes."""


def pytest_configure(config: pytest.Config) -> None:
    """Under `pytest -n` (pytest-xdist), give each worker its own database (Postgres, MySQL, MariaDB, SQL Server) and Redis db.

    The suite shares one `TEST_DATABASE_URL` database (fixtures create and drop every table in it) and
    one `TEST_REDIS_URL` keyspace (flushed around each Redis test), so parallel workers would wipe each
    other's state. Each worker rewrites both variables before any test reads them: the database becomes
    `<name>_<worker>`, created when missing (`bast.testing.database.worker_database_url`: Postgres,
    MySQL, MariaDB and SQL Server); Redis gets db `<worker number> + 1`. Serial runs are unchanged."""
    worker = os.environ.get("PYTEST_XDIST_WORKER")  # gw0, gw1, ... in a worker; unset otherwise
    if not worker:
        return
    number = int(worker.removeprefix("gw"))
    for variable in ("BAST_TEST_DATABASE_URL", "TEST_DATABASE_URL"):
        if database_url := os.environ.get(variable):
            os.environ[variable] = worker_database_url(database_url, worker)
    if redis_url := os.environ.get("TEST_REDIS_URL"):
        os.environ["TEST_REDIS_URL"] = _worker_redis(redis_url, number)


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--shard",
        metavar="K/N",
        help="run only the K-th of N disjoint parts of the collected tests (CI runs each on its own runner)",
    )


@pytest.hookimpl(tryfirst=True)  # before `-m` deselects, so `-m serial` sees the marks added here
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Mark the tests of `tests.support.selection.SERIAL` `serial`, and keep only this `--shard`'s tests."""
    for item in items:
        if is_serial(item.nodeid):
            item.add_marker(pytest.mark.serial)
    value = config.getoption("--shard")
    if value is None:
        return
    index, count = parse_shard(value)
    kept = [item for item in items if shard_of(item.nodeid, count) == index]
    if dropped := [item for item in items if shard_of(item.nodeid, count) != index]:
        config.hook.pytest_deselected(items=dropped)
    items[:] = kept


def pytest_collection_finish(session: pytest.Session) -> None:
    """Take everything loaded by now (every test module, Bast and its dependencies) out of the garbage collector's
    scans: it lives to the end of the run, and walking it over and over was about an eighth of the suite's time. The
    collector stays on for what the tests make. In an xdist worker too: each collects for itself."""
    gc.collect()  # first, so that no garbage is kept
    gc.freeze()


def _worker_redis(url: str, number: int) -> str:
    """`url` pointing at Redis db `number + 1` (db 0 stays for serial runs)."""
    from urllib.parse import parse_qsl, urlencode, urlsplit

    workers = int(os.environ.get("PYTEST_XDIST_WORKER_COUNT", number + 1))
    if workers > 15:
        raise pytest.UsageError(
            f"TEST_REDIS_URL gives each xdist worker its own Redis db, and Redis has 16: run at most 15 workers (-n 15), not {workers}"
        )
    db = number + 1
    parts = urlsplit(url)
    if parts.scheme == "unix":  # the path is the socket; the db is a query parameter
        query = [(key, value) for key, value in parse_qsl(parts.query) if key != "db"] + [("db", str(db))]
        return parts._replace(query=urlencode(query)).geturl()
    return parts._replace(path=f"/{db}").geturl()


@pytest.fixture(scope="session", autouse=True)
def _app_env_test() -> Iterator[None]:
    """`APP_ENV=test` for the whole session, so every `Settings()` a test builds skips the sign-in protections
    check (`bast.auth.protections`); a test of the check sets `app_env` itself. Session-scoped, so it is in place
    before any other fixture builds settings."""
    previous = os.environ.get("APP_ENV")
    os.environ["APP_ENV"] = "test"
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("APP_ENV", None)
        else:
            os.environ["APP_ENV"] = previous


@pytest.fixture(autouse=True)
def configured_models() -> None:
    """Every test starts with the model registry configured for every feature (the 0001 suite's
    tables), whatever features the previous test configured it for."""
    registry.configure(features=frozenset(ALL_FEATURES))


@pytest.fixture(autouse=True)
def _isolated_working_directory(tmp_path: Path) -> Iterator[None]:
    """Run every test in an empty directory, so a developer's own `.env` never reaches the suite.

    Tests that need files in the repository must use absolute paths. Deliberately not built on
    `monkeypatch`: autouse fixtures start in name order, and pulling `monkeypatch` in ahead of
    `policy_registry` would undo a test's own monkeypatching after that fixture's snapshot is restored."""
    previous = Path.cwd()
    os.chdir(tmp_path)
    try:
        yield
    finally:
        os.chdir(previous)


@pytest.fixture(autouse=True)
def settings(monkeypatch: pytest.MonkeyPatch) -> bast_settings.Settings:
    """Known settings for every test, independent of the environment.

    A developer's exported DEBUG or GRAPHQL_IDE would turn the GraphiQL playground on in every `Settings()` a
    test builds, so both are cleared for the whole test (a test sets them itself when it needs them)."""
    for name in ENVIRONMENT_CLEARED:
        monkeypatch.delenv(name, raising=False)
    test_settings = bast_settings.Settings(
        database_url="sqlite+aiosqlite://",
        app_key=SecretStr("test-secret-key-at-least-32-bytes-long"),
        mail_mailer="memory",  # mail the app sends is kept in the memory transport, never delivered
        realtime_broker="memory",  # the WebSocket door's pushes stay in the process: no Redis needed
    )
    monkeypatch.setattr(bast_settings, "_settings", test_settings)
    return test_settings


@pytest.fixture(autouse=True)
def installed_hooks() -> Iterator[None]:
    """Every test starts with no hooks installed (a kernel-only process), and hooks a test installs
    (directly or by building a `Bast`) never leak into the next one. The same for the job instruments the
    `observability` feature sets on the jobs runtime."""
    saved = hooks.get_hooks()
    saved_instruments = jobs_runtime.instruments
    hooks.install(hooks.Hooks())
    jobs_runtime.set_instruments(None)
    try:
        yield
    finally:
        hooks.install(saved)
        jobs_runtime.set_instruments(saved_instruments)


class _FixtureApp:
    """What the modules' `install` reads and sets on an app, for the `database` fixture (no app built)."""

    def __init__(self, settings: bast_settings.Settings) -> None:
        self.settings = settings
        self.database: bast_db.Database | None = None
        self.config_package: str | None = None  # features given in code: no config files are read


@pytest.fixture
async def database(tmp_path: Path, settings: bast_settings.Settings) -> AsyncIterator[bast_db.Database]:
    """Configure the Database and create every registered model's table; drop them afterwards.

    Installs the hooks `Bast(features=ALL_FEATURES)` installs, with the modules' own install code
    (database sessions and records, the caller step, the audit log, the mail handler), so
    `bast.context()` and `run_action` work without building an app."""
    url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/test.db"
    stand_in = _FixtureApp(settings.model_copy(update={"database_url": url}))
    previous = hooks.get_hooks()
    install_modules(frozenset(ALL_FEATURES), cast(Bast, stand_in))
    assert stand_in.database is not None
    database = stand_in.database
    try:
        registry.configure(features=frozenset(ALL_FEATURES))
        async with database.engine.begin() as conn:
            await conn.run_sync(registry.metadata.create_all)
        yield database
    finally:
        async with database.engine.begin() as conn:
            await conn.run_sync(registry.metadata.drop_all)
        await database.engine.dispose()
        bast_db.reset()
        hooks.install(previous)


def _is_framework(module: str) -> bool:
    return module == "bast" or module.startswith("bast.")


@pytest.fixture
def fresh_process() -> Iterator[None]:
    """Registries as a new process would have them before an app imports its modules: only Bast's
    own models and actions (other tests' modules registered theirs at collection), and no
    `tests.apps` module imported, so building an app imports (and registers) its modules again.

    Afterwards, no project module (`PROJECT_PACKAGES`) first imported inside stays imported: the
    registrations it made were forgotten, so the next import must make them again."""

    def framework_model(model: type[Model]) -> bool:
        return _is_framework(model.__module__)

    def test_apps() -> dict[str, ModuleType]:
        return {name: module for name, module in sys.modules.items() if name.startswith(APP_PACKAGES)}

    def first_imported_inside(before: set[str]) -> list[str]:
        return [name for name in sys.modules if name not in before and name.startswith(PROJECT_PACKAGES)]

    saved = test_apps()
    stale_mappings = False
    with registry._registry_snapshot(keep=framework_model):  # pyright: ignore[reportPrivateUsage]
        for name, spec in list(actions.registry.items()):
            crud_model: type[Model] | None = getattr(spec.action_cls, "__bast_crud_model__", None)
            if not _is_framework((crud_model or spec.action_cls).__module__):
                del actions.registry[name]  # restored by `policy_registry`'s snapshot
        for name in saved:
            del sys.modules[name]
        before = set(sys.modules)
        try:
            yield
        finally:
            # The snapshots forget what the modules imported inside registered (models here; actions,
            # policies and event handlers in `policy_registry`'s). A module that stayed imported would never
            # register them again (`tests.support.shop_models` first imported by an app built here left
            # the next test with no `Order`): every project module first imported inside goes too.
            first_imported = set(first_imported_inside(before))
            stale_mappings = any(
                model.__module__ in first_imported and model.__bast__.mapped for model in registry.models.values()
            )
            for name in {*test_apps(), *first_imported}:
                del sys.modules[name]
            sys.modules.update(saved)
    if stale_mappings:
        # Their models were mapped, and a forgotten model stays mapped until the next start-over: importing
        # the module again would map a second class of the same name and module. Start over now; the next
        # `configure()` builds every registered model afresh.
        registry._start_over()  # pyright: ignore[reportPrivateUsage]


@pytest.fixture(autouse=True)
def policy_registry() -> Iterator[None]:
    """Policy, event-handler, action and page registrations made by a test never leak into the next one (built-ins survive)."""
    from bast.views import pages

    with (
        pages._registry_snapshot(),  # pyright: ignore[reportPrivateUsage]
        policies._registry_snapshot(),  # pyright: ignore[reportPrivateUsage]
        events._registry_snapshot(),  # pyright: ignore[reportPrivateUsage]
        actions._registry_snapshot(),  # pyright: ignore[reportPrivateUsage]
        channels._registry_snapshot(),  # pyright: ignore[reportPrivateUsage]
        subscriptions._registry_snapshot(),  # pyright: ignore[reportPrivateUsage]
    ):
        yield


@pytest.fixture
def redis_url() -> Iterator[str]:
    """`TEST_REDIS_URL` (skips the test when it is unset); every key under `REDIS_PREFIX` is deleted
    before and after the test."""
    url = os.environ.get("TEST_REDIS_URL")
    if not url:
        pytest.skip("TEST_REDIS_URL is not set")
    import redis

    client = redis.Redis.from_url(url)

    def flush() -> None:
        for key in client.scan_iter(match=f"{REDIS_PREFIX}*", count=500):
            client.delete(key)

    flush()
    try:
        yield url
    finally:
        flush()
        client.close()
