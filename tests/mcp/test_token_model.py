"""The `McpToken` model and the material of a personal MCP token."""

import re
from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest

from bast._context import context, system
from bast.auth import User, decode_access_claims, hash_password, new_api_key, parse_api_key
from bast.auth.tokens import hash_token
from bast.database import Database
from bast.errors import InvalidInput, Unauthenticated
from bast.mcp.tokens import MCP_TOKEN_HEAD, McpToken, new_mcp_token, parse_mcp_token
from bast.models import registry
from bast.organizations import Organization
from bast.serialization import dumps, to_jsonable
from tests.conftest import ALL_FEATURES

SYSTEM = system("test")
SHAPE = re.compile(r"bast_mcp_[A-Za-z0-9]{8}_[A-Za-z0-9]{32}")


def test_new_token_shape() -> None:
    plaintext, prefix, secret_hash = new_mcp_token()
    assert MCP_TOKEN_HEAD == "bast_mcp"
    assert SHAPE.fullmatch(plaintext)
    assert parse_mcp_token(plaintext) == prefix
    assert secret_hash == hash_token(plaintext)


def test_token_is_not_an_api_key_or_access_token() -> None:
    plaintext, _, _ = new_mcp_token()
    assert parse_api_key(plaintext) is None
    with pytest.raises(Unauthenticated):
        decode_access_claims(plaintext)
    api_key, _, _ = new_api_key()
    assert parse_mcp_token(api_key) is None


@pytest.mark.parametrize(
    "mutate",
    [
        lambda t: t.replace("bast_mcp_", "bast_mcq_", 1),
        lambda t: t.replace("bast_mcp_", "bast_mcp_x", 1)[:-1],  # a longer prefix, a shorter secret
        lambda t: t[:-1] + "_",
        lambda t: t + " ",
        lambda t: " " + t,
        lambda t: t.replace("bast_mcp_", "bast_", 1),
    ],
)
def test_parse_refuses_near_misses(mutate: object) -> None:
    plaintext, _, _ = new_mcp_token()
    assert parse_mcp_token(mutate(plaintext)) is None  # type: ignore[operator]


@pytest.fixture
async def mcp_database(database: Database) -> AsyncIterator[Database]:
    """The `database` fixture with the `mcp` feature on too, so the table of the token exists."""
    registry.configure(features=frozenset((*ALL_FEATURES, "mcp")))
    async with database.engine.begin() as conn:
        await conn.run_sync(registry.metadata.create_all)
    yield database


async def _owner() -> tuple[int, int]:
    async with context(actor=SYSTEM, org=None):
        user = User(email="a@example.com", password_hash=hash_password("correct horse battery"), name="A")
        await user.save()
        org = Organization(name="Acme", slug="acme")
        await org.save()
        return user.id, org.id


async def test_model_round_trip(mcp_database: Database) -> None:
    user_id, org_id = await _owner()
    expires = datetime(2031, 5, 6, 7, 8, 9, 123456, tzinfo=UTC)
    _, prefix, secret_hash = new_mcp_token()
    async with context(actor=SYSTEM, org=None):
        saved = McpToken(
            user_id=user_id, organization_id=org_id, name="laptop", prefix=prefix, secret_hash=secret_hash, expires_at=expires
        )
        await saved.save()
        loaded = await McpToken.find_or_fail(saved.id)
        assert loaded.expires_at == expires
        assert loaded.expires_at is not None and loaded.expires_at.microsecond == 123456
        assert loaded.expires_at.utcoffset() is not None and loaded.expires_at.utcoffset().total_seconds() == 0  # type: ignore[union-attr]
        assert loaded.secret_hash == secret_hash  # stored, but never in the output
        assert "secret_hash" not in McpToken.output_model().model_fields
        assert "secret_hash" not in to_jsonable(loaded)
        assert secret_hash.encode() not in dumps(loaded)


async def test_prefix_is_unique(mcp_database: Database) -> None:
    user_id, org_id = await _owner()
    _, prefix, secret_hash = new_mcp_token()
    async with context(actor=SYSTEM, org=None):
        await McpToken(user_id=user_id, organization_id=org_id, name="one", prefix=prefix, secret_hash=secret_hash).save()
    with pytest.raises(InvalidInput):
        async with context(actor=SYSTEM, org=None):
            await McpToken(
                user_id=user_id, organization_id=org_id, name="two", prefix=prefix, secret_hash=secret_hash
            ).save()


def test_model_exists_only_with_auth_and_mcp() -> None:
    registry.configure(features=frozenset(ALL_FEATURES))
    assert "bast_mcp_tokens" not in registry.metadata.tables
    registry.configure(features=frozenset((*ALL_FEATURES, "mcp")))
    assert "bast_mcp_tokens" in registry.metadata.tables
    registry.configure(features=frozenset({"database", "mcp"}))
    assert "bast_mcp_tokens" not in registry.metadata.tables
