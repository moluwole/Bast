"""Accepting an invitation for an existing account takes its password as proof, so the endpoint is a
password-guessing door: the built-in limits for `accept_invitation` hold it (ClickUp 17tnw2bq3qq)."""

from datetime import UTC, datetime, timedelta

from bast._context import context
from bast.auth import User, hash_password, new_opaque_token
from bast.organizations import Invitation, Membership, Organization
from tests.support.rate_limits import FEATURES, PASSWORD, SYSTEM, Served

ALICE = "alice@example.com"
WITH_ORGANIZATIONS = (*FEATURES, "organizations", "mail")


async def test_wrong_password_guessing_is_limited_per_token(serve: Served) -> None:
    client = await serve(features=WITH_ORGANIZATIONS)
    plaintext, token_hash = new_opaque_token()
    async with context(actor=SYSTEM, org=None):
        org = Organization(name="Inviting Org", slug="inviting-org")
        await org.save()
        alice = User(email=ALICE, password_hash=hash_password(PASSWORD), name="Alice")
        await alice.save()
        await Invitation(
            organization_id=org.id,
            email=ALICE,
            role="admin",
            token_hash=token_hash,
            expires_at=datetime.now(UTC) + timedelta(days=1),
        ).save()
    guess = {"token": plaintext, "password": "not the right password"}

    first_ten = [await client.post("/api/auth/invitations/accept", json=guess) for _ in range(10)]
    assert [r.status_code for r in first_ten] == [422] * 10
    assert all("Incorrect password" in r.text for r in first_ten)
    refused = await client.post("/api/auth/invitations/accept", json=guess)
    assert refused.status_code == 429, refused.text
    assert refused.json()["error"]["code"] == "rate_limited"
    # Even the right password is held off, and nothing was spent or written.
    held = await client.post("/api/auth/invitations/accept", json={"token": plaintext, "password": PASSWORD})
    assert held.status_code == 429, held.text
    async with context(actor=SYSTEM, org=None):
        invitation = await Invitation.where(organization_id=org.id).first_or_fail()
        assert invitation.accepted_at is None
        assert await Membership.where(user_id=alice.id, organization_id=org.id).first() is None
