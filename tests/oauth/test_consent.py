"""The consent actions the app's frontend calls: read a pending sign-in request, approve it, deny it."""

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from bast import Bast
from bast._context import Context, context, system
from bast.audit import AuditEntry
from bast.auth import User, hash_password
from bast.auth.tokens import hash_token
from bast.oauth import CODE_TTL, OAuthRequest
from bast.oauth import consent as consent_module
from bast.oauth.material import new_request_key
from tests.support.oauth import APP_URL, FEATURES, PASSWORD, World, built, make_world, oauth_app

CLIENT_ID = "https://client.example/oauth/client.json"
REDIRECT = "https://client.example/callback?mode=x"
LOCAL_REDIRECT = "http://127.0.0.1:33418/callback"
SYSTEM = system("test")
NOT_FOUND = "Sign-in request not found or expired"


@pytest.fixture
async def app(tmp_path: Path, fresh_process: None) -> AsyncIterator[Bast]:
    async for ready in built(oauth_app(tmp_path)):
        yield ready


@pytest.fixture
async def client(app: Bast) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=APP_URL) as http:
        yield http


@pytest.fixture
async def world(app: Bast) -> World:
    return await make_world()


async def _pending(redirect_uri: str = REDIRECT, state: str | None = "xyz", **overrides: Any) -> str:
    key = new_request_key()
    fields: dict[str, Any] = {
        "key": key,
        "client_id": CLIENT_ID,
        "client_name": "Example client",
        "redirect_uri": redirect_uri,
        "state": state,
        "code_challenge": "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
        "expires_at": datetime.now(UTC) + timedelta(minutes=10),
    }
    fields.update(overrides)
    async with context(actor=SYSTEM, org=None):
        await OAuthRequest(**fields).save()
    return key


async def _row(key: str) -> OAuthRequest:
    async with context(actor=SYSTEM, org=None):
        row = await OAuthRequest.where(key=key).first()
    assert row is not None
    return row


async def _login(client: httpx.AsyncClient, email: str) -> dict[str, str]:
    r = await client.post("/api/auth/login", json={"email": email, "password": PASSWORD})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def _query(url: str) -> dict[str, list[str]]:
    return parse_qs(urlsplit(url).query)


async def test_read_shows_client(client: httpx.AsyncClient, world: World) -> None:
    ada = await _login(client, "ada@x.io")
    key = await _pending()
    r = await client.post("/api/oauth/requests/read", json={"request": key}, headers=ada)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body == {
        "client_name": "Example client",
        "client_id": CLIENT_ID,
        "redirect_scheme": "https",
        "redirect_host": "client.example",
        "localhost_only": False,
        "organizations": [{"id": world.org_a, "name": "A"}, {"id": world.org_b, "name": "B"}],
    }
    local = await _pending(redirect_uri=LOCAL_REDIRECT)
    r = await client.post("/api/oauth/requests/read", json={"request": local}, headers=ada)
    assert r.status_code == 200, r.text
    assert r.json()["localhost_only"] is True
    assert r.json()["redirect_host"] == "127.0.0.1"
    # Reading does not consume the request.
    assert (await _row(key)).decided_at is None


@pytest.mark.parametrize(
    ("redirect_uri", "scheme", "host"),
    [("com.example.app:/callback", "com.example.app", ""), ("Com.Example.App://callback", "com.example.app", "callback")],
)
async def test_read_shows_an_app_scheme(
    client: httpx.AsyncClient, world: World, redirect_uri: str, scheme: str, host: str
) -> None:
    # A reverse-domain redirect goes to an app on the person's device: the page names the app by its scheme.
    ada = await _login(client, "ada@x.io")
    r = await client.post(
        "/api/oauth/requests/read", json={"request": await _pending(redirect_uri=redirect_uri)}, headers=ada
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["redirect_scheme"], body["redirect_host"], body["localhost_only"]) == (scheme, host, False)


