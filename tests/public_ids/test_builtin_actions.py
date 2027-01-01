"""Bast's own actions with public ids: API keys, members, invitations, registration, notifications and personal
MCP tokens answer every id as a public id, take one where they name a record, refuse a guessed integer, and
answer no primary key of any table."""

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

import bast.mcp.actions  # noqa: F401  # pyright: ignore[reportUnusedImport]  # registered once, outside any test's snapshot
import bast.notifications.actions  # noqa: F401  # pyright: ignore[reportUnusedImport]
from bast._context import context
from bast.auth import User, hash_password
from bast.organizations import Membership
from bast.notifications.models import InAppNotification
from tests.auth.test_auth_actions import outbox, token_in
from tests.conftest import ALL_FEATURES
from tests.support.public_ids import SYSTEM, Member, every_pk, http_client, ints_in, make_member, public_shop, uid

PASSWORD = "correct horse battery"


@pytest.fixture
async def client(tmp_path: Path) -> AsyncIterator[httpx.AsyncClient]:
    async with public_shop(tmp_path, (*ALL_FEATURES, "mcp", "notifications"), mail_mailer="memory") as app:
        async with http_client(app) as c:
            yield c


async def _post(client: httpx.AsyncClient, path: str, member: Member | None, **body: Any) -> httpx.Response:
    return await client.post(f"/api{path}", json=body, headers={} if member is None else member.headers)


async def _no_pk(*answers: Any) -> None:
    leaked = ints_in(list(answers)) & await every_pk()
    assert leaked == set(), answers


async def test_api_keys_are_named_by_public_id(client: httpx.AsyncClient) -> None:
    owner = await make_member("owner@shop.io")
    created = (await _post(client, "/auth/api-keys", owner, name="ci", role="admin")).json()
    listed = (await _post(client, "/auth/api-keys/list", owner)).json()
    assert [key["id"] for key in listed] == [created["id"]] and listed[0]["organization_id"] == owner.org_uid
    guessed = await _post(client, "/auth/api-keys/revoke", owner, id=1)
    assert guessed.status_code == 422
    rotated = (await _post(client, "/auth/api-keys/rotate", owner, id=created["id"])).json()
    assert rotated["id"] != created["id"] and len(rotated["id"]) == 36
    other = await make_member("other@shop.io")
    foreign = await _post(client, "/auth/api-keys/revoke", other, id=rotated["id"])
    unknown = await _post(client, "/auth/api-keys/revoke", owner, id="0b7e9a1c-2d3e-4f5a-8b9c-0d1e2f3a4b5c")
    assert foreign.status_code == unknown.status_code == 404 and foreign.json() == unknown.json()
    revoked = await _post(client, "/auth/api-keys/revoke", owner, id=rotated["id"])
    assert revoked.status_code == 200, revoked.text
    await _no_pk(created, listed, rotated, guessed.json(), foreign.json())


async def test_registering_answers_the_organizations_public_id(client: httpx.AsyncClient) -> None:
    registered = await _post(
        client, "/auth/register", None, email="new@shop.io", password=PASSWORD, name="New", organization_name="New Co"
    )
    assert registered.status_code == 200, registered.text
    body = registered.json()
    assert isinstance(body["organization_id"], str) and len(body["organization_id"]) == 36
    await _no_pk(body)


async def test_members_and_invitations_are_named_by_public_id(client: httpx.AsyncClient) -> None:
    owner = await make_member("owner@shop.io")
    invited = (await _post(client, "/auth/invitations", owner, email="friend@shop.io", role="member")).json()
    assert len(invited["id"]) == 36
    token = token_in(outbox()[-1].text or "")
    edited = await _post(client, "/auth/invitations/edit", owner, invitation_id=invited["id"], role="editor")
    assert (edited.status_code, edited.json()) == (200, {"ok": True, "role": "editor"})
    assert (await _post(client, "/auth/invitations/edit", owner, invitation_id=1, role="viewer")).status_code == 422
    accepted = (await _post(client, "/auth/invitations/accept", None, token=token, password=PASSWORD, name="Friend")).json()
    assert accepted["organization_id"] == owner.org_uid
    members = (await _post(client, "/auth/members/list", owner)).json()
    assert members[0]["user_id"] == uid(owner.user)
    friend = members[1]["user_id"]
    guessed = await _post(client, "/auth/members/remove", owner, user_id=1)
    assert guessed.status_code == 422
    unknown = await _post(client, "/auth/members/remove", owner, user_id="0b7e9a1c-2d3e-4f5a-8b9c-0d1e2f3a4b5c")
    outsider = await make_member("outsider@shop.io")
    not_here = await _post(client, "/auth/members/remove", owner, user_id=uid(outsider.user))
    assert unknown.status_code == not_here.status_code == 404 and unknown.json() == not_here.json()
    removed = (await _post(client, "/auth/members/remove", owner, user_id=friend)).json()
    assert removed == {"ok": True, "user_id": friend}
    await _no_pk(invited, accepted, members, guessed.json(), unknown.json(), removed)


