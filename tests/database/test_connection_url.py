"""The database URL Bast connects with (`connection_url`, shared by the engine and the migration
environment), the pool timeout, and the lock-timeout warning (final fix wave D1-D4).

- MySQL and MariaDB: a URL with no charset gets `charset=utf8mb4`; another charset is refused (it would
  store or compare text unlike every other database); `utf8mb4` is kept.
- SQL Server: a password with an unencoded `&`, `;` or `#` is refused with how to fix it, in the URL's
  user part or in `odbc_connect` (the URL parser and the ODBC driver disagree on where it ends).
- `DATABASE_POOL_TIMEOUT` reaches the pool. PostgreSQL and SQL Server without `DATABASE_LOCK_TIMEOUT`
  log a warning when the app starts.
- A URL the parser cannot read (a non-numeric port: `h:5432#/db`, `h:abc/db`) is refused by
  `connection_url` itself as one ConfigurationError that carries no URL text (not SQLAlchemy's
  ValueError, and no `__cause__` or `__context__`), so the migration environment is covered too.
- A `/` in the user name (`us/er:pw@h/db`) makes the URL parser read the password into the database
  name (shown in a connect error): refused with the ambiguous-user-part message when no user name is
  read and an `@` lands in the host, database or a query key. An `@` in a query value is fine.
"""

import logging
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus

import pytest
from pydantic import SecretStr, ValidationError
from sqlalchemy.engine import make_url

from bast import Bast
from bast.database import Database
from bast.database.engine import connection_url, create_engine, engine_options
from bast.errors import ConfigurationError
from bast.settings import Settings

ENV_TEMPLATE = Path(__file__).parents[2] / "src" / "bast" / "migrations" / "env.py.tmpl"


@pytest.mark.parametrize("scheme", ["mysql+asyncmy", "mysql+aiomysql", "mariadb+asyncmy"])
def test_mysql_without_a_charset_gets_utf8mb4(scheme: str) -> None:
    url = connection_url(f"{scheme}://u:secret@h/db")
    assert url.query["charset"] == "utf8mb4"
    assert url.password == "secret"


@pytest.mark.parametrize("charset", ["utf8mb4", "UTF8MB4"])
def test_mysql_keeps_an_explicit_utf8mb4(charset: str) -> None:
    assert connection_url(f"mysql+asyncmy://u:p@h/db?charset={charset}").query["charset"] == charset


@pytest.mark.parametrize("charset", ["utf8", "utf8mb3", "latin1", "ascii"])
def test_mysql_refuses_another_charset(charset: str) -> None:
    with pytest.raises(ConfigurationError, match="utf8mb4") as refused:
        connection_url(f"mariadb+asyncmy://u:hunter2@h/db?charset={charset}")
    assert "hunter2" not in str(refused.value)


@pytest.mark.parametrize("url", ["postgresql+asyncpg://u:p@h/db", "sqlite+aiosqlite:///x.db", "mssql+aioodbc://u:p@h/db"])
def test_other_databases_are_left_alone(url: str) -> None:
    assert "charset" not in connection_url(url).query


def test_the_engine_and_the_migration_environment_use_it() -> None:
    database = Database("mysql+asyncmy://u:p@127.0.0.1:1/db", Settings())
    assert database.engine.url.query["charset"] == "utf8mb4"
    assert "create_engine(database_url" in ENV_TEMPLATE.read_text(encoding="utf-8")  # which uses connection_url


@pytest.mark.parametrize("special", ["&", ";", "#"])
def test_sql_server_refuses_an_unencoded_special_character_in_the_password(special: str) -> None:
    with pytest.raises(ConfigurationError, match="percent-encode") as refused:
        connection_url(f"mssql+aioodbc://sa:pa{special}ss@h:1433/db?driver=ODBC+Driver+18+for+SQL+Server")
    assert "pa" + special + "ss" not in str(refused.value)


