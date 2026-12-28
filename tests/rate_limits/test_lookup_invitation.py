"""Looking an invitation up is limited per client address on a counter of its own, and fails closed (17tnw2bwpbn)."""

from datetime import UTC, datetime, timedelta

from bast._context import context
from bast.auth import new_opaque_token
from bast.organizations import Invitation, Organization
from tests.support.rate_limits import FEATURES, SYSTEM, Served

WITH_ORGANIZATIONS = (*FEATURES, "organizations", "mail")
LOOKUP, ACCEPT = "/api/auth/invitations/lookup", "/api/auth/invitations/accept"


async def _token() -> str:
    plaintext, token_hash = new_opaque_token()
    async with context(actor=SYSTEM, org=None):
        org = Organization(name="Inviting Org", slug="inviting-org")
        await org.save()
        await Invitation(
            organization_id=org.id,
            email="new@example.com",
            role="member",
            token_hash=token_hash,
            expires_at=datetime.now(UTC) + timedelta(days=1),
        ).save()
    return plaintext


async def test_twenty_a_minute_per_address_without_spending_accepts_tries(serve: Served) -> None:
    client = await serve(features=WITH_ORGANIZATIONS)
    token = await _token()

    # Found or not, each call counts: the address is what is limited, not the token.
    found = [await client.post(LOOKUP, json={"token": token}) for _ in range(12)]
    assert [r.status_code for r in found] == [200] * 12
    guessed = [await client.post(LOOKUP, json={"token": f"guess-{i}"}) for i in range(8)]
    assert [r.status_code for r in guessed] == [422] * 8
    refused = await client.post(LOOKUP, json={"token": token})
    assert refused.status_code == 429, refused.text
    assert refused.json()["error"]["code"] == "rate_limited"
    assert int(refused.headers["Retry-After"]) >= 1

    accepted = await client.post(ACCEPT, json={"token": token, "password": "a long new password", "name": "New"})
    assert accepted.status_code == 200, accepted.text


async def test_a_store_that_is_down_refuses_the_lookup(serve: Served) -> None:
    client = await serve(
        features=WITH_ORGANIZATIONS,
        rate_limit_store="redis",
        redis_url="redis://127.0.0.1:1/0",
        rate_limit_fail="open",
    )
    refused = await client.post(LOOKUP, json={"token": await _token()})
    assert refused.status_code == 503, refused.text
    assert refused.json()["error"]["code"] == "busy"
    assert "Inviting Org" not in refused.text
