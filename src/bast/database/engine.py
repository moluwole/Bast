"""Async database engine and session factory."""

import logging
import re
import threading
from collections.abc import Callable
from concurrent.futures import Executor, Future, ThreadPoolExecutor
from typing import Any, Final, TypeVar

from sqlalchemy import event
from sqlalchemy.exc import ArgumentError, DBAPIError, InvalidRequestError, NoSuchModuleError
from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session

from bast._dialects import MYSQL_FAMILY
from bast.database.dialect import _lock_timeout_statements, _require_server_settings  # pyright: ignore[reportPrivateUsage]
from bast.errors import ConfigurationError
from bast.settings import Settings, get_settings

logger = logging.getLogger("bast.database")

T = TypeVar("T")

STRICT_SQL_MODE: Final = (
    "SET SESSION sql_mode = CONCAT_WS(',', NULLIF(@@SESSION.sql_mode, ''), 'STRICT_ALL_TABLES')"
)
"""Run by a `connect` listener on every new MySQL/MariaDB connection: the server's own modes stay, strictness is appended,
so an overlong value is refused instead of silently truncated."""


MYSQL_CHARSET: Final = "utf8mb4"
"""The connection character set Bast needs on MySQL and MariaDB: the columns are utf8mb4 (`bast.models.fields`)."""

_ODBC_SPECIAL: Final = ("&", ";", "#")
_ODBC_PASSWORD: Final = re.compile(r"(?:^|;)\s*(?:PWD|PASSWORD)\s*=\s*(\{(?:[^}]|\}\})*\}|[^;]*)", re.IGNORECASE)
_UNENCODED_PASSWORD: Final = (
    "DATABASE_URL: the SQL Server password has an unencoded '&', ';' or '#', which the URL and the ODBC "
    "driver read differently (part of the password is lost, or shown). Percent-encode it "
    "(urllib.parse.quote_plus), or percent-encode the whole odbc_connect value"
)


_UNREADABLE_URL: Final = "DATABASE_URL could not be read as a database URL (dialect+driver://...)"


def connection_url(url: "str | URL") -> URL:
    """The URL Bast connects with (the engine, and the migration environment): `url` as given, except that

    - MySQL and MariaDB get `charset=utf8mb4` when the URL names none, and a URL that names another
      charset (`utf8`, `utf8mb3`, `latin1`, ...) is refused: text would be stored, and compared, unlike on
      every other database;
    - on SQL Server, a password with an unencoded `&`, `;` or `#` (in the user part or in `odbc_connect`)
      is refused, with how to fix it.

    A URL that cannot be read (including a non-numeric port, which SQLAlchemy reports as a bare
    ValueError that quotes it) is refused as a ConfigurationError.

    The slash-in-the-user-name check applies only to string URLs: a URL object is already parsed.

    ConfigurationError never shows the URL or its password."""
    raw = url if isinstance(url, str) else url.render_as_string(hide_password=False)
    parsed: URL | None = None
    try:
        _refuse_ambiguous_user_part(raw)
        if isinstance(url, str):  # a URL object is already parsed: nothing in it is ambiguous
            _refuse_a_slash_in_the_user_name(raw)
        parsed = make_url(url)
    except (ArgumentError, ValueError):  # not ConfigurationError, which is not a ValueError
        pass
    if parsed is None:  # raised outside the `except`, so the exception has no __context__ (the URL text)
        raise ConfigurationError(_UNREADABLE_URL)
    backend = parsed.get_backend_name()
    if backend == "mssql":
        _refuse_unencoded_odbc_password(raw)
    if backend in MYSQL_FAMILY:
        charset = parsed.query.get("charset")
        if charset is None:
            return parsed.update_query_dict({"charset": MYSQL_CHARSET})
        if not isinstance(charset, str) or charset.lower() != MYSQL_CHARSET:
            raise ConfigurationError(
                f"DATABASE_URL names a charset other than {MYSQL_CHARSET}; Bast needs {MYSQL_CHARSET} on MySQL and "
                f"MariaDB: use charset={MYSQL_CHARSET}, or leave it out"
            )
    return parsed