async def test_read_lists_only_own_organizations(client: httpx.AsyncClient, world: World) -> None:
    bo = await _login(client, "bo@x.io")
    r = await client.post("/api/oauth/requests/read", json={"request": await _pending()}, headers=bo)
    assert r.status_code == 200, r.text
    assert r.json()["organizations"] == [{"id": world.org_a, "name": "A"}]


async def test_approve_returns_redirect_with_code(client: httpx.AsyncClient, world: World) -> None:
    ada = await _login(client, "ada@x.io")
    key = await _pending()
    before = datetime.now(UTC)
    r = await client.post(
        "/api/oauth/requests/approve", json={"request": key, "organization_id": world.org_b}, headers=ada
    )
    assert r.status_code == 200, r.text
    redirect_to = r.json()["redirect_to"]
    assert set(r.json()) == {"redirect_to"}
    assert redirect_to.startswith("https://client.example/callback?mode=x&")
    query = _query(redirect_to)
    assert set(query) == {"mode", "code", "state", "iss"}
    assert query["state"] == ["xyz"] and query["iss"] == [APP_URL]
    code = query["code"][0]
    row = await _row(key)
    assert row.code_hash == hash_token(code)
    assert row.user_id == world.ada and row.organization_id == world.org_b
    assert row.decided_at is not None and row.decided_at >= before - timedelta(seconds=1)
    assert row.code_expires_at is not None
    assert abs((row.code_expires_at - row.decided_at).total_seconds() - CODE_TTL) < 2


async def test_approve_without_state(client: httpx.AsyncClient, world: World) -> None:
    ada = await _login(client, "ada@x.io")
    key = await _pending(state=None)
    r = await client.post(
        "/api/oauth/requests/approve", json={"request": key, "organization_id": world.org_a}, headers=ada
    )
    assert r.status_code == 200, r.text
    assert set(_query(r.json()["redirect_to"])) == {"mode", "code", "iss"}


async def test_state_is_encoded_for_the_client(client: httpx.AsyncClient, world: World) -> None:
    ada = await _login(client, "ada@x.io")
    state = "a&b=c d#e"
    r = await client.post("/api/oauth/requests/deny", json={"request": await _pending(state=state)}, headers=ada)
    assert r.status_code == 200, r.text
    redirect_to = r.json()["redirect_to"]
    assert "#" not in redirect_to and " " not in redirect_to
    assert _query(redirect_to)["state"] == [state]


async def test_deny_returns_access_denied(client: httpx.AsyncClient, world: World) -> None:
    ada = await _login(client, "ada@x.io")
    key = await _pending()
    r = await client.post("/api/oauth/requests/deny", json={"request": key}, headers=ada)
    assert r.status_code == 200, r.text
    query = _query(r.json()["redirect_to"])
    assert query == {"mode": ["x"], "error": ["access_denied"], "state": ["xyz"], "iss": [APP_URL]}
    row = await _row(key)
    assert row.decided_at is not None and row.code_hash is None


async def _approve(client: httpx.AsyncClient, headers: dict[str, str], key: str, org: int) -> httpx.Response:
    body = {"request": key, "organization_id": org}
    return await client.post("/api/oauth/requests/approve", json=body, headers=headers)


