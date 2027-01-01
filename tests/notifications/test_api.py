"""The in-app API: list, unread count, mark one read, mark all read, over REST and GraphQL, with organizations
off (the roleshop app) and on (the minishop app)."""

import os
import sys
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from bast import Bast, Settings, events
from bast import context as bast_context
from bast._context import system
from bast.auth import ApiKey, User, hash_password, issue_access_token, new_api_key
from bast.database import engine as bast_db
from bast.models import registry
from bast.notifications import NOTIFICATIONS_READ
from bast.notifications.models import InAppNotification
from bast.organizations import Membership, Organization
from tests.conftest import ALL_FEATURES

SECRET = SecretStr("notification-api-tests-secret-key-at-least-32-bytes")
SYSTEM = system("test")


def _url(tmp_path: Path, name: str) -> str:
    return os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/{name}.db"


async def _serve(app: Bast) -> AsyncIterator[httpx.AsyncClient]:
    engine = app.database.engine
    try:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.create_all)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
            yield c
    finally:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.drop_all)
        await engine.dispose()
        bast_db.reset()


@pytest.fixture
async def plain(tmp_path: Path, fresh_process: None) -> AsyncIterator[httpx.AsyncClient]:
    module = "tests.apps.roleshop"
    sys.modules.pop(module, None)
    app = Bast(
        modules=[module],
        features=["database", "auth", "notifications"],
        settings=Settings(database_url=_url(tmp_path, "notif_plain"), app_key=SECRET),
    )
    async for c in _serve(app):
        yield c


@pytest.fixture
async def tenant(tmp_path: Path, fresh_process: None) -> AsyncIterator[httpx.AsyncClient]:
    module = "tests.apps.minishop"
    sys.modules.pop(module, None)
    app = Bast(
        modules=[module],
        features=(*ALL_FEATURES, "notifications"),
        settings=Settings(database_url=_url(tmp_path, "notif_tenant"), app_key=SECRET),
    )
    async for c in _serve(app):
        yield c


async def _user(email: str) -> int:
    async with bast_context(actor=SYSTEM, org=None):
        user = User(email=email, password_hash=hash_password("pw"), name=email)
        await user.save()
        return user.id


def _bearer(user_id: int, org: int | None = None) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {issue_access_token(user_id)}"}
    if org is not None:
        headers["X-Organization"] = str(org)
    return headers


async def _add(user_id: int, title: str, *, org: int | None = None, read: bool = False, kind: str = "t.kind") -> int:
    async with bast_context(actor=SYSTEM, org=None):
        row = InAppNotification(organization_id=org, user_id=user_id, kind=kind, title=title, data={"n": title})
        if read:
            row.read_at = datetime(2020, 1, 1)
        await row.save()
        return row.id


async def _rows(user_id: int) -> dict[str, InAppNotification]:
    async with bast_context(actor=SYSTEM, org=None):
        return {row.title: row for row in await InAppNotification.where(user_id=user_id).get()}


async def _post(c: httpx.AsyncClient, path: str, headers: dict[str, str], body: dict[str, Any] | None = None) -> httpx.Response:
    return await c.post(f"/api{path}", json=body or {}, headers=headers)


# --- list ---------------------------------------------------------------------------------------


async def test_list_is_newest_first_with_the_public_shape(plain: httpx.AsyncClient) -> None:
    me = await _user("me@example.com")
    first = await _add(me, "one")
    second = await _add(me, "two", read=True)
    r = await _post(plain, "/notifications", _bearer(me))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["next_before"] is None
    assert [item["id"] for item in body["items"]] == [second, first]
    assert set(body["items"][0]) == {
        "id", "organization_id", "kind", "title", "body", "data", "read", "read_at", "created_at"
    }
    assert body["items"][0]["organization_id"] is None
    assert body["items"][0]["read"] is True and body["items"][0]["read_at"] is not None
    assert body["items"][1]["read"] is False and body["items"][1]["read_at"] is None
    assert body["items"][1]["data"] == {"n": "one"} and body["items"][1]["kind"] == "t.kind"