ASYNC_SCHEMES: Final[dict[str, str]] = {
    "postgresql": "postgresql+asyncpg",
    "mysql": "mysql+asyncmy",
    "mariadb": "mariadb+asyncmy",
    "mssql": "mssql+aioodbc",
    "sqlite": "sqlite+aiosqlite",
    "oracle": "oracle+oracledb",
}
"""The async scheme Bast suggests for each database a synchronous or unknown-driver URL names."""

DIALECT_PACKAGES: Final[dict[str, str]] = {"cockroachdb": "sqlalchemy-cockroachdb"}
"""Third-party SQLAlchemy dialects: the package that provides each."""


def create_engine(url: "str | URL", **options: Any) -> AsyncEngine:
    """`create_async_engine(connection_url(url), **options)` (the engine and the migration environment), with a
    URL it cannot use refused as a ConfigurationError that names the scheme and what to change, never the URL."""
    target = connection_url(url)
    scheme = target.drivername
    backend = target.get_backend_name()
    try:
        return create_async_engine(target, **options)
    except NoSuchModuleError:
        package = DIALECT_PACKAGES.get(backend)
        if package is not None:
            hint = f"install {package}"
        elif backend in ASYNC_SCHEMES:
            hint = f"use {ASYNC_SCHEMES[backend]}://"
        else:
            hint = "install the package that provides it, or check the spelling"
        raise ConfigurationError(f"DATABASE_URL: no SQLAlchemy dialect for '{scheme}': {hint}") from None
    except InvalidRequestError as exc:
        if "async driver" not in str(exc):
            raise
        suggestion = ASYNC_SCHEMES.get(backend)
        hint = f"use {suggestion}://" if suggestion else "use the dialect's async driver"
        raise ConfigurationError(f"DATABASE_URL: '{scheme}' is synchronous, and Bast needs an async driver: {hint}") from None
    except ImportError as exc:
        if scheme == backend and backend in ASYNC_SCHEMES:  # no driver named: SQLAlchemy's default is synchronous
            raise ConfigurationError(
                f"DATABASE_URL: '{scheme}' is synchronous, and Bast needs an async driver: use {ASYNC_SCHEMES[backend]}://"
            ) from None
        hint = f"use {ASYNC_SCHEMES[backend]}:// (async)" if backend in ASYNC_SCHEMES else "install its driver"
        raise ConfigurationError(
            f"DATABASE_URL: the driver for '{scheme}' is not installed ({exc.name or 'unknown module'}): {hint}"
        ) from None


_AMBIGUOUS_USER_PART: Final = (
    "DATABASE_URL: where the password ends is ambiguous (part of it could be read as the host or the "
    "query, and shown): percent-encode the whole user name and password with urllib.parse.quote_plus (it "
    "encodes '@', '#', '/' and '?'), and write any '@' in a query value as %40"
)


_SECOND_HOST: Final = re.compile(r"@[^/?#=&;@]*/")
"""After the first `@`: another `@` that a `/` follows (`...@host/db`), even inside a query value."""


def _a_later_at_outside_a_query_value(after_first_at: str) -> bool:
    """Whether the URL after its first `@` holds another unencoded `@` anywhere but in a query value
    (`key=...@...`): in the host, the path, or a query field with no `=` before it (`?ret@h`)."""
    head, _, query = after_first_at.partition("?")
    if "@" in head:
        return True
    return any("@" in field.partition("=")[0] for field in re.split(r"[&;]", query))


