"""`POST /oauth/token`: the authorization-code exchange (with PKCE) and rotating refresh tokens."""

import asyncio
import base64
import hashlib
import json
import secrets
from collections.abc import AsyncIterator, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import pytest

from bast import Bast
from bast._context import Context, context, system
from bast.audit import AuditEntry
from bast.auth import User, hash_password
from bast.auth.tokens import hash_token
from bast.oauth import ACCESS_TOKEN_TTL, AUTHORIZE_PATH, REQUEST_TTL, TOKEN_PATH, OAuthConnection, OAuthRequest, OAuthToken
from bast.oauth import clients
from bast.oauth import token as token_module
from bast.oauth.clients import set_fetch
from bast.oauth.material import parse_access_token, parse_refresh_token
from bast.organizations import Membership
from tests.support.oauth import APP_URL, CONSENT_URL, FEATURES, PASSWORD, World, built, make_world, oauth_app

CLIENT_ID = "https://client.example/oauth/client.json"
REDIRECT = "https://client.example/callback"
OTHER_REDIRECT = "https://client.example/other"
RESOURCE = f"{APP_URL}/mcp"
SYSTEM = system("test")


async def _document(url: str) -> tuple[int, Mapping[str, str], bytes]:
    body = {"client_id": url, "client_name": "Example client", "redirect_uris": [REDIRECT, OTHER_REDIRECT]}
    return 200, {"cache-control": "no-store"}, json.dumps(body).encode()


@pytest.fixture(autouse=True)
def documents() -> Iterator[None]:
    clients.clear_cache()
    set_fetch(_document)
    yield
    set_fetch(None)
    clients.clear_cache()


@pytest.fixture
async def app(tmp_path: Path, fresh_process: None) -> AsyncIterator[Bast]:
    async for ready in built(oauth_app(tmp_path)):
        yield ready


@pytest.fixture
async def http(app: Bast) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=APP_URL) as client:
        yield client


@pytest.fixture
async def world(app: Bast) -> World:
    return await make_world()


def _challenge(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


@dataclass
class Grant:
    code: str
    verifier: str
    key: str


async def _login(http: httpx.AsyncClient, email: str) -> dict[str, str]:
    r = await http.post("/api/auth/login", json={"email": email, "password": PASSWORD})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


async def _grant(http: httpx.AsyncClient, organization_id: int | None, email: str = "ada@x.io") -> Grant:
    """The full browser flow: authorize, then the person approves on the consent page; the client's code."""
    verifier = secrets.token_urlsafe(48)
    query = {
        "response_type": "code",
        "client_id": CLIENT_ID,
        "redirect_uri": REDIRECT,
        "code_challenge": _challenge(verifier),
        "code_challenge_method": "S256",
        "state": "xyz",
        "resource": RESOURCE,
    }
    r = await http.get(f"{AUTHORIZE_PATH}?{urlencode(query)}", follow_redirects=False)
    assert r.status_code == 302, r.text
    location = r.headers["location"]
    assert location.startswith(CONSENT_URL)
    key = parse_qs(urlsplit(location).query)["request"][0]
    body: dict[str, Any] = {"request": key}
    if organization_id is not None:
        body["organization_id"] = organization_id
    approved = await http.post("/api/oauth/requests/approve", json=body, headers=await _login(http, email))
    assert approved.status_code == 200, approved.text
    redirect_to: str = approved.json()["redirect_to"]
    code = parse_qs(urlsplit(redirect_to).query)["code"][0]
    return Grant(code, verifier, key)


def _exchange_form(grant: Grant, **overrides: str | None) -> dict[str, str]:
    form: dict[str, str | None] = {
        "grant_type": "authorization_code",
        "code": grant.code,
        "redirect_uri": REDIRECT,
        "client_id": CLIENT_ID,
        "code_verifier": grant.verifier,
        "resource": RESOURCE,
    }
    form.update(overrides)
    return {k: v for k, v in form.items() if v is not None}


async def _post(http: httpx.AsyncClient, form: Mapping[str, str] | str | bytes) -> httpx.Response:
    content = form if isinstance(form, str | bytes) else urlencode(form)
    return await http.post(
        TOKEN_PATH, content=content, headers={"Content-Type": "application/x-www-form-urlencoded"}
    )


async def _refresh(http: httpx.AsyncClient, refresh_token: str, client_id: str = CLIENT_ID) -> httpx.Response:
    return await _post(http, {"grant_type": "refresh_token", "refresh_token": refresh_token, "client_id": client_id})


async def _tokens() -> list[OAuthToken]:
    async with context(actor=SYSTEM, org=None):
        return await OAuthToken.query().get()


async def _connections() -> list[OAuthConnection]:
    async with context(actor=SYSTEM, org=None):
        return await OAuthConnection.query().get()


def _assert_error(r: httpx.Response, code: str) -> None:
    assert r.status_code == 400, r.text
    assert r.json() == {"error": code}
    assert r.headers["cache-control"] == "no-store"
    assert r.headers["pragma"] == "no-cache"


async def test_code_exchange(http: httpx.AsyncClient, world: World) -> None:
    grant = await _grant(http, world.org_b)
    r = await _post(http, _exchange_form(grant))
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body) == {"access_token", "token_type", "expires_in", "refresh_token"}
    assert body["token_type"] == "Bearer" and body["expires_in"] == ACCESS_TOKEN_TTL == 3600
    access_prefix = parse_access_token(body["access_token"])
    refresh_prefix = parse_refresh_token(body["refresh_token"])
    assert access_prefix is not None and refresh_prefix is not None
    (connection,) = await _connections()
    assert connection.user_id == world.ada
    assert getattr(connection, "organization_id") == world.org_b  # a field only with `organizations`
    assert connection.client_id == CLIENT_ID and connection.client_name == "Example client"
    tokens = {t.kind: t for t in await _tokens()}
    assert set(tokens) == {"access", "refresh"}
    assert tokens["access"].prefix == access_prefix and tokens["refresh"].prefix == refresh_prefix
    assert tokens["access"].secret_hash == hash_token(body["access_token"])
    assert tokens["refresh"].secret_hash == hash_token(body["refresh_token"])
    assert all(t.connection_id == connection.id for t in tokens.values())
    now = datetime.now(UTC)
    assert abs((tokens["access"].expires_at - now).total_seconds() - 3600) < 30
    assert abs((tokens["refresh"].expires_at - now).total_seconds() - 30 * 86400) < 30
    async with context(actor=SYSTEM, org=None):
        request = await OAuthRequest.where(key=grant.key).first_or_fail()
    assert request.used_at is not None and request.connection_id == connection.id