@pytest.mark.parametrize(
    "case",
    ["approve_twice", "approve_after_deny", "approve_after_expiry", "read_after_decided", "unknown_key", "not_a_member"],
)
async def test_refusals(client: httpx.AsyncClient, world: World, case: str) -> None:
    ada = await _login(client, "ada@x.io")
    bo = await _login(client, "bo@x.io")
    key = await _pending()
    if case == "approve_twice":
        assert (await _approve(client, ada, key, world.org_a)).status_code == 200
        r = await _approve(client, ada, key, world.org_a)
    elif case == "approve_after_deny":
        assert (await client.post("/api/oauth/requests/deny", json={"request": key}, headers=ada)).status_code == 200
        r = await _approve(client, ada, key, world.org_a)
    elif case == "approve_after_expiry":
        async with context(actor=SYSTEM, org=None):
            row = await OAuthRequest.where(key=key).first()
            assert row is not None
            row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
            await row.save()
        r = await _approve(client, ada, key, world.org_a)
    elif case == "read_after_decided":
        assert (await _approve(client, ada, key, world.org_a)).status_code == 200
        r = await client.post("/api/oauth/requests/read", json={"request": key}, headers=ada)
    elif case == "unknown_key":
        r = await _approve(client, ada, new_request_key(), world.org_a)
    else:
        r = await _approve(client, bo, key, world.org_b)
        assert (r.status_code, r.json()["error"]["code"]) == (404, "organization_not_found"), r.text
        row = await _row(key)
        assert row.code_hash is None and row.decided_at is None and row.user_id is None
        # Still pending: Bo can approve it for an organization Bo is in.
        assert (await _approve(client, bo, key, world.org_a)).status_code == 200
        return
    assert r.status_code == 404, r.text
    assert NOT_FOUND in r.text
    if case in ("approve_after_deny", "approve_after_expiry"):
        assert (await _row(key)).code_hash is None


@pytest.mark.parametrize("second", ["approve", "deny"])
async def test_racing_decisions_have_one_winner(
    client: httpx.AsyncClient, world: World, monkeypatch: pytest.MonkeyPatch, second: str
) -> None:
    """Both found the request undecided before either claims it."""
    ada, key = await _login(client, "ada@x.io"), await _pending()
    barrier = asyncio.Barrier(2)
    found = consent_module._pending  # pyright: ignore[reportPrivateUsage]

    async def find_then_wait(ctx: Context, key: str) -> OAuthRequest:
        row = await found(ctx, key)
        await asyncio.wait_for(barrier.wait(), timeout=10)
        return row

    monkeypatch.setattr(consent_module, "_pending", find_then_wait)
    monkeypatch.setattr(consent_module, "locked_user_first", _no_lock)
    if second == "approve":
        other = _approve(client, ada, key, world.org_b)
    else:
        other = client.post("/api/oauth/requests/deny", json={"request": key}, headers=ada)
    answers = await asyncio.gather(_approve(client, ada, key, world.org_a), other)
    assert sorted(a.status_code for a in answers) == [200, 404], [a.text for a in answers]
    # The row is the winner's: its code, or a denial without one.
    winner = _query(next(a for a in answers if a.status_code == 200).json()["redirect_to"])
    row = await _row(key)
    if "code" in winner:
        assert row.code_hash == hash_token(winner["code"][0])
        assert row.organization_id == (world.org_a if answers[0].status_code == 200 else world.org_b)
    else:
        assert winner["error"] == ["access_denied"] and row.code_hash is None and row.user_id is None


async def _no_lock(ctx: Context, user_id: int) -> bool:
    """The two approvals run together up to the claim."""
    return True


async def test_unknown_expired_and_decided_read_alike(client: httpx.AsyncClient, world: World) -> None:
    ada = await _login(client, "ada@x.io")
    expired = await _pending(expires_at=datetime.now(UTC) - timedelta(seconds=1))
    decided = await _pending()
    assert (await client.post("/api/oauth/requests/deny", json={"request": decided}, headers=ada)).status_code == 200
    bodies: list[Any] = []
    for key in (new_request_key(), expired, decided):
        r = await client.post("/api/oauth/requests/read", json={"request": key}, headers=ada)
        assert r.status_code == 404, r.text
        bodies.append(r.json())
    assert bodies[0] == bodies[1] == bodies[2]
    r = await client.post("/api/oauth/requests/deny", json={"request": expired}, headers=ada)
    assert r.status_code == 404 and r.json() == bodies[0]