@pytest.mark.parametrize("special", ["&", "#"])
def test_sql_server_refuses_an_unencoded_special_character_in_odbc_connect(special: str) -> None:
    raw = f"DRIVER={{ODBC Driver 18 for SQL Server}};SERVER=h;UID=sa;PWD=pa{special}ss;DATABASE=db"
    with pytest.raises(ConfigurationError, match="percent-encode"):
        connection_url(f"mssql+aioodbc:///?odbc_connect={raw}")


@pytest.mark.parametrize("special", ["&", ";", "#"])
def test_sql_server_accepts_an_encoded_special_character(special: str) -> None:
    url = connection_url(f"mssql+aioodbc://sa:{quote_plus('pa' + special + 'ss')}@h:1433/db?driver=x")
    assert url.password == f"pa{special}ss"
    braced = "{pa" + special + "ss}" if special == ";" else "pa" + special + "ss"
    raw = f"DRIVER={{ODBC Driver 18 for SQL Server}};SERVER=h;UID=sa;PWD={braced};DATABASE=db"
    assert connection_url(f"mssql+aioodbc:///?odbc_connect={quote_plus(raw)}").query["odbc_connect"] == raw


def test_pool_timeout_defaults_to_30_and_reaches_the_pool() -> None:
    assert Settings().database_pool_timeout == 30
    assert engine_options(make_url("postgresql+asyncpg://u:p@h/db"), Settings(database_pool_timeout=4.5))["pool_timeout"] == 4.5
    pool: Any = Database("postgresql+asyncpg://u:p@127.0.0.1:1/db", Settings(database_pool_timeout=2)).engine.pool
    assert pool.timeout() == 2


@pytest.mark.parametrize("value", [0, -1, float("inf"), float("nan")])
def test_pool_timeout_refuses_nonsense(value: float) -> None:
    with pytest.raises(ValidationError, match="database_pool_timeout"):
        Settings(database_pool_timeout=value)


@pytest.mark.parametrize(
    ("url", "lock_timeout", "warned"),
    [
        ("postgresql+asyncpg://u:p@127.0.0.1:1/db", None, True),
        ("mssql+aioodbc://u:p@127.0.0.1:1/db?driver=x", None, True),
        ("postgresql+asyncpg://u:p@127.0.0.1:1/db", 5.0, False),
        ("mysql+asyncmy://u:p@127.0.0.1:1/db", None, False),
        ("sqlite+aiosqlite://", None, False),
    ],
)
def test_startup_warns_when_lock_waits_are_unbounded(
    caplog: pytest.LogCaptureFixture, fresh_process: None, url: str, lock_timeout: float | None, warned: bool
) -> None:
    if url.startswith("mssql"):
        try:
            import pyodbc  # noqa: F401  # pyright: ignore[reportUnusedImport]
        except ImportError:
            pytest.skip("needs the mssql extra and an ODBC driver manager (scripts/test-db test mssql)")
    settings = Settings(database_url=url, app_key=SecretStr("lock-timeout-warning-key-32-bytes!"), database_lock_timeout=lock_timeout)
    with caplog.at_level(logging.WARNING, logger="bast.database"):
        Bast(features=("database",), settings=settings)
    assert any("DATABASE_LOCK_TIMEOUT" in record.getMessage() for record in caplog.records) is warned