async def test_resource_is_optional(http: httpx.AsyncClient, world: World) -> None:
    grant = await _grant(http, world.org_a)
    r = await _post(http, _exchange_form(grant, resource=None))
    assert r.status_code == 200, r.text


@pytest.mark.parametrize("verifier", ["wrong", "missing", "malformed"])
async def test_pkce(http: httpx.AsyncClient, world: World, verifier: str) -> None:
    grant = await _grant(http, world.org_a)
    sent = {"wrong": secrets.token_urlsafe(48), "missing": None, "malformed": grant.verifier + " !"}[verifier]
    _assert_error(await _post(http, _exchange_form(grant, code_verifier=sent)), "invalid_grant")
    assert await _tokens() == [] and await _connections() == []
    # A failed attempt does not use the code up: the client with the right verifier still gets its tokens.
    assert (await _post(http, _exchange_form(grant))).status_code == 200


@pytest.mark.parametrize(
    ("case", "error"),
    [
        ("client_id", "invalid_grant"),
        ("redirect_uri", "invalid_grant"),
        ("resource", "invalid_target"),
        ("expired", "invalid_grant"),
        ("unknown", "invalid_grant"),
    ],
)
async def test_code_checks(http: httpx.AsyncClient, world: World, case: str, error: str) -> None:
    grant = await _grant(http, world.org_a)
    form = _exchange_form(grant)
    if case == "client_id":
        form["client_id"] = "https://other.example/oauth/client.json"
    elif case == "redirect_uri":
        form["redirect_uri"] = OTHER_REDIRECT
    elif case == "resource":
        form["resource"] = f"{APP_URL}/other"
    elif case == "expired":
        async with context(actor=SYSTEM, org=None):
            row = await OAuthRequest.where(key=grant.key).first_or_fail()
            row.code_expires_at = datetime.now(UTC) - timedelta(seconds=1)
            await row.save()
    else:
        form["code"] = secrets.token_urlsafe(32)
    _assert_error(await _post(http, form), error)
    assert await _tokens() == [] and await _connections() == []