async def test_list_pages_with_limit_and_before(plain: httpx.AsyncClient) -> None:
    me = await _user("me@example.com")
    ids = [await _add(me, f"n{i}") for i in range(5)]
    r = await _post(plain, "/notifications", _bearer(me), {"limit": 2})
    page = r.json()
    assert [i["id"] for i in page["items"]] == [ids[4], ids[3]]
    assert page["next_before"] == ids[3]
    r = await _post(plain, "/notifications", _bearer(me), {"limit": 2, "before": page["next_before"]})
    page = r.json()
    assert [i["id"] for i in page["items"]] == [ids[2], ids[1]]
    assert page["next_before"] == ids[1]
    r = await _post(plain, "/notifications", _bearer(me), {"limit": 2, "before": page["next_before"]})
    page = r.json()
    assert [i["id"] for i in page["items"]] == [ids[0]]
    assert page["next_before"] is None


async def test_a_page_that_exactly_ends_the_list_has_no_next_cursor(plain: httpx.AsyncClient) -> None:
    me = await _user("me@example.com")
    for i in range(2):
        await _add(me, f"n{i}")
    page = (await _post(plain, "/notifications", _bearer(me), {"limit": 2})).json()
    assert len(page["items"]) == 2 and page["next_before"] is None


async def test_unread_only_hides_read_ones(plain: httpx.AsyncClient) -> None:
    me = await _user("me@example.com")
    await _add(me, "read", read=True)
    unread = await _add(me, "unread")
    page = (await _post(plain, "/notifications", _bearer(me), {"unread_only": True})).json()
    assert [i["id"] for i in page["items"]] == [unread]


@pytest.mark.parametrize("limit", [0, 101, -1])
async def test_limit_outside_1_to_100_is_422(plain: httpx.AsyncClient, limit: int) -> None:
    me = await _user("me@example.com")
    r = await _post(plain, "/notifications", _bearer(me), {"limit": limit})
    assert r.status_code == 422, r.text


async def test_list_shows_only_the_callers_rows(plain: httpx.AsyncClient) -> None:
    me = await _user("me@example.com")
    other = await _user("other@example.com")
    mine = await _add(me, "mine")
    await _add(other, "theirs")
    page = (await _post(plain, "/notifications", _bearer(me))).json()
    assert [i["id"] for i in page["items"]] == [mine]


# --- count --------------------------------------------------------------------------------------


async def test_unread_count(plain: httpx.AsyncClient) -> None:
    me = await _user("me@example.com")
    other = await _user("other@example.com")
    await _add(me, "a")
    await _add(me, "b")
    await _add(me, "c", read=True)
    await _add(other, "d")
    r = await _post(plain, "/notifications/unread-count", _bearer(me))
    latest = max((await _rows(me)).values(), key=lambda row: row.id).id  # read or not
    assert r.status_code == 200 and r.json() == {"count": 2, "latest_id": latest}


async def test_unread_count_with_no_notifications_has_no_latest_id(plain: httpx.AsyncClient) -> None:
    me = await _user("me@example.com")
    assert (await _post(plain, "/notifications/unread-count", _bearer(me))).json() == {"count": 0, "latest_id": None}


async def test_latest_id_changes_when_a_notification_arrives_even_if_the_count_does_not(plain: httpx.AsyncClient) -> None:
    me = await _user("me@example.com")
    await _add(me, "a")
    before = (await _post(plain, "/notifications/unread-count", _bearer(me))).json()
    await _post(plain, "/notifications/read-all", _bearer(me))
    newer = await _add(me, "b")
    after = (await _post(plain, "/notifications/unread-count", _bearer(me))).json()
    assert before["count"] == after["count"] == 1
    assert after["latest_id"] == newer != before["latest_id"]


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/notifications", {"before": 2**63}),
        ("/notifications", {"before": 0}),
        ("/notifications/read", {"notification_id": 2**63}),
        ("/notifications/read", {"notification_id": 0}),
    ],
)
async def test_ids_outside_1_to_the_64_bit_maximum_are_422(plain: httpx.AsyncClient, path: str, body: dict[str, Any]) -> None:
    me = await _user("me@example.com")
    r = await _post(plain, path, _bearer(me), body)
    assert r.status_code == 422, r.text
    assert r.json()["error"]["code"] == "validation_error"


async def test_the_largest_id_is_accepted(plain: httpx.AsyncClient) -> None:
    me = await _user("me@example.com")
    assert (await _post(plain, "/notifications", _bearer(me), {"before": 2**63 - 1})).status_code == 200
    assert (await _post(plain, "/notifications/read", _bearer(me), {"notification_id": 2**63 - 1})).status_code == 404