@pytest.mark.parametrize(
    "url",
    [
        "mssql+aioodbc://u:a@b;Zq9Secret@h/db",
        "postgresql+asyncpg://u:a@bZq9Secret@h/db",
        "mysql+asyncmy://u:a@b@h/db",
        "sqlite+aiosqlite://u:a@b@h/x.db",
        # round 3: a second '@' after a '#', '/' or '?' of the password
        "postgresql+asyncpg://u:a@Zq9Secret#more@h/db",
        "mysql+asyncmy://u:a@Zq9Secret/more@h/db",
        "postgresql+asyncpg://u:a@Zq9Secret?more@h/db",
        "mssql+aioodbc://u:a@Zq9Secret/more@h/db",
        # round 4: a second '@' with no '/' after the real host (Shadow and Cody, NF-4 residual)
        "postgresql+asyncpg://u:a@Zq9Secret/ret@h",
        "postgresql+asyncpg://u:a@Zq9Secret/ret@h:5432",
        "postgresql+asyncpg://u:a@Zq9Secret/ret@h?ssl=require",
        "mysql+asyncmy://u:a@Zq9Secret/ret@h?charset=utf8mb4",
        "mssql+aioodbc://u:a@Zq9Secret/ret@h?driver=ODBC+Driver+18+for+SQL+Server",
        "postgresql+asyncpg://u:a@Zq9Secret?ret@h",
        "postgresql+asyncpg://u:a@Zq9Secret/ret@[::1]",
        # Cody's six
        "postgresql+asyncpg://u:a@Zq9Secret?x@h",
        "postgresql+asyncpg://u:a@Zq9Secret/x@h",
        "postgresql+asyncpg://u:a@Zq9Secret/x@h:5432",
        "mysql+asyncmy://u:a@Zq9Secret/x@h",
        "mysql+asyncmy://u:a@Zq9Secret?x@h",
        "mssql+aioodbc://u:a@Zq9Secret/x@h?driver=ODBC+Driver+18+for+SQL+Server",
    ],
)
def test_a_second_unencoded_at_in_the_user_part_is_refused_on_every_database(url: str) -> None:
    """Shadow NF-4: with two `@`, the URL parser and the driver disagree on where the password ends (part
    of it can become the host, and be shown). Refused, with the percent-encode hint, never echoed."""
    with pytest.raises(ConfigurationError, match="percent-encode") as refused:
        connection_url(url)
    assert "Zq9Secret" not in str(refused.value) and "@h" not in str(refused.value)