async def test_notifications_are_named_by_public_id_and_paged_by_a_sealed_cursor(client: httpx.AsyncClient) -> None:
    owner = await make_member("owner@shop.io")
    async with context(actor=SYSTEM, org=None):
        for title in ("one", "two", "three"):
            await InAppNotification(organization_id=owner.org.id, user_id=owner.user.id, kind="k", title=title, data={}).save()
    first = (await _post(client, "/notifications", owner, limit=2)).json()
    assert [n["title"] for n in first["items"]] == ["three", "two"]
    assert {n["organization_id"] for n in first["items"]} == {owner.org_uid}
    rest = (await _post(client, "/notifications", owner, before=first["next_before"])).json()
    assert [n["title"] for n in rest["items"]] == ["one"]
    guessed_cursor = await _post(client, "/notifications", owner, before=2)
    assert guessed_cursor.status_code == 422
    assert guessed_cursor.json()["error"]["details"] == {"before": [{"code": "cursor", "message": "Invalid cursor"}]}
    count = (await _post(client, "/notifications/unread-count", owner)).json()
    assert count == {"count": 3, "latest_id": first["items"][0]["id"]}
    marked = (await _post(client, "/notifications/read", owner, notification_id=first["items"][0]["id"])).json()
    assert marked["id"] == first["items"][0]["id"] and marked["read"] is True
    guessed = await _post(client, "/notifications/read", owner, notification_id=1)
    assert guessed.status_code == 422
    await _no_pk(first, rest, count["latest_id"], marked, guessed.json(), guessed_cursor.json())


async def test_personal_mcp_tokens_are_named_by_public_id(client: httpx.AsyncClient) -> None:
    owner = await make_member("owner@shop.io")
    response = await _post(client, "/auth/mcp-tokens", owner, name="laptop")
    assert response.status_code == 200, response.text
    created = response.json()
    assert len(created["id"]) == 36 and created["organization_id"] == owner.org_uid
    listed = (await _post(client, "/auth/mcp-tokens/list", owner)).json()
    assert [t["id"] for t in listed] == [created["id"]]
    assert (await _post(client, "/auth/mcp-tokens/revoke", owner, id=1)).status_code == 422
    revoked = await _post(client, "/auth/mcp-tokens/revoke", owner, id=created["id"])
    assert revoked.status_code == 200, revoked.text
    await _no_pk(created, listed)


async def test_graphql_types_the_builtin_ids_as_id(client: httpx.AsyncClient) -> None:
    owner = await make_member("owner@shop.io")
    item = "id organizationId kind title body data read readAt createdAt"  # every field, as the JSON answer had
    query = "{ notifications(limit: 1) { items { " + item + " } nextBefore } }"
    answer = (await client.post("/graphql", json={"query": query}, headers=owner.headers)).json()
    assert "errors" not in answer, answer
    created = await client.post(
        "/graphql", json={"query": 'mutation { createApiKey(name: "ci", role: "admin") { id name prefix role apiKey } }'}, headers=owner.headers
    )
    key = created.json()["data"]["createApiKey"]
    revoke = 'mutation($id: ID!) { revokeApiKey(id: $id) { ok } }'
    revoked = await client.post("/graphql", json={"query": revoke, "variables": {"id": key["id"]}}, headers=owner.headers)
    assert "errors" not in revoked.json(), revoked.json()
    await _no_pk(answer["data"], key)


async def test_assigning_a_role_names_the_user_by_public_id(tmp_path: Path) -> None:
    from bast.auth.models import User
    from bast.auth.passwords import hash_password
    from bast.auth.tokens import access_subject, issue_access_token

    async with public_shop(tmp_path, ("database", "auth")) as app, http_client(app) as client:
        async with context(actor=SYSTEM, org=None):
            owner = User(email="owner@shop.io", password_hash=hash_password(PASSWORD), name="Owner")
            clerk = User(email="clerk@shop.io", password_hash=hash_password(PASSWORD), name="Clerk")
            await owner.save()
            await clerk.save()
            from bast.auth.models import UserRole

            await UserRole(user_id=owner.id, role="owner").save()
        headers = {"Authorization": f"Bearer {issue_access_token(access_subject(owner))}"}
        assigned = await client.post("/api/auth/roles", json={"user_id": uid(clerk), "role": "member"}, headers=headers)
        assert assigned.status_code == 200, assigned.text
        assert assigned.json() == {"user_id": uid(clerk), "role": "member"}
        guessed = await client.post("/api/auth/roles", json={"user_id": clerk.id, "role": "member"}, headers=headers)
        assert guessed.status_code == 422
        await _no_pk(assigned.json(), guessed.json())