async def test_code_reuse_ends_connection(http: httpx.AsyncClient, world: World) -> None:
    grant = await _grant(http, world.org_a)
    first = await _post(http, _exchange_form(grant))
    assert first.status_code == 200, first.text
    assert len(await _tokens()) == 2
    _assert_error(await _post(http, _exchange_form(grant)), "invalid_grant")
    assert await _tokens() == []
    assert await _connections() == []
    # The first pair's refresh token no longer works either.
    _assert_error(await _refresh(http, first.json()["refresh_token"]), "invalid_grant")


async def test_concurrent_code_exchange(
    http: httpx.AsyncClient, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    grant = await _grant(http, world.org_a)
    # Both exchanges found the code unused before either claims it: both are in flight at the claim.
    barrier = asyncio.Barrier(2)
    found = token_module._find_code  # pyright: ignore[reportPrivateUsage]

    async def find_then_wait(ctx: Context, code_hash: str) -> Any:
        row = await found(ctx, code_hash)
        await asyncio.wait_for(barrier.wait(), timeout=10)
        return row

    monkeypatch.setattr(token_module, "_find_code", find_then_wait)
    results = await asyncio.wait_for(
        asyncio.gather(_post(http, _exchange_form(grant)), _post(http, _exchange_form(grant))), timeout=30
    )
    statuses = sorted(r.status_code for r in results)
    assert statuses == [200, 400], [r.text for r in results]
    loser = next(r for r in results if r.status_code == 400)
    _assert_error(loser, "invalid_grant")
    # Two parties presented the code: the connection it made is ended (RFC 6749 4.1.2).
    assert await _connections() == [] and await _tokens() == []


@pytest.mark.parametrize("case", ["deactivated", "left"])
async def test_exchange_after_account_change(http: httpx.AsyncClient, world: World, case: str) -> None:
    # Approved, then the account changed before the client exchanged the code.
    grant = await _grant(http, world.org_b)
    async with context(actor=SYSTEM, org=None):
        if case == "deactivated":
            user = await User.where(id=world.ada).first_or_fail()
            user.is_active = False
            await user.save()
        else:
            membership = await Membership.where(user_id=world.ada, organization_id=world.org_b).first_or_fail()
            await membership.delete()
    _assert_error(await _post(http, _exchange_form(grant)), "invalid_grant")
    assert await _connections() == [] and await _tokens() == []


async def test_refresh_rotates(http: httpx.AsyncClient, world: World) -> None:
    grant = await _grant(http, world.org_a)
    first = (await _post(http, _exchange_form(grant))).json()
    r = await _refresh(http, first["refresh_token"])
    assert r.status_code == 200, r.text
    second = r.json()
    assert set(second) == {"access_token", "token_type", "expires_in", "refresh_token"}
    assert second["access_token"] != first["access_token"] and second["refresh_token"] != first["refresh_token"]
    tokens = {t.secret_hash: t for t in await _tokens()}
    old_refresh = tokens[hash_token(first["refresh_token"])]
    assert old_refresh.used_at is not None
    old_access = tokens[hash_token(first["access_token"])]
    assert old_access.expires_at > datetime.now(UTC)  # still valid until it expires
    assert tokens[hash_token(second["refresh_token"])].used_at is None
    (connection,) = await _connections()
    assert connection.last_used_at is not None
    # The new refresh token rotates too.
    assert (await _refresh(http, second["refresh_token"])).status_code == 200


async def test_refresh_reuse_ends_connection(http: httpx.AsyncClient, world: World) -> None:
    grant = await _grant(http, world.org_a)
    first = (await _post(http, _exchange_form(grant))).json()
    second = (await _refresh(http, first["refresh_token"])).json()
    _assert_error(await _refresh(http, first["refresh_token"]), "invalid_grant")
    assert await _connections() == [] and await _tokens() == []
    _assert_error(await _refresh(http, second["refresh_token"]), "invalid_grant")


async def test_concurrent_refresh(http: httpx.AsyncClient, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    grant = await _grant(http, world.org_a)
    pair = (await _post(http, _exchange_form(grant))).json()
    # Both refreshes found the token unused before either rotates it: both are in flight at the rotation.
    barrier = asyncio.Barrier(2)
    check = token_module.connection_account

    async def check_then_wait(session: Any, connection_id: int) -> Any:
        account = await check(session, connection_id)
        await asyncio.wait_for(barrier.wait(), timeout=10)
        return account

    monkeypatch.setattr(token_module, "connection_account", check_then_wait)
    results = await asyncio.wait_for(
        asyncio.gather(_refresh(http, pair["refresh_token"]), _refresh(http, pair["refresh_token"])), timeout=30
    )
    statuses = sorted(r.status_code for r in results)
    assert statuses == [200, 400], [r.text for r in results]
    _assert_error(next(r for r in results if r.status_code == 400), "invalid_grant")
    # Reuse is strict: the connection and every token of it, the winner's new pair included, are gone.
    assert await _connections() == [] and await _tokens() == []
    winner = next(r for r in results if r.status_code == 200).json()
    monkeypatch.setattr(token_module, "connection_account", check)
    _assert_error(await _refresh(http, winner["refresh_token"]), "invalid_grant")


@pytest.mark.parametrize("case", ["unknown", "wrong_secret", "expired", "client_id", "malformed"])
async def test_refresh_checks(http: httpx.AsyncClient, world: World, case: str) -> None:
    grant = await _grant(http, world.org_a)
    pair = (await _post(http, _exchange_form(grant))).json()
    sent, client_id = pair["refresh_token"], CLIENT_ID
    if case == "unknown":
        sent = "bast_ort_" + "A" * 8 + "_" + "b" * 32
    elif case == "wrong_secret":
        sent = sent[: -len("x" * 32)] + "z" * 32
    elif case == "expired":
        async with context(actor=SYSTEM, org=None):
            row = await OAuthToken.where(kind="refresh").first_or_fail()
            row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
            await row.save()
    elif case == "client_id":
        client_id = "https://other.example/oauth/client.json"
    else:
        sent = pair["access_token"]
    _assert_error(await _refresh(http, sent, client_id), "invalid_grant")
    # A plain refusal: the connection and its tokens stay; the token is not used up.
    assert len(await _connections()) == 1 and len(await _tokens()) == 2
    assert all(t.used_at is None for t in await _tokens())


@pytest.mark.parametrize("case", ["deactivated", "left", "left_and_rejoined"])
async def test_refresh_after_account_change(http: httpx.AsyncClient, world: World, case: str) -> None:
    grant = await _grant(http, world.org_b)
    pair = (await _post(http, _exchange_form(grant))).json()
    async with context(actor=SYSTEM, org=None):
        if case == "deactivated":
            user = await User.where(id=world.ada).first_or_fail()
            user.is_active = False
            await user.save()
        else:
            membership = await Membership.where(user_id=world.ada, organization_id=world.org_b).first_or_fail()
            await membership.delete()
    if case == "left_and_rejoined":
        async with context(actor=SYSTEM, org=None):
            await Membership(user_id=world.ada, organization_id=world.org_b, role="member").save()
    before = len(await _tokens())
    _assert_error(await _refresh(http, pair["refresh_token"]), "invalid_grant")
    assert len(await _tokens()) == before
    assert all(t.used_at is None for t in await _tokens())


async def test_form_only(http: httpx.AsyncClient, world: World) -> None:
    grant = await _grant(http, world.org_a)
    r = await http.post(TOKEN_PATH, json=_exchange_form(grant))
    _assert_error(r, "invalid_request")
    _assert_error(await _post(http, _exchange_form(grant, grant_type="password")), "unsupported_grant_type")
    _assert_error(await _post(http, _exchange_form(grant, grant_type=None)), "invalid_request")
    _assert_error(await _post(http, _exchange_form(grant, code=None)), "invalid_request")
    _assert_error(await _post(http, _exchange_form(grant, client_id=None)), "invalid_request")
    _assert_error(await _post(http, _exchange_form(grant, redirect_uri=None)), "invalid_request")
    _assert_error(await _post(http, {"grant_type": "refresh_token", "client_id": CLIENT_ID}), "invalid_request")
    _assert_error(await _post(http, {"grant_type": "refresh_token", "refresh_token": "x"}), "invalid_request")
    duplicated = urlencode(_exchange_form(grant)) + "&" + urlencode({"code": grant.code})
    _assert_error(await _post(http, duplicated), "invalid_request")
    not_utf8 = urlencode(_exchange_form(grant)).encode() + b"&state=%FF%FE"
    _assert_error(await _post(http, not_utf8), "invalid_request")
    # None of that used the code up.
    assert (await _post(http, _exchange_form(grant))).status_code == 200


async def test_no_store_headers(http: httpx.AsyncClient, world: World) -> None:
    grant = await _grant(http, world.org_a)
    ok = await _post(http, _exchange_form(grant))
    assert ok.status_code == 200
    responses = [ok, await _post(http, _exchange_form(grant)), await http.get(TOKEN_PATH), await http.post(TOKEN_PATH)]
    for r in responses:
        assert r.headers["cache-control"] == "no-store", r
        assert r.headers["pragma"] == "no-cache", r
    assert responses[2].status_code == 405


async def test_no_secrets_audited(http: httpx.AsyncClient, world: World) -> None:
    grant = await _grant(http, world.org_b)
    pair = (await _post(http, _exchange_form(grant))).json()
    rotated = (await _refresh(http, pair["refresh_token"])).json()
    async with context(actor=SYSTEM, org=None):
        entries = await AuditEntry.query().get()
    dumped = json.dumps([e.inputs for e in entries])
    for secret in (grant.code, grant.verifier, *pair.values(), *rotated.values()):
        if isinstance(secret, str) and len(secret) > 16:
            assert secret not in dumped
    by_action = {e.action: e for e in entries}
    for name in ("exchange_code", "refresh_connection"):
        entry = by_action[name]
        assert entry.outcome == "succeeded" and entry.actor_type == "system" and entry.via == "internal"
        assert entry.organization_id == world.org_b
    assert by_action["exchange_code"].inputs["code_hash"] == "[redacted]"
    assert by_action["refresh_connection"].inputs["refresh_token"] == "[redacted]"


@pytest.mark.parametrize("grant_type", ["authorization_code", "refresh_token"])
async def test_failure_finding_the_organization_is_a_server_error(
    http: httpx.AsyncClient, world: World, monkeypatch: pytest.MonkeyPatch, grant_type: str
) -> None:
    grant = await _grant(http, world.org_a)
    pair = (await _post(http, _exchange_form(grant))).json()

    async def broken(secret: str) -> int | None:
        raise OSError("database unreachable")

    monkeypatch.setattr(token_module, "_organization_of_code", broken)
    monkeypatch.setattr(token_module, "_organization_of_refresh", broken)
    if grant_type == "authorization_code":
        r = await _post(http, _exchange_form(await _grant(http, world.org_a)))
    else:
        r = await _refresh(http, pair["refresh_token"])
    assert r.status_code == 500, r.text
    assert r.json() == {"error": "server_error"}
    assert r.headers["cache-control"] == "no-store" and r.headers["pragma"] == "no-cache"


# --- expired requests are cleaned up as new ones arrive -----------------------------------------------


async def _request_row(name: str, expires_in: int, code_expires_in: int | None = None) -> str:
    """A request row named `name`: expiring `expires_in` seconds from now, with a code expiring
    `code_expires_in` seconds from now (when given)."""
    now = datetime.now(UTC)
    fields: dict[str, Any] = {
        "key": f"row-{name}",
        "client_id": CLIENT_ID,
        "client_name": "Example client",
        "redirect_uri": REDIRECT,
        "code_challenge": "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
        "expires_at": now + timedelta(seconds=expires_in),
    }
    if code_expires_in is not None:
        fields["code_hash"] = hashlib.sha256(name.encode()).hexdigest()
        fields["code_expires_at"] = now + timedelta(seconds=code_expires_in)
    async with context(actor=SYSTEM, org=None):
        await OAuthRequest(**fields).save()
    return f"row-{name}"


async def _request_keys() -> set[str]:
    async with context(actor=SYSTEM, org=None):
        return {row.key for row in await OAuthRequest.query().get()}


async def test_starting_a_request_removes_expired_ones(http: httpx.AsyncClient, world: World) -> None:
    stale = await _request_row("stale", expires_in=-1)
    live = await _request_row("live", expires_in=60)
    old_code = await _request_row("old-code", expires_in=-2 * REQUEST_TTL, code_expires_in=-REQUEST_TTL - 5)
    recent_code = await _request_row("recent-code", expires_in=-60, code_expires_in=-30)
    live_code = await _request_row("live-code", expires_in=300, code_expires_in=30)
    grant = await _grant(http, world.org_a)
    keys = await _request_keys()
    assert stale not in keys and old_code not in keys
    assert {live, recent_code, live_code, grant.key} <= keys


async def test_code_reuse_detected_after_the_code_expired(http: httpx.AsyncClient, world: World) -> None:
    grant = await _grant(http, world.org_a)
    assert (await _post(http, _exchange_form(grant))).status_code == 200
    async with context(actor=SYSTEM, org=None):
        row = await OAuthRequest.where(key=grant.key).first_or_fail()
        row.expires_at = datetime.now(UTC) - timedelta(seconds=REQUEST_TTL)
        row.code_expires_at = datetime.now(UTC) - timedelta(seconds=REQUEST_TTL - 30)
        await row.save()
    await _grant(http, world.org_a)  # starting another request cleans up; the used code's row stays
    _assert_error(await _post(http, _exchange_form(grant)), "invalid_grant")
    assert await _connections() == []


# --- without the `organizations` feature ---------------------------------------------------------


@pytest.fixture
async def plain(tmp_path: Path, fresh_process: None) -> AsyncIterator[httpx.AsyncClient]:
    features = tuple(f for f in FEATURES if f != "organizations")
    async for ready in built(oauth_app(tmp_path, features=features)):
        async with context(actor=SYSTEM, org=None):
            await User(email="ada@x.io", password_hash=hash_password(PASSWORD), name="Ada").save()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=ready), base_url=APP_URL) as client:
            yield client