@pytest.mark.parametrize(
    "url",
    [
        # Shadow NF-4 (round 5): '?' straight after the authority, so `Zq9Sec` reads as the host and the
        # rest of the password as a query (the driver's error then names it)
        "postgresql+asyncpg://u:a@Zq9Sec?r=t@localhost",
        "postgresql+asyncpg://u:a@Zq9Sec?ssl=t@localhost",
        "mysql+asyncmy://u:a@Zq9Sec?r=t@localhost",
        "mysql+asyncmy://u:a@Zq9Sec?charset=t@localhost",
        "mssql+aioodbc://u:a@Zq9Sec?r=t@localhost",
        "postgresql+asyncpg://u:a@Zq9Sec?r=t&s@localhost",
        "postgresql+asyncpg://u:a@Zq9Sec?r=t;s@localhost",
        "postgresql+asyncpg://u:a@Zq9Sec:5432?r=t@localhost",
        "mysql+asyncmy://u:a@Zq9Sec?init_command=t@localhost",
        "postgresql+asyncpg://u:a@Zq9Sec?target_session_attrs=any@localhost",
        "postgresql+asyncpg://u:a@Zq9Sec?command_timeout=1@localhost",
        "postgresql+asyncpg://u:a@Zq9Sec?r=t#f@localhost",
        "postgresql+asyncpg://u:a@[::1]?r=t@localhost",
        # the same shape can't be told apart from a real query value, so that is refused too
        "postgresql+asyncpg://u:p@h?application_name=a@b",
        "postgresql+asyncpg://u:p@h:5432?application_name=a@b",
        "postgresql+asyncpg://u:p@[::1]:5432?application_name=a@b",
        "mysql+asyncmy://u:p@h?program_name=a@b",
        "mssql+aioodbc://u:p@h?app=a@b",
        # Shadow T2-L2: an '@' in the user name (Azure style user@server)
        "postgresql+asyncpg://user@srv:p@h/db",
        # Shadow T2-L1: one '@', and a '#' or '/' then '?' in the password (fails closed: the same shape as F4)
        "postgresql+asyncpg://u:a#b@h/db",
        "postgresql+asyncpg://u:a/b#c@h/db",
        "postgresql+asyncpg://u:a/b?c@h/db",
        "mysql+asyncmy://u:a#b@h:3306/db",
        # Shadow T2-F4: no user part, one '@' after a '?' or '#', and a port or '#' before it: SQLAlchemy
        # reads the start as user and password and the query's tail as the host
        "mysql+asyncmy://h:3306/db?password=Zq9@Sec",
        "postgresql+asyncpg://h:5432/db?password=Zq9@Sec",
        "postgresql+asyncpg://h:5432#?password=Zq9@Sec",
        "postgresql+asyncpg://h#?password=Zq9@Sec",
        "mssql+aioodbc://h:1433/?odbc_connect=DRIVER={ODBC Driver 18 for SQL Server};SERVER=h;UID=u;PWD=Zq9@Sec",
        "postgresql+asyncpg://[::1]:5432/db?password=Zq9@Sec",
        # Shadow T2-F3 (owner's decision): with a path too, a password holding '@', '/' and '?' splits into
        # host, database and query, and can't be told apart from a query value, so any later '@' is refused
        "postgresql+asyncpg://u:a@Sec/x?r=t@localhost/db",
        "postgresql+asyncpg://u:a@Zq9Sec/?r=t@localhost",
        "postgresql+asyncpg://u:a@Zq9Sec/x?r=t@localhost",
        "mysql+asyncmy://u:a@Zq9Sec/x?r=t@localhost",
        "mysql+asyncmy://u:a/b@Zq9Sec#/x?r=t@localhost",
        "mssql+aioodbc://u:a@Zq9Sec/x?r=t@localhost",
        "postgresql+asyncpg://u:p@h/db?application_name=a@b",
        "postgresql+asyncpg://u:p@h/db?ssl=require&application_name=a@b",
        "postgresql+asyncpg://u:p@h:5432/db?application_name=a@b",
        "postgresql+asyncpg://u:p@[::1]/db?application_name=a@b",
        "mysql+asyncmy://u:p@h/db?charset=utf8mb4&program_name=a@b",
        # Shadow T2-F1: a '/' or '#' in the password, or a '#' after the host, so a split at the first
        # '/', '?' or '#' misses that the URL parser reads host + '?query' with no path
        "postgresql+asyncpg://u:a/b@Zq9Sec?r=t@localhost",
        "mysql+asyncmy://u:a/b@Zq9Sec?r=t@localhost",
        "mssql+aioodbc://u:a/b@Zq9Sec?r=t@localhost",
        "postgresql+asyncpg://u:a/b@Zq9Sec?target_session_attrs=any@localhost",
        "postgresql+asyncpg://u:a#b@Zq9Sec?ssl=t@localhost",
        "postgresql+asyncpg://u:a#@Zq9Sec?r=t@localhost",
        "postgresql+asyncpg://u:a@Zq9Sec#?r=t@localhost",
        "mysql+asyncmy://u:a@Zq9Sec#x?r=t@localhost",
        "postgresql+asyncpg://u:a@Zq9Sec#?target_session_attrs=any@localhost",
        # Shadow T2-F2: with nothing before the '?', the URL parser reads '?...' up to the '@' as a user name
        "postgresql+asyncpg://?r=t@localhost",
        "mysql+asyncmy://?r=t@localhost",
        "mssql+aioodbc://?odbc_connect=DRIVER={ODBC Driver 18 for SQL Server};SERVER=h;UID=u;PWD=a@b",
        "mssql+aioodbc://?odbc_connect=DRIVER={ODBC Driver 18 for SQL Server};SERVER=h;UID=u;PWD=Zq9@Sec",
    ],
)
def test_a_later_unencoded_at_is_refused_on_server_databases(url: str) -> None:
    """An unencoded `@` that the URL parser and the reader can place differently (a second `@`, or one in a
    query or after a `#` that SQLAlchemy reads as ending a user part): `u:a@Sec?r=t@h` is host `Sec` with
    query `r=t@h` to the parser, though it may be a password `a@Sec?r=t` for host `h`. Refused, with the
    percent-encode hint, never echoing the URL."""
    with pytest.raises(ConfigurationError, match="percent-encode") as refused:
        connection_url(url)
    message = str(refused.value)
    assert "%40" in message
    # fits every refused shape: a '#', '/', '?' or '@' in the password, or an '@' in a query value
    assert "whole user name and password" in message and "quote_plus" in message
    assert "'@' in a query value" in message
    for part in ("Zq9Sec", "Zq9", "localhost", "r=t", "a@b", "a/b", "a#", "@h", "::1", "odbc_connect"):
        assert part not in message


