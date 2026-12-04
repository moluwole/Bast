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
