"""A SQL Server whose TLS certificate the ODBC driver cannot verify says so, and how to fix it (QA H6).

ODBC Driver 18 encrypts and verifies the server's certificate by default. A development container has a
self-signed one, so its URL needs `TrustServerCertificate=yes` (never in production: it turns the
verification off). The failure names TLS and that setting, never the URL."""

import os

import pytest
from sqlalchemy import make_url
from sqlalchemy.exc import DBAPIError

from bast.cli import DatabaseUnreachable
from bast.database import Database
from bast.database.engine import TLS_HINT, tls_hint
from bast.errors import ConfigurationError
from bast.settings import Settings

ODBC_TLS_FAILURE = (
    "[08001] [Microsoft][ODBC Driver 18 for SQL Server]SSL Provider: [error:0A000086:SSL routines::"
    "certificate verify failed:self-signed certificate] (-1) (SQLDriverConnect)"
)


def test_a_certificate_failure_gets_the_hint() -> None:
    error = DBAPIError("connect", {}, Exception("08001", ODBC_TLS_FAILURE))
    assert tls_hint(error) == TLS_HINT
    assert "TrustServerCertificate=yes" in TLS_HINT and "TLS" in TLS_HINT and "production" in TLS_HINT
    assert tls_hint(DBAPIError("connect", {}, Exception("Login failed for user 'sa'"))) is None
    assert TLS_HINT in DatabaseUnreachable(error).message


@pytest.mark.skipif(
    make_url(os.environ.get("TEST_DATABASE_URL") or "sqlite://").get_backend_name() != "mssql", reason="needs SQL Server"
)
async def test_live_sql_server_without_trust_server_certificate_is_refused_with_the_hint() -> None:
    url = make_url(os.environ["TEST_DATABASE_URL"])
    query = {key: value for key, value in url.query.items() if key.lower() != "trustservercertificate"}
    database = Database(url.set(query=query).render_as_string(hide_password=False), Settings())
    try:
        with pytest.raises(ConfigurationError) as refused:
            await database.check_server()
    finally:
        await database.engine.dispose()
    assert TLS_HINT in str(refused.value)
    assert url.password is None or str(url.password) not in str(refused.value)