def test_an_encoded_at_in_the_password_is_fine() -> None:
    assert connection_url(f"postgresql+asyncpg://u:{quote_plus('a@b')}@h/db").password == "a@b"


@pytest.mark.parametrize(
    "url",
    [
        "postgresql+asyncpg://u:p@h/db?application_name=a%40b",
        "postgresql+asyncpg://u:p%40x@h/db",
        "postgresql+asyncpg://user%40srv:p@h/db",  # Azure style user name, encoded as the message says
        # the T2-L1 passwords, written as the message says (quote_plus on the whole password)
        f"postgresql+asyncpg://u:{quote_plus('a#b')}@h/db",
        f"postgresql+asyncpg://u:{quote_plus('a/b#c')}@h/db",
        f"postgresql+asyncpg://u:{quote_plus('a/b?c')}@h/db",
        f"mysql+asyncmy://u:{quote_plus('a#b')}@h:3306/db",
        # no user part and one '@' in a query value, which SQLAlchemy reads as written (Shadow T2-F4)
        "postgresql+asyncpg://h/db?application_name=a@b",
        "postgresql+asyncpg://h/db?application_name=a%40b",
        "postgresql+asyncpg://h:5432/db?application_name=a%40b",
        "postgresql+asyncpg://[::1]:5432/db?application_name=a%40b",
        "postgresql+asyncpg://u:p@h:5432/db",
        "postgresql+asyncpg://u:p@[::1]:5432/db",
        "postgresql+asyncpg://u:a/b@h/db",  # a '/' in the password, as on main: SQLAlchemy reads it as written
        "postgresql+asyncpg://u:p@h?application_name=a%40b",
        "postgresql+asyncpg://u:p@h:5432?application_name=a%40b",
        "mssql+aioodbc:///?odbc_connect=DRIVER%3D%7BODBC+Driver+18+for+SQL+Server%7D%3BPWD%3Da%40b",
        "mssql+aioodbc:///?odbc_connect=DRIVER={ODBC Driver 18 for SQL Server};SERVER=h;UID=u;PWD=a@b",
        f"postgresql+asyncpg://u:{quote_plus('a@b/c?d')}@h/db",
        "sqlite+aiosqlite:///x@y@z.db",
        "sqlite+aiosqlite:///dir@1/x.db",
    ],
)
def test_an_at_after_the_host_is_left_alone(url: str) -> None:
    connection_url(url)


@pytest.mark.parametrize(
    ("url", "secret"),
    [
        ("postgresql+asyncpg://u:Zq9Sec@h:5432#/db", "5432#"),
        ("postgresql+asyncpg://u:Zq9Sec@h:abc/db", "abc"),
        ("mysql+asyncmy://u:Zq9Sec@h:abc/db", "abc"),
        ("mssql+aioodbc://u:Zq9Sec@h:5432#x/db?driver=ODBC+Driver+18+for+SQL+Server", "5432#"),
    ],
)
def test_a_non_numeric_port_is_one_configuration_error_that_shows_nothing(url: str, secret: str) -> None:
    for call in (connection_url, create_engine, lambda u: Database(u, Settings())):
        with pytest.raises(ConfigurationError, match="could not be read as a database URL") as refused:
            call(url)
        exc = refused.value
        assert url not in str(exc) and "Zq9Sec" not in str(exc) and secret not in str(exc)
        assert exc.__cause__ is None and exc.__context__ is None


