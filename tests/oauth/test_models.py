"""The `oauth` feature's token material and tables."""

import re
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from sqlalchemy import inspect
from sqlalchemy.engine import Connection

from bast import Bast
from bast.auth.tokens import decode_access_token, hash_token, parse_api_key
from bast.errors import Unauthenticated
from bast.oauth.material import (
    new_access_token,
    new_code,
    new_refresh_token,
    new_request_key,
    parse_access_token,
    parse_refresh_token,
)
from tests.support.oauth import FEATURES, built, oauth_app

TABLES = ("bast_oauth_requests", "bast_oauth_connections", "bast_oauth_tokens")


def test_token_formats() -> None:
    access, access_prefix, access_hash = new_access_token()
    refresh, refresh_prefix, refresh_hash = new_refresh_token()
    assert re.fullmatch(r"bast_oat_[A-Za-z0-9]{8}_[A-Za-z0-9]{32}", access)
    assert re.fullmatch(r"bast_ort_[A-Za-z0-9]{8}_[A-Za-z0-9]{32}", refresh)
    assert parse_access_token(access) == access_prefix
    assert parse_refresh_token(refresh) == refresh_prefix
    assert parse_access_token(refresh) is None
    assert parse_refresh_token(access) is None
    for token in (access, refresh):
        assert parse_api_key(token) is None
        with pytest.raises(Unauthenticated):
            decode_access_token(token)
    assert hash_token(access) == access_hash
    assert hash_token(refresh) == refresh_hash


def test_code_and_request_key() -> None:
    code, code_hash = new_code()
    assert hash_token(code) == code_hash
    assert new_code()[0] != code
    key = new_request_key()
    assert re.fullmatch(r"[A-Za-z0-9_-]{43}", key)
    assert new_request_key() != key


@pytest.fixture
async def app(tmp_path: Path, fresh_process: None) -> AsyncIterator[Bast]:
    async for ready in built(oauth_app(tmp_path)):
        yield ready


async def _columns(app: Bast) -> tuple[set[str], set[str]]:
    def read(conn: Connection) -> tuple[set[str], set[str]]:
        inspector = inspect(conn)
        return (
            set(inspector.get_table_names()),
            {column["name"] for column in inspector.get_columns("bast_oauth_connections")},
        )

    async with app.database.engine.connect() as conn:
        return await conn.run_sync(read)


async def test_tables_created_with_feature(app: Bast) -> None:
    tables, columns = await _columns(app)
    assert set(TABLES) <= tables
    assert {"user_id", "organization_id", "client_id", "client_name", "last_used_at"} <= columns


async def test_connection_has_no_organization_without_the_feature(tmp_path: Path, fresh_process: None) -> None:
    features = tuple(f for f in FEATURES if f != "organizations")
    async for app in built(oauth_app(tmp_path, features)):
        tables, columns = await _columns(app)
        assert set(TABLES) <= tables
        assert "organization_id" not in columns


async def test_rows_round_trip_and_hashes_are_hidden(app: Bast) -> None:
    from datetime import UTC, datetime

    from bast._context import context, system
    from bast.oauth import OAuthConnection, OAuthRequest, OAuthToken
    from tests.support.oauth import make_world

    world = await make_world()
    async with context(actor=system("test"), org=world.org_a):
        connection = OAuthConnection(
            user_id=world.ada, organization_id=world.org_a, client_id="https://c.example/c.json", client_name="C"
        )
        await connection.save()
        _, prefix, secret_hash = new_access_token()
        token = OAuthToken(
            connection_id=connection.id, kind="access", prefix=prefix, secret_hash=secret_hash, expires_at=datetime.now(UTC)
        )
        await token.save()
        assert token.id is not None
    for model, name in ((OAuthToken, "secret_hash"), (OAuthRequest, "code_hash")):
        assert model.__bast__.fields[name].hidden
