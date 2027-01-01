"""The invitation actions over REST (design 17tnw2buww3, 3.8): a resend inside the cooldown is `503` with a
`Retry-After` header of the seconds left, an id of another organization is `404` "Invitation not found", and the
list answers each invitation's delivery state."""

from collections.abc import AsyncGenerator
from pathlib import Path

import pytest

from bast import Bast
from bast.database import engine as bast_db
from bast.settings import Settings
from bast.testing import TestClient
from bast.testing.database import create_tables, drop_tables, test_database_url

FEATURES = ("database", "auth", "audit", "organizations", "mail")


@pytest.fixture
async def client(settings: Settings, tmp_path: Path, fresh_process: None) -> AsyncGenerator[TestClient]:
    configured = settings.model_copy(
        update={"database_url": test_database_url(tmp_path), "mail_mailer": "memory", "rate_limit_store": "memory"}
    )
    app = Bast(modules=[], features=FEATURES, settings=configured)
    engine = app.database.engine
    try:
        await create_tables(engine)
        async with TestClient(app) as running:
            yield running
    finally:
        try:
            await drop_tables(engine)
        finally:
            await engine.dispose()
            bast_db.reset()


async def test_resend_over_rest_is_503_with_retry_after_then_404_for_another_organization(client: TestClient) -> None:
    org = await client.orgs.create("Acme")
    owner = await client.users.create(email="owner@example.test", org=org, role="owner")
    acme = client.as_user(owner, org)
    invited = await acme.rest.post("/api/auth/invitations", json={"email": "new@example.test", "role": "member"})
    assert invited.status_code == 200, invited.text
    invitation_id = invited.json()["id"]

    busy = await acme.rest.post("/api/auth/invitations/resend", json={"invitation_id": invitation_id})
    assert busy.status_code == 503, busy.text
    assert 1 <= int(busy.headers["Retry-After"]) <= 60

    listed = await acme.rest.post("/api/auth/invitations/list", json={})
    assert listed.status_code == 200, listed.text
    [row] = listed.json()
    assert (row["id"], row["email"], row["delivery_status"]) == (invitation_id, "new@example.test", "sent")
    assert "token" not in row and "token_hash" not in row

    other = await client.orgs.create("Other")
    stranger = await client.users.create(email="stranger@example.test", org=other, role="owner")
    missing = await client.as_user(stranger, other).rest.post(
        "/api/auth/invitations/resend", json={"invitation_id": invitation_id}
    )
    assert missing.status_code == 404, missing.text
    assert "Invitation not found" in missing.text