async def test_without_organizations(plain: httpx.AsyncClient) -> None:
    grant = await _grant(plain, None)
    r = await _post(plain, _exchange_form(grant))
    assert r.status_code == 200, r.text
    rotated = await _refresh(plain, r.json()["refresh_token"])
    assert rotated.status_code == 200, rotated.text
    async with context(actor=SYSTEM, org=None):
        user = await User.where(email="ada@x.io").first_or_fail()
        user.is_active = False
        await user.save()
    _assert_error(await _refresh(plain, rotated.json()["refresh_token"]), "invalid_grant")


async def test_a_body_over_the_app_cap_is_an_oauth_error(tmp_path: Path, fresh_process: None) -> None:
    # REQUEST_MAX_BYTES below the endpoint's own MAX_BODY: the app-wide cap refuses first, still in OAuth's shape.
    settings = oauth_app(tmp_path).settings.model_copy(update={"request_max_bytes": 1024})
    async for ready in built(Bast(features=FEATURES, settings=settings)):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=ready), base_url=APP_URL) as http:
            _assert_error(await _post(http, {"grant_type": "refresh_token", "refresh_token": "x" * 2048}), "invalid_request")


async def test_a_body_over_the_endpoints_own_cap_is_refused(http: httpx.AsyncClient, world: World) -> None:
    """32 KiB, far below the app-wide cap here. The padding is a field the endpoint would otherwise ignore."""
    pair = (await _post(http, _exchange_form(await _grant(http, world.org_a)))).json()
    form = {"grant_type": "refresh_token", "refresh_token": pair["refresh_token"], "client_id": CLIENT_ID}
    _assert_error(await _post(http, {**form, "padding": "x" * token_module.MAX_BODY}), "invalid_request")
    assert (await _post(http, {**form, "padding": "x" * 1024})).status_code == 200