def _refuse_ambiguous_user_part(raw: str) -> None:
    """Refuse a URL whose user part holds more than one unencoded `@`, on every database: two in the
    authority, or (server databases) any later `@` outside a query value, where a `#`, `/` or `?` in the
    password ends the authority early for the URL parser (`u:a@Sec/ret@h` connects to host `Sec`, and a
    connect error would show it). `%40` and a query value such as `application_name=a@b` are fine. The
    parsed host is checked as well (`#` puts the rest into the host)."""
    rest = raw.split("://", 1)[-1]
    authority = re.split(r"[/?#]", rest, maxsplit=1)[0]
    if authority.count("@") > 1:
        raise ConfigurationError(_AMBIGUOUS_USER_PART)
    if raw.split("://", 1)[0].split("+", 1)[0] == "sqlite":
        return  # no user part: an `@` after `:///` is in the file name
    first = rest.find("@")
    if first != -1 and (_a_later_at_outside_a_query_value(rest[first + 1 :]) or _SECOND_HOST.search(rest, first + 1)):
        raise ConfigurationError(_AMBIGUOUS_USER_PART)
    try:
        host = make_url(raw).host
    except ArgumentError:
        return  # unreadable: reported where the URL is parsed
    if host is not None and "@" in host:
        raise ConfigurationError(_AMBIGUOUS_USER_PART)


def _refuse_a_slash_in_the_user_name(raw: str) -> None:
    """Refuse `us/er:pw@h/db`: a `/` in the user name ends the authority early, so SQLAlchemy reads host
    `us`, no user name, and database `er:pw@h/db` (the password, shown in a connect error). With no user
    name read, refused when an `@` lands in the host, the database or a query key, or the database holds a
    `:` (the `user:password` shape: `us/er:Zq9?Sec@h/db` is database `er:Zq9`, `us/er:Zq9Sec` has no `@`),
    or a query key holds one (`us/e?r:Zq9Sec=x@h/db`).
    Never for an `@` in a query value, so `h/db?application_name=a/b@c` is fine, as is any URL with a user
    name. Server databases only, and strings only (a `URL` object is already parsed).

    Residual, accepted: a `/` in a user name with no password (`us/er?x=1@h/db`: nothing secret to show).
    Refused though legitimate: a real database name containing `:` with no user (`h/my:db`); rename it
    or give the URL a user name."""
    if raw.split("://", 1)[0].split("+", 1)[0] == "sqlite":
        return
    parsed = make_url(raw)
    if parsed.username is not None:
        return
    if any(":" in key for key in parsed.query) or (parsed.database and ":" in parsed.database):
        raise ConfigurationError(_AMBIGUOUS_USER_PART)
    if any("@" in part for part in (parsed.host, parsed.database, *parsed.query) if part):
        raise ConfigurationError(_AMBIGUOUS_USER_PART)


def _driver_name(url: URL) -> str | None:
    """The `+driver` part of the URL's scheme, read without loading the dialect (which may not exist)."""
    return url.drivername.partition("+")[2] or None


def _refuse_unencoded_odbc_password(raw: str) -> None:
    rest = raw.split("://", 1)[-1]
    at, query = rest.find("@"), rest.find("?")
    if at != -1 and (query == -1 or at < query):
        userinfo = rest[:at]
        if ":" in userinfo and any(special in userinfo.split(":", 1)[1] for special in _ODBC_SPECIAL):
            raise ConfigurationError(_UNENCODED_PASSWORD)
    marker = rest.lower().find("odbc_connect=")
    if marker == -1:
        return
    value = rest[marker + len("odbc_connect=") :]  # to the end: an unencoded `&` would end it early
    if "#" in value:
        raise ConfigurationError(_UNENCODED_PASSWORD)
    for password in _ODBC_PASSWORD.findall(value):  # only when written unencoded (`PWD=`, not `PWD%3D`)
        if any(special in password.strip("{}") for special in ("&", "#")):
            raise ConfigurationError(_UNENCODED_PASSWORD)


TLS_HINT: Final = (
    "SQL Server's TLS certificate could not be verified (ODBC Driver 18 encrypts and verifies it by default). "
    "Give the server a certificate the machine trusts. For a local development container only, add "
    "TrustServerCertificate=yes to DATABASE_URL: it turns the verification off, so never in production"
)