# --- mark one -----------------------------------------------------------------------------------


async def test_mark_one_read_is_idempotent_and_keeps_the_first_read_at(plain: httpx.AsyncClient) -> None:
    me = await _user("me@example.com")
    nid = await _add(me, "a")
    r = await _post(plain, "/notifications/read", _bearer(me), {"notification_id": nid})
    assert r.status_code == 200, r.text
    first = r.json()
    assert first["id"] == nid and first["read"] is True and first["read_at"] is not None
    again = (await _post(plain, "/notifications/read", _bearer(me), {"notification_id": nid})).json()
    assert again["read_at"] == first["read_at"]
    assert (await _post(plain, "/notifications/unread-count", _bearer(me))).json() == {"count": 0, "latest_id": nid}
    assert (await _rows(me))["a"].read_at is not None


async def test_mark_one_returns_the_stored_read_at_without_reading_the_row_again(plain: httpx.AsyncClient) -> None:
    from sqlalchemy import event as sa_event
    from sqlalchemy.engine import Engine

    me = await _user("me@example.com")
    nid = await _add(me, "a")
    statements: list[str] = []

    def record(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        if "in_app_notifications" in statement:
            statements.append(statement.split(None, 1)[0].upper())

    sa_event.listen(Engine, "before_cursor_execute", record)
    try:
        out = (await _post(plain, "/notifications/read", _bearer(me), {"notification_id": nid})).json()
    finally:
        sa_event.remove(Engine, "before_cursor_execute", record)
    assert statements == ["SELECT", "UPDATE"]
    stored = (await _rows(me))["a"].read_at
    assert stored is not None and out["read_at"] is not None
    assert datetime.fromisoformat(out["read_at"].replace("Z", "+00:00")) == stored


async def test_marking_an_already_read_one_keeps_its_old_read_at(plain: httpx.AsyncClient) -> None:
    me = await _user("me@example.com")
    nid = await _add(me, "a", read=True)
    out = (await _post(plain, "/notifications/read", _bearer(me), {"notification_id": nid})).json()
    assert out["read_at"].startswith("2020-01-01")


async def test_another_users_id_and_a_missing_id_are_both_404(plain: httpx.AsyncClient) -> None:
    me = await _user("me@example.com")
    other = await _user("other@example.com")
    theirs = await _add(other, "theirs")
    a = await _post(plain, "/notifications/read", _bearer(me), {"notification_id": theirs})
    b = await _post(plain, "/notifications/read", _bearer(me), {"notification_id": theirs + 1000})
    assert a.status_code == 404 and b.status_code == 404
    assert a.json() == b.json()
    assert (await _rows(other))["theirs"].read_at is None


# --- mark all -----------------------------------------------------------------------------------


async def test_mark_all_reads_only_the_callers_unread_rows(plain: httpx.AsyncClient) -> None:
    me = await _user("me@example.com")
    other = await _user("other@example.com")
    await _add(me, "a")
    await _add(me, "b")
    await _add(me, "c", read=True)
    await _add(other, "d")
    r = await _post(plain, "/notifications/read-all", _bearer(me))
    assert r.status_code == 200 and r.json() == {"updated": 2}
    mine = await _rows(me)
    assert all(row.read_at is not None for row in mine.values())
    assert mine["c"].read_at is not None and mine["c"].read_at.year == 2020
    assert (await _rows(other))["d"].read_at is None
    assert (await _post(plain, "/notifications/read-all", _bearer(me))).json() == {"updated": 0}


# --- who may call -------------------------------------------------------------------------------


async def test_anonymous_is_refused(plain: httpx.AsyncClient) -> None:
    r = await plain.post("/api/notifications", json={})
    assert r.status_code == 403, r.text


async def _api_key() -> str:
    async with bast_context(actor=SYSTEM, org=None):
        org = Organization(name="A", slug="a")
        await org.save()
        key, prefix, secret_hash = new_api_key()
        await ApiKey(name="ci", prefix=prefix, secret_hash=secret_hash, role="agent", organization_id=org.id).save()
        return key


async def test_an_api_key_is_403(tenant: httpx.AsyncClient) -> None:
    key = await _api_key()
    for path, body in (
        ("/notifications", {}),
        ("/notifications/unread-count", {}),
        ("/notifications/read-all", {}),
        ("/notifications/read", {"notification_id": 1}),
    ):
        r = await tenant.post(f"/api{path}", json=body, headers={"X-API-Key": key})
        assert r.status_code == 403, (path, r.text)


# --- organizations ------------------------------------------------------------------------------


@dataclass
class Orgs:
    user: int
    a: int
    b: int


@pytest.fixture
async def orgs(tenant: httpx.AsyncClient) -> Orgs:
    async with bast_context(actor=SYSTEM, org=None):
        a = Organization(name="A", slug="a")
        b = Organization(name="B", slug="b")
        await a.save()
        await b.save()
        user = User(email="m@example.com", password_hash=hash_password("pw"), name="M")
        await user.save()
        await Membership(user_id=user.id, organization_id=a.id, role="member").save()
        await Membership(user_id=user.id, organization_id=b.id, role="member").save()
        return Orgs(user.id, a.id, b.id)


async def test_with_organizations_a_request_sees_its_organization_and_personal_rows(
    tenant: httpx.AsyncClient, orgs: Orgs
) -> None:
    in_a = await _add(orgs.user, "in-a", org=orgs.a)
    await _add(orgs.user, "in-b", org=orgs.b)
    personal = await _add(orgs.user, "personal")
    page = (await _post(tenant, "/notifications", _bearer(orgs.user, orgs.a))).json()
    assert [i["id"] for i in page["items"]] == [personal, in_a]
    assert (await _post(tenant, "/notifications/unread-count", _bearer(orgs.user, orgs.a))).json() == {
        "count": 2,
        "latest_id": personal,
    }
    assert [i["organization_id"] for i in page["items"]] == [None, orgs.a]


async def test_a_request_without_an_organization_sees_only_personal_rows(tenant: httpx.AsyncClient, orgs: Orgs) -> None:
    await _add(orgs.user, "in-a", org=orgs.a)
    personal = await _add(orgs.user, "personal")
    r = await _post(tenant, "/notifications", _bearer(orgs.user))
    assert r.status_code == 200, r.text
    assert [i["id"] for i in r.json()["items"]] == [personal]


async def test_a_row_of_another_organization_is_404_to_mark(tenant: httpx.AsyncClient, orgs: Orgs) -> None:
    in_b = await _add(orgs.user, "in-b", org=orgs.b)
    r = await _post(tenant, "/notifications/read", _bearer(orgs.user, orgs.a), {"notification_id": in_b})
    assert r.status_code == 404
    assert (await _rows(orgs.user))["in-b"].read_at is None


async def test_mark_all_with_organizations_touches_only_the_visible_rows(tenant: httpx.AsyncClient, orgs: Orgs) -> None:
    await _add(orgs.user, "in-a", org=orgs.a)
    await _add(orgs.user, "in-b", org=orgs.b)
    await _add(orgs.user, "personal")
    r = await _post(tenant, "/notifications/read-all", _bearer(orgs.user, orgs.a))
    assert r.json() == {"updated": 2}
    rows = await _rows(orgs.user)
    assert rows["in-a"].read_at is not None and rows["personal"].read_at is not None
    assert rows["in-b"].read_at is None
    r = await _post(tenant, "/notifications/read-all", _bearer(orgs.user))  # no organization: personal only
    assert r.json() == {"updated": 0}
    await _add(orgs.user, "personal-2")
    assert (await _post(tenant, "/notifications/read-all", _bearer(orgs.user))).json() == {"updated": 1}
    assert (await _rows(orgs.user))["in-b"].read_at is None


# --- the read event -----------------------------------------------------------------------------


@pytest.fixture
def seen() -> list[dict[str, Any]]:
    payloads: list[dict[str, Any]] = []

    @events.on(NOTIFICATIONS_READ)
    async def _record(payload: dict[str, Any]) -> None:
        payloads.append(payload)

    return payloads


async def test_marking_one_emits_the_read_event_once_with_the_id(plain: httpx.AsyncClient, seen: list[dict[str, Any]]) -> None:
    me = await _user("me@example.com")
    nid = await _add(me, "a")
    await _post(plain, "/notifications/read", _bearer(me), {"notification_id": nid})
    assert seen == [{"user_id": me, "organization_id": None, "ids": [nid]}]
    await _post(plain, "/notifications/read", _bearer(me), {"notification_id": nid})  # nothing changed
    assert len(seen) == 1


async def test_marking_all_emits_the_read_event_only_if_something_changed(
    plain: httpx.AsyncClient, seen: list[dict[str, Any]]
) -> None:
    me = await _user("me@example.com")
    await _post(plain, "/notifications/read-all", _bearer(me))
    assert seen == []
    await _add(me, "a")
    await _post(plain, "/notifications/read-all", _bearer(me))
    assert seen == [{"user_id": me, "organization_id": None, "all": True}]


async def test_the_event_names_the_organization(tenant: httpx.AsyncClient, orgs: Orgs, seen: list[dict[str, Any]]) -> None:
    await _add(orgs.user, "in-a", org=orgs.a)
    await _post(tenant, "/notifications/read-all", _bearer(orgs.user, orgs.a))
    assert seen == [{"user_id": orgs.user, "organization_id": orgs.a, "all": True}]


# --- GraphQL ------------------------------------------------------------------------------------


async def _gql(c: httpx.AsyncClient, query: str, headers: dict[str, str], variables: dict[str, Any] | None = None) -> dict[str, Any]:
    r = await c.post("/graphql", json={"query": query, "variables": variables or {}}, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


async def test_graphql_queries_and_mutations(plain: httpx.AsyncClient) -> None:
    me = await _user("me@example.com")
    one = await _add(me, "a")
    two = await _add(me, "b")
    headers = _bearer(me)
    data = await _gql(plain, "{ notificationsUnreadCount { count latestId } }", headers)
    assert data["data"]["notificationsUnreadCount"] == {"count": 2, "latestId": two}
    data = await _gql(
        plain, "query($l: Int) { notifications(limit: $l) { items { id title read } nextBefore } }", headers, {"l": 1}
    )
    page = data["data"]["notifications"]
    assert len(page["items"]) == 1 and page["items"][0]["title"] == "b" and page["nextBefore"] is not None
    data = await _gql(plain, "{ notifications(unreadOnly: true, limit: 20) { items { title } } }", headers)
    assert [item["title"] for item in data["data"]["notifications"]["items"]] == ["b", "a"]
    data = await _gql(
        plain, "mutation($i: Int!) { markNotificationRead(notificationId: $i) { id read } }", headers, {"i": one}
    )
    assert data["data"]["markNotificationRead"]["id"] == one and data["data"]["markNotificationRead"]["read"] is True
    data = await _gql(plain, "mutation { markAllNotificationsRead { updated } }", headers)
    assert data["data"]["markAllNotificationsRead"] == {"updated": 1}


async def test_graphql_refuses_an_api_key(tenant: httpx.AsyncClient) -> None:
    key = await _api_key()
    data = await _gql(tenant, "{ notificationsUnreadCount { count } }", {"X-API-Key": key})
    assert data.get("errors")


async def test_graphql_an_invisible_id_is_not_found(plain: httpx.AsyncClient) -> None:
    me = await _user("me@example.com")
    other = await _user("other@example.com")
    theirs = await _add(other, "theirs")
    data = await _gql(
        plain, "mutation($i: Int!) { markNotificationRead(notificationId: $i) { id } }", _bearer(me), {"i": theirs}
    )
    payload: dict[str, Any] = data["data"] or {}
    assert [e["extensions"]["code"] for e in data["errors"]] == ["not_found"] and not any(payload.values())
    assert (await _rows(other))["theirs"].read_at is None


@pytest.mark.parametrize("limit", [0, 101])
async def test_graphql_limit_outside_1_to_100_is_an_error(plain: httpx.AsyncClient, limit: int) -> None:
    me = await _user("me@example.com")
    data = await _gql(plain, "query($l: Int) { notifications(limit: $l) { nextBefore } }", _bearer(me), {"l": limit})
    payload: dict[str, Any] = data["data"] or {}
    assert [e["extensions"]["code"] for e in data["errors"]] == ["validation_error"] and not any(payload.values())


async def test_a_user_who_left_the_organization_is_refused_with_its_header(tenant: httpx.AsyncClient, orgs: Orgs) -> None:
    await _add(orgs.user, "in-a", org=orgs.a)
    async with bast_context(actor=SYSTEM, org=None):
        membership = await Membership.where(user_id=orgs.user, organization_id=orgs.a).first_or_fail()
        await membership.delete()
    r = await _post(tenant, "/notifications", _bearer(orgs.user, orgs.a))
    assert r.status_code == 403, r.text
