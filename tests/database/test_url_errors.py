"""A DATABASE_URL Bast cannot use says what is wrong with it, naming the scheme, never the URL (QA H4)."""

import pytest

from bast.database import Database
from bast.errors import ConfigurationError
from bast.settings import Settings

SECRET = "s3cret-pw"


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (f"cockroachdb+asyncpg://u:{SECRET}@h/db", ["'cockroachdb+asyncpg'", "sqlalchemy-cockroachdb"]),
        (f"postgresql+nodriver://u:{SECRET}@h/db", ["'postgresql+nodriver'", "no SQLAlchemy dialect", "postgresql+asyncpg"]),
        ("sqlite:///x.db", ["'sqlite'", "synchronous", "sqlite+aiosqlite://"]),
        (f"mysql://u:{SECRET}@h/db", ["'mysql'", "synchronous", "mysql+asyncmy://"]),
        (f"postgresql://u:{SECRET}@h/db", ["'postgresql'", "synchronous", "postgresql+asyncpg://"]),
        (f"not a url {SECRET}", ["DATABASE_URL", "could not be read"]),
        # QA round 2: a bare unknown scheme (no +driver) failed before the message could be built.
        (f"foo://u:{SECRET}@h/db", ["no SQLAlchemy dialect for 'foo'", "install the package that provides it, or check the spelling"]),
    ],
)
def test_an_unusable_url_names_the_scheme_and_the_fix_never_the_url(url: str, expected: list[str]) -> None:
    with pytest.raises(ConfigurationError) as refused:
        Database(url, Settings())
    message = str(refused.value)
    for part in expected:
        assert part in message, message
    assert SECRET not in message and "@h/db" not in message


@pytest.mark.parametrize("backend", ["postgresql", "mysql", "mariadb", "mssql", "sqlite", "oracle"])
def test_a_url_that_names_no_driver_is_refused_whatever_is_installed(
    backend: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With psycopg (v3) installed, SQLAlchemy 2.1 resolves a bare `postgresql://` to psycopg's async
    variant, so `create_async_engine` accepts it. Bast refuses a URL that names no driver before
    SQLAlchemy picks one, so the outcome does not depend on what is installed: here
    `create_async_engine` is replaced by one that fails the test if it is reached."""
    import bast.database.engine as engine

    def must_not_be_reached(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("a URL that names no driver reached create_async_engine")

    monkeypatch.setattr(engine, "create_async_engine", must_not_be_reached)
    url = "sqlite:///x.db" if backend == "sqlite" else f"{backend}://u:{SECRET}@h/db"
    with pytest.raises(ConfigurationError) as refused:
        engine.create_engine(url)
    message = str(refused.value)
    assert f"'{backend}' is synchronous" in message and f"{engine.ASYNC_SCHEMES[backend]}://" in message, message
    assert SECRET not in message
    assert refused.value.__context__ is None and refused.value.__cause__ is None  # no chained text to leak the URL


def test_a_url_that_names_an_async_driver_reaches_sqlalchemy(monkeypatch: pytest.MonkeyPatch) -> None:
    import bast.database.engine as engine

    from sqlalchemy.engine import URL

    reached: list[str] = []

    def record(target: URL, **_options: object) -> None:
        reached.append(target.drivername)

    monkeypatch.setattr(engine, "create_async_engine", record)
    engine.create_engine(f"postgresql+asyncpg://u:{SECRET}@h/db")
    assert reached == ["postgresql+asyncpg"]