def tls_hint(exc: BaseException) -> str | None:
    """TLS_HINT when `exc` (a failed connect) is the ODBC driver refusing the server's certificate; else None."""
    text = str(getattr(exc, "orig", None) or exc)
    if "certificate verify failed" in text or "SSL Provider" in text:
        return TLS_HINT
    return None


def engine_options(url: URL, settings: Settings) -> dict[str, Any]:
    """The `create_async_engine` options for `url`: pool sizing and pre-ping for server databases
    (SQLite keeps its own pool). MySQL/MariaDB strictness is a `connect` listener on the engine (`Database`)."""
    backend = url.get_backend_name()
    if backend == "sqlite":
        return {}
    options: dict[str, Any] = {
        "pool_size": settings.database_pool_size,
        "max_overflow": settings.database_max_overflow,
        "pool_recycle": settings.database_pool_recycle,
        "pool_pre_ping": settings.database_pool_pre_ping,
        "pool_timeout": settings.database_pool_timeout,
    }
    if _driver_name(url) == "aioodbc":
        options["connect_args"] = {"executor": odbc_executor(settings)}
    return options


ODBC_EXECUTOR_MARGIN: Final = 4
"""Threads beyond the pool's connections: a connection being opened or closed outside the pool's count."""


class OdbcExecutor(Executor):
    """A thread pool for one engine's ODBC calls (`odbc_executor`), started on first use and shut down with
    the engine (`Database`): a dispose, reset or reconfiguration leaves no `bast-odbc` thread behind. Used
    again after a shutdown (an engine reused after dispose), it starts fresh threads."""

    def __init__(self, workers: int) -> None:
        self.workers = workers
        self._pool: ThreadPoolExecutor | None = None
        self._lock = threading.Lock()

    def submit(self, fn: Callable[..., T], /, *args: Any, **kwargs: Any) -> Future[T]:
        with self._lock:
            if self._pool is None:
                self._pool = ThreadPoolExecutor(max_workers=self.workers, thread_name_prefix="bast-odbc")
            return self._pool.submit(fn, *args, **kwargs)

    def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:
        with self._lock:
            pool, self._pool = self._pool, None
        if pool is not None:
            pool.shutdown(wait=wait, cancel_futures=cancel_futures)


def odbc_executor(settings: Settings) -> OdbcExecutor:
    """The threads an aioodbc engine runs its blocking ODBC calls on: one for every connection the pool can
    have open (`DATABASE_POOL_SIZE` + `DATABASE_MAX_OVERFLOW`), plus a margin.

    aioodbc otherwise uses the event loop's shared default executor (min(32, CPUs + 4) threads). A statement
    waiting on a row lock holds its thread for the whole wait, so a burst of requests queued on one lock (40
    parallel refreshes of one token) took every thread, the lock holder never got one to commit, and the
    app hung for good. With a thread per connection, the connection holding the lock can always run."""
    return OdbcExecutor(settings.database_pool_size + settings.database_max_overflow + ODBC_EXECUTOR_MARGIN)


def _set_strict_sql_mode(dbapi_connection: Any, _record: Any) -> None:
    """`connect` listener: runs on every new MySQL/MariaDB DBAPI connection, after any `init_command` of the URL."""
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute(STRICT_SQL_MODE)
    finally:
        cursor.close()


def _check_server_settings(dbapi_connection: Any, _record: Any) -> None:
    """`first_connect` listener (SQL Server only): ConfigurationError when RCSI is off."""
    _require_server_settings("mssql", dbapi_connection)


class _LockTimeout:
    """`connect` listener (`DATABASE_LOCK_TIMEOUT` set): bounds lock waits on every new connection, and commits,
    so a rollback cannot undo it (a Postgres SET is transactional)."""

    def __init__(self, statements: list[str]) -> None:
        self.statements = statements

    def __call__(self, dbapi_connection: Any, _record: Any) -> None:
        cursor = dbapi_connection.cursor()
        try:
            for statement in self.statements:
                cursor.execute(statement)
        finally:
            cursor.close()
        dbapi_connection.commit()