async def test_only_signed_in_users(client: httpx.AsyncClient, world: World) -> None:
    ada = await _login(client, "ada@x.io")
    created = await client.post(
        "/api/auth/api-keys", json={"name": "ci", "role": "owner"}, headers={**ada, "X-Organization": str(world.org_a)}
    )
    assert created.status_code == 200, created.text
    api_key = {"X-API-Key": created.json()["api_key"]}
    key = await _pending()
    for headers in ({}, api_key):
        for action, body in (
            ("read", {"request": key}),
            ("approve", {"request": key, "organization_id": world.org_a}),
            ("deny", {"request": key}),
        ):
            r = await client.post(f"/api/oauth/requests/{action}", json=body, headers=headers)
            assert r.status_code in (401, 403), (action, headers, r.text)
    row = await _row(key)
    assert row.decided_at is None and row.code_hash is None


async def test_approve_is_audited(client: httpx.AsyncClient, world: World) -> None:
    ada = await _login(client, "ada@x.io")
    key = await _pending()
    r = await _approve(client, ada, key, world.org_a)
    assert r.status_code == 200, r.text
    code = _query(r.json()["redirect_to"])["code"][0]
    async with context(actor=SYSTEM, org=None):
        entries = await AuditEntry.where(action="approve_authorization").get()
    assert len(entries) == 1
    entry = entries[0]
    assert entry.outcome == "succeeded" and entry.actor_type == "user" and entry.actor_id == str(world.ada)
    assert entry.organization_id == world.org_a  # where the owners of the chosen organization see it
    assert code not in json.dumps(entry.inputs)
    assert code not in json.dumps([e.inputs for e in await _all_entries()])


async def _all_entries() -> list[AuditEntry]:
    async with context(actor=SYSTEM, org=None):
        return await AuditEntry.query().get()


async def test_served_over_graphql(client: httpx.AsyncClient, world: World) -> None:
    ada = await _login(client, "ada@x.io")
    key = await _pending()
    query = "query($k: String!) { readAuthorization(request: $k) { clientName organizations { id name } } }"
    read = await client.post("/graphql", json={"query": query, "variables": {"k": key}}, headers=ada)
    assert read.status_code == 200, read.text
    assert "errors" not in read.json(), read.json()
    assert read.json()["data"]["readAuthorization"] == {
        "clientName": "Example client",
        "organizations": [{"id": world.org_a, "name": "A"}, {"id": world.org_b, "name": "B"}],
    }
    approve = await client.post(
        "/graphql",
        json={
            "query": "mutation($k: String!, $o: Int!) { approveAuthorization(request: $k, organizationId: $o) { redirectTo } }",
            "variables": {"k": key, "o": world.org_a},
        },
        headers=ada,
    )
    assert "errors" not in approve.json(), approve.json()
    assert "code" in _query(approve.json()["data"]["approveAuthorization"]["redirectTo"])


async def test_not_offered_as_tools() -> None:
    from bast.actions import registry

    for name in ("read_authorization", "approve_authorization", "deny_authorization"):
        spec = registry[name]
        assert not spec.tool and not spec.internal and spec.policy == "oauth.consent"


# --- without the `organizations` feature ---------------------------------------------------------


@pytest.fixture
async def plain_client(tmp_path: Path, fresh_process: None) -> AsyncIterator[httpx.AsyncClient]:
    features = tuple(f for f in FEATURES if f != "organizations")
    async for ready in built(oauth_app(tmp_path, features=features)):
        async with context(actor=SYSTEM, org=None):
            await User(email="ada@x.io", password_hash=hash_password(PASSWORD), name="Ada").save()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=ready), base_url=APP_URL) as http:
            yield http


async def test_without_organizations(plain_client: httpx.AsyncClient) -> None:
    ada = await _login(plain_client, "ada@x.io")
    key = await _pending()
    read = await plain_client.post("/api/oauth/requests/read", json={"request": key}, headers=ada)
    assert read.status_code == 200, read.text
    assert "organizations" not in read.json()
    approve = await plain_client.post("/api/oauth/requests/approve", json={"request": key}, headers=ada)
    assert approve.status_code == 200, approve.text
    assert "code" in _query(approve.json()["redirect_to"])
    row = await _row(key)
    assert row.organization_id is None and row.user_id is not None and row.code_hash is not None