async def test_refresh_for_another_resource_is_refused(http: httpx.AsyncClient, world: World) -> None:
    pair = (await _post(http, _exchange_form(await _grant(http, world.org_a)))).json()
    form = {"grant_type": "refresh_token", "refresh_token": pair["refresh_token"], "client_id": CLIENT_ID}
    _assert_error(await _post(http, {**form, "resource": "https://other.example/mcp"}), "invalid_target")
    assert (await _post(http, {**form, "resource": RESOURCE})).status_code == 200


async def test_refresh_removes_the_connections_expired_tokens(http: httpx.AsyncClient, world: World) -> None:
    pair = (await _post(http, _exchange_form(await _grant(http, world.org_a)))).json()
    other = (await _post(http, _exchange_form(await _grant(http, world.org_a)))).json()
    async with context(actor=SYSTEM, org=None):
        for row in await OAuthToken.where(kind="access").get():
            row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
            await row.save()
    rotated = await _refresh(http, pair["refresh_token"])
    assert rotated.status_code == 200
    kept = {row.prefix for row in await _tokens()}
    expired, untouched = parse_access_token(pair["access_token"]), parse_access_token(other["access_token"])
    assert expired not in kept and untouched in kept
    assert parse_refresh_token(pair["refresh_token"]) in kept  # used, not expired: it still reveals a reuse


async def test_deleting_a_connection_model_deletes_its_tokens(http: httpx.AsyncClient, world: World) -> None:
    await _post(http, _exchange_form(await _grant(http, world.org_a)))
    async with context(actor=SYSTEM, org=None):
        await (await OAuthConnection.where().first_or_fail()).delete()
    assert await _connections() == [] and await _tokens() == []