class BastSession(Session):
    """The session class behind every Bast session; tenancy checks listen on its flushes."""


class Database:
    """The app's database: one async SQLAlchemy engine for `url`, and the sessions made from it.

    The engine's options (pool, driver settings, lock timeout) come from `settings`, by default the app's.
    """

    def __init__(self, url: str, settings: Settings | None = None) -> None:
        self.url = url
        parsed: URL | None = None
        try:
            parsed = make_url(url)
        except (ArgumentError, ValueError):
            pass
        if parsed is None:
            raise ConfigurationError(_UNREADABLE_URL)
        options = engine_options(parsed, settings or get_settings())
        self.engine: AsyncEngine = create_engine(url, **options)
        executor = options.get("connect_args", {}).get("executor")
        self._executor: OdbcExecutor | None = executor if isinstance(executor, OdbcExecutor) else None
        if self._executor is not None:
            event.listen(self.engine.sync_engine, "engine_disposed", self._shut_executor)
        if self.engine.dialect.name in MYSQL_FAMILY:
            event.listen(self.engine.sync_engine, "connect", _set_strict_sql_mode)
        timeout = (settings or get_settings()).database_lock_timeout
        if timeout is not None:
            statements = _lock_timeout_statements(self.engine.dialect.name, timeout)
            event.listen(self.engine.sync_engine, "connect", _LockTimeout(statements))
        if self.engine.dialect.name == "mssql":
            # Once per engine, on its first connection (again if that fails): every process that uses
            # the database (web app, worker, scheduler, CLI) is refused before it runs anything.
            event.listen(self.engine.sync_engine, "first_connect", _check_server_settings)
        self._sessions = async_sessionmaker(
            self.engine, expire_on_commit=False, sync_session_class=BastSession
        )

    def _shut_executor(self, *_: Any) -> None:
        self.close_executor()

    def close_executor(self) -> None:
        """Shut down the engine's own ODBC threads, if it has any (on dispose, reset or reconfiguration)."""
        if self._executor is not None:
            self._executor.shutdown(wait=False)

    async def check_server(self) -> None:
        """Connect once now, where the engine checks the server's settings on its first connection (SQL
        Server: read committed snapshot isolation): a refusal (ConfigurationError, with the fix) then stops
        the process at start-up instead of failing each request. Elsewhere it does nothing."""
        if self.engine.dialect.name != "mssql":
            return
        try:
            async with self.engine.connect():
                pass
        except (DBAPIError, OSError) as exc:
            hint = tls_hint(exc)
            if hint is not None:
                raise ConfigurationError(hint) from None
            # Unreachable: as on every other database, start anyway; the check runs on the first connection.
            logger.warning(
                "Could not connect to SQL Server at start-up to check its settings (%s); they are checked when "
                "it first connects",
                type(exc).__name__,
            )

    def session(self, bind: AsyncConnection | None = None) -> AsyncSession:
        """A new session; bound to `bind` (one connection kept across its transactions) if given."""
        return self._sessions() if bind is None else self._sessions(bind=bind)


_database: Database | None = None


def configure(url: str, settings: Settings | None = None) -> Database:
    """Set up the database at `url` (an async SQLAlchemy URL) and return it.

    The `database` feature calls this from `DATABASE_URL` when the app is built. A database configured
    before is replaced, and its ODBC threads (SQL Server) are shut down.
    """
    global _database
    if _database is not None:
        _database.close_executor()
    _database = Database(url, settings)
    return _database


def get_database() -> Database:
    """The configured database; `ConfigurationError` if `configure()` has not been called."""
    if _database is None:
        raise ConfigurationError("Database is not configured; call bast.database.configure(url)")
    return _database


def reset() -> None:
    """Forget the configured database (used by tests)."""
    global _database
    if _database is not None:
        _database.close_executor()
    _database = None