async def test_suspending_names_the_member_by_public_id_and_refuses_them_by_the_organizations(
    client: httpx.AsyncClient,
) -> None:
    from bast.auth.tokens import access_subject, issue_access_token

    owner = await make_member("owner@shop.io")
    async with context(actor=SYSTEM, org=None):
        clerk = User(email="clerk@shop.io", password_hash=hash_password(PASSWORD), name="Clerk")
        await clerk.save()
        await Membership(user_id=clerk.id, organization_id=owner.org.id, role="admin").save()
    clerk_headers = {"Authorization": f"Bearer {issue_access_token(access_subject(clerk))}", "X-Organization": owner.org_uid}
    assert (await client.post("/api/auth/members/list", json={}, headers=clerk_headers)).status_code == 200

    guessed = await _post(client, "/auth/members/suspend", owner, user_id=clerk.id)
    assert guessed.status_code == 422
    suspended = await _post(client, "/auth/members/suspend", owner, user_id=uid(clerk))
    assert suspended.status_code == 200, suspended.text
    assert suspended.json() == {"ok": True, "user_id": uid(clerk), "status": "suspended"}
    members = (await _post(client, "/auth/members/list", owner)).json()
    assert {m["user_id"]: m["status"] for m in members}[uid(clerk)] == "suspended"

    refused = await client.post("/api/auth/members/list", json={}, headers=clerk_headers)  # the org by public id
    stranger = await make_member("stranger@shop.io")
    outsider = await client.post(
        "/api/auth/members/list", json={}, headers={**stranger.headers, "X-Organization": owner.org_uid}
    )
    assert refused.status_code == outsider.status_code and refused.json() == outsider.json()

    reinstated = (await _post(client, "/auth/members/reinstate", owner, user_id=uid(clerk))).json()
    assert reinstated == {"ok": True, "user_id": uid(clerk), "status": "active"}
    assert (await client.post("/api/auth/members/list", json={}, headers=clerk_headers)).status_code == 200
    await _no_pk(guessed.json(), suspended.json(), members, refused.json(), reinstated)



async def _seed_invitations(owner: Member, prefix: str, inviters: int) -> None:
    """`inviters` users, each the sender of one invitation in `owner`'s organization."""
    from bast.auth.tokens import new_opaque_token
    from bast.organizations import Invitation

    async with context(actor=SYSTEM, org=None):
        for n in range(inviters):
            sender = User(email=f"{prefix}{n}@shop.io", password_hash=hash_password(PASSWORD), name="Sender")
            await sender.save()
            await Invitation(
                organization_id=owner.org.id, email=f"{prefix}-guest{n}@shop.io", role="member",
                token_hash=new_opaque_token()[1], invited_by_id=sender.id,
            ).save()  # fmt: skip


async def _listed_with_statements(client: httpx.AsyncClient, owner: Member) -> tuple[list[Any], int]:
    from sqlalchemy import event

    from bast.database import get_database

    sent: list[str] = []

    def record(conn: Any, cursor: Any, statement: str, *_: Any) -> None:
        sent.append(statement)

    engine = get_database().engine.sync_engine
    event.listen(engine, "before_cursor_execute", record)
    try:
        listed = (await _post(client, "/auth/invitations/list", owner)).json()
    finally:
        event.remove(engine, "before_cursor_execute", record)
    return listed, len(sent)


async def test_the_invitation_list_names_each_inviter_by_public_id_in_statements_that_do_not_grow(
    client: httpx.AsyncClient,
) -> None:
    few, many = await make_member("few@shop.io"), await make_member("many@shop.io")
    await _seed_invitations(few, "few", 2)
    await _seed_invitations(many, "many", 7)
    few_listed, few_statements = await _listed_with_statements(client, few)
    many_listed, many_statements = await _listed_with_statements(client, many)
    assert (len(few_listed), len(many_listed)) == (2, 7)
    assert all(isinstance(row["invited_by"], str) and len(row["invited_by"]) == 36 for row in few_listed + many_listed)
    assert many_statements == few_statements  # one batch for the inviters, not one statement each
    await _no_pk(few_listed, many_listed)