@pytest.mark.parametrize(
    "url",
    [
        "postgresql+asyncpg://us/er:Zq9Sec@h/db",
        "postgresql+asyncpg://us/er@h/db",
        "postgresql+asyncpg://us/er:Zq9Sec@h:5432/db",
        "mysql+asyncmy://us/er:Zq9Sec@h/db",
        "mssql+aioodbc://us/er:Zq9Sec@h/db?driver=ODBC+Driver+18+for+SQL+Server",
        # a `?` or `#` in the password too, and no `@` at all: the database name is `user:password`-shaped
        "postgresql+asyncpg://us/er:Zq9?Sec@h/db",
        "postgresql+asyncpg://us/er:Zq9?x=1@h/db",
        "postgresql+asyncpg://us/er:pZq9?Sec=x@db.internal/app",
        "postgresql+asyncpg://us/er:Zq9#Sec@h/db",
        "postgresql+asyncpg://us/er:Zq9Sec",
        # the password tail becomes a query key (a connect keyword argument, shown in its error)
        "postgresql+asyncpg://us/e?r:Zq9Sec=x@h/db",
        "postgresql+asyncpg://us/e?r:Zq9?Sec=x@h/db",
    ],
)
def test_a_slash_in_the_user_name_is_refused(url: str) -> None:
    with pytest.raises(ConfigurationError, match="percent-encode") as refused:
        connection_url(url)
    assert "Zq9Sec" not in str(refused.value) and url not in str(refused.value)
    assert "'/'" in str(refused.value)


@pytest.mark.parametrize(
    "url",
    [
        "postgresql+asyncpg://h/db?application_name=a/b@c",
        "postgresql+asyncpg://u:p@h/db?application_name=a%40b",  # a raw `@` here is refused (#71, T2-F3)
        "sqlite+aiosqlite:///dir/x@y.db",
        "postgresql+asyncpg://h/db?options=-c a:b",
        "oracle+oracledb://h:1521/?service_name=x",
        "mssql+aioodbc://h/db?odbc_connect=DRIVER%3D%7BODBC+Driver+18%7D%3BSERVER%3Dh%3BUID%3Du%3BPWD%3Dp",
    ],
)
def test_an_at_in_a_query_value_or_a_file_name_is_not_read_as_a_slash_in_the_user(url: str) -> None:
    connection_url(url)


@pytest.mark.parametrize(
    "url",
    [
        # #73 and #71 together: a '/' in the user name and a second unencoded '@'
        "postgresql+asyncpg://us/er:Zq9Sec@h@x/db",
        "mysql+asyncmy://us/er:Zq9@Sec@h/db",
        # a '/' in the user name and a non-numeric port
        "postgresql+asyncpg://us/er:Zq9Sec@h:abc/db",
        # a non-numeric port and an '@' in a query value
        "postgresql+asyncpg://u:Zq9Sec@h:abc/db?application_name=a@b",
        "postgresql+asyncpg://u:Zq9Sec@h:abc?application_name=a@b",
        "mssql+aioodbc://u:Zq9Sec@h:5432#x/db?app=a@b",
        # a non-numeric port and a query credential that SQLAlchemy reads as a user part (T2-F4)
        "postgresql+asyncpg://h:abc/db?password=Zq9Sec@x",
        "postgresql+asyncpg://h:abc#?password=Zq9Sec@x",
        # a non-numeric port with an encoded '@' still fails as unreadable
        "postgresql+asyncpg://u:Zq9Sec@h:abc/db?application_name=a%40b",
    ],
)
def test_the_url_refusals_of_both_fixes_hold_together(url: str) -> None:
    """Each is refused by one fix or the other, whichever check runs first: a ConfigurationError that
    shows nothing of the URL and carries no exception context (which would hold the URL text)."""
    for call in (connection_url, create_engine):
        with pytest.raises(ConfigurationError) as refused:
            call(url)
        exc = refused.value
        assert url not in str(exc) and "Zq9" not in str(exc) and "abc" not in str(exc)
        assert exc.__cause__ is None and exc.__context__ is None


def test_an_encoded_slash_in_the_user_name_works() -> None:
    parsed = connection_url(f"postgresql+asyncpg://{quote_plus('us/er')}:{quote_plus('p/w@x')}@h/db")
    assert (parsed.username, parsed.password, parsed.host, parsed.database) == ("us/er", "p/w@x", "h", "db")


def test_a_parsed_url_object_is_not_second_guessed() -> None:
    from sqlalchemy.engine import URL

    url = URL.create("postgresql+asyncpg", host="h", database="d@b")
    assert connection_url(url).database == "d@b"
