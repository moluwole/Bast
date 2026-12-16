import pytest

from bast import Settings
from bast.testing import TestClient


@pytest.fixture
def bast_settings(bast_settings: Settings) -> Settings:
    """Every access token this app issues is already expired."""
    return bast_settings.model_copy(update={"access_token_ttl": -1})


async def test_an_expired_token_is_refused(client: TestClient) -> None:
    ada = client.as_user(await client.users.create(email="ada@example.com", org="Acme"))

    refused = await ada.call("list_memos", via="rest")

    assert refused.failed_with("session_expired")
    assert refused.message == "Your session has expired; sign in again"
