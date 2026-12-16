"""An expired credential is its own refusal, `CredentialExpired` (`session_expired`, 401), on every door: a Bast access
token past its `exp`, and a personal MCP token past its `expires_at`. Only a credential that was otherwise valid may
be called expired: anything forged, malformed or never issued stays `unauthenticated` (no probing), and so does a
token of a session signed out of. The app is tests/apps/errorcodes.py."""

import base64
import hashlib
import hmac
import json
import math
import sys
import time
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final

import jwt
import pytest

from bast import Bast
from bast._context import context, system
from bast.audit import AuditEntry
from bast.auth import User
from bast.auth.tokens import ACCESS_TOKEN_TYPE, ALGORITHM, GENERATION_CLAIM, _signing_key, issue_access_token
from bast.database import engine as bast_db
from bast.mcp.tokens import new_mcp_token
from bast.organizations import Organization
from bast.realtime import CloseCode
from bast.settings import Settings
from bast.testing import TestClient
from bast.testing.database import create_tables, drop_tables, test_database_url
from bast.testing.result import Result, Via
from bast.testing.websocket import WebSocketClosed
from tests.support.mcp_tokens import make_token

APP: Final = "tests.apps.errorcodes"
FEATURES: Final = ("database", "auth", "organizations", "audit", "mcp", "realtime")
DOORS: tuple[Via, ...] = ("rest", "graphql", "tool", "websocket", "internal")
SEED: Final = system("seed")
EXPIRED_MESSAGE: Final = "Your session has expired; sign in again"
INVALID_MESSAGE: Final = "Invalid or expired access token"
TOKEN_NAME: Final = "Ada's Claude"

type AppFactory = Callable[..., AbstractAsyncContextManager[TestClient]]


@pytest.fixture
def errorcodes(tmp_path: Path, settings: Settings, fresh_process: None) -> AppFactory:
    """Build and run the app: `async with errorcodes(**settings) as client`."""

    @asynccontextmanager
    async def build(**overrides: Any) -> AsyncIterator[TestClient]:
        sys.modules.pop(APP, None)
        configured = settings.model_copy(
            update={
                "database_url": test_database_url(tmp_path),
                "realtime_broker": "memory",
                "rate_limit_store": "memory",
                **overrides,
            }
        )
        app = Bast(modules=[APP], features=FEATURES, settings=configured)
        engine = app.database.engine
        try:
            await create_tables(engine)
            async with TestClient(app) as client:
                yield client
        finally:
            try:
                await drop_tables(engine)
            finally:
                await engine.dispose()
                bast_db.reset()

    return build


@pytest.fixture
async def client(errorcodes: AppFactory) -> AsyncIterator[TestClient]:
    async with errorcodes() as running:
        yield running


async def _ada(client: TestClient) -> tuple[Organization, User]:
    acme = await client.orgs.create("Acme")
    ada = await client.users.create(org=acme, role="owner")
    return acme, ada


def _expired(user: User) -> str:
    return issue_access_token(user.id, generation=user.session_generation or 0, ttl=-5)


def _crafted(user: User, *, key: bytes | None = None, **changes: Any) -> str:
    """An expired access token signed with the app's key (or `key`), its claims changed by `changes` (None drops
    a claim)."""
    now = int(time.time())
    claims: dict[str, Any] = {
        "sub": str(user.id),
        "iat": now - 60,
        "exp": now - 5,
        "typ": ACCESS_TOKEN_TYPE,
        GENERATION_CLAIM: user.session_generation or 0,
    }
    for name, value in changes.items():
        if value is None:
            claims.pop(name, None)
        else:
            claims[name] = value
    return jwt.encode(  # pyright: ignore[reportUnknownMemberType]
        claims, key or _signing_key(), algorithm=ALGORITHM
    )


def _hand_signed(user: User, exp_literal: str) -> str:
    """A token signed with the app's key whose `exp` is the bare JSON literal `exp_literal` (NaN, Infinity: what
    `jwt.encode` cannot write, and Python's JSON parser reads as floats), otherwise a valid access token."""

    def part(raw: bytes) -> str:
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    claims = {"sub": str(user.id), "iat": int(time.time()) - 60, "typ": ACCESS_TOKEN_TYPE}
    claims[GENERATION_CLAIM] = user.session_generation or 0
    payload = json.dumps(claims)[:-1] + f', "exp": {exp_literal}}}'
    signing_input = f"{part(json.dumps({'alg': ALGORITHM, 'typ': 'JWT'}).encode())}.{part(payload.encode())}"
    signature = hmac.new(_signing_key(), signing_input.encode(), hashlib.sha256).digest()
    return f"{signing_input}.{part(signature)}"


async def _call(client: TestClient, token: str, via: Via, action: str = "who_am_i") -> Result:
    return await client.with_headers({"Authorization": f"Bearer {token}"}).call(action, via=via)


def _status(via: Via, status: int) -> int:
    """The status a refusal comes with on `via`: GraphQL and the realtime door carry errors in a 200 body."""
    return 200 if via in ("graphql", "websocket") else status


def _refused(result: Result, code: str, via: Via, message: str | None = None) -> None:
    assert result.error == code, (via, result.error, result.message)
    assert result.failed_with(code), (via, result.status)
    assert result.status == _status(via, 401), (via, result.status)
    if message is not None:
        assert result.message == message, (via, result.message)


# --- access tokens ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("via", DOORS)
async def test_an_expired_access_token_is_session_expired(client: TestClient, via: Via) -> None:
    _, ada = await _ada(client)
    _refused(await _call(client, _expired(ada), via), "session_expired", via, EXPIRED_MESSAGE)


@pytest.mark.parametrize("via", DOORS)
async def test_an_access_token_expiring_now_is_session_expired(client: TestClient, via: Via) -> None:
    """`exp` equal to now is past (PyJWT's own rule, no leeway)."""
    _, ada = await _ada(client)
    _refused(await _call(client, _crafted(ada, exp=int(time.time())), via), "session_expired", via)


@pytest.mark.parametrize("via", DOORS)
async def test_an_expired_token_with_a_forged_signature_is_unauthenticated(client: TestClient, via: Via) -> None:
    _, ada = await _ada(client)
    forged = _crafted(ada, key=b"another-key-of-at-least-32-bytes-long!!")
    _refused(await _call(client, forged, via), "unauthenticated", via, INVALID_MESSAGE)


# Read when the test runs, not when it is collected: a time in the test's id differs between xdist workers that
# collect either side of a second, and xdist then refuses the whole run.
IN_AN_HOUR = "in an hour"


@pytest.mark.parametrize(
    "changes",
    [
        {"typ": "refresh"},
        {"typ": None},
        {"sub": "not-a-user-id"},
        {"sub": 7},
        {"sub": None},
        {GENERATION_CLAIM: None},
        {GENERATION_CLAIM: -1},
        {GENERATION_CLAIM: "0"},
        {"iat": None},
        {"exp": "yesterday"},
        {"exp": True},
        {"nbf": IN_AN_HOUR},
    ],
    ids=repr,
)
@pytest.mark.parametrize("via", DOORS)
async def test_an_expired_token_otherwise_invalid_is_unauthenticated(
    client: TestClient, via: Via, changes: dict[str, Any]
) -> None:
    _, ada = await _ada(client)
    changes = {key: int(time.time()) + 3600 if value == IN_AN_HOUR else value for key, value in changes.items()}
    _refused(await _call(client, _crafted(ada, **changes), via), "unauthenticated", via, INVALID_MESSAGE)


@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity"])
@pytest.mark.parametrize("via", DOORS)
async def test_a_token_with_a_non_finite_exp_is_unauthenticated(client: TestClient, via: Via, literal: str) -> None:
    """A non-finite `exp` never comes (NaN, Infinity) or is not a time (-Infinity): invalid, never expired."""
    _, ada = await _ada(client)
    _refused(await _call(client, _hand_signed(ada, literal), via), "unauthenticated", via, INVALID_MESSAGE)


@pytest.mark.parametrize("via", DOORS)
async def test_the_hand_signed_token_is_accepted_with_a_finite_exp(client: TestClient, via: Via) -> None:
    """The NaN/Infinity tokens above are refused for their `exp` alone."""
    acme, ada = await _ada(client)
    token = _hand_signed(ada, str(int(time.time()) + 60))
    result = await client.with_headers({"Authorization": f"Bearer {token}", "X-Organization": str(acme.id)}).call(
        "who_am_i", via=via
    )
    assert result.data == {"type": "user", "id": str(ada.id)}, (via, result)


@pytest.mark.parametrize("via", DOORS)
async def test_a_float_exp_is_honoured(client: TestClient, via: Via) -> None:
    acme, ada = await _ada(client)
    now = time.time()
    _refused(await _call(client, _crafted(ada, exp=now - 5.5), via), "session_expired", via, EXPIRED_MESSAGE)
    live = _crafted(ada, exp=now + 60.5)
    result = await client.with_headers({"Authorization": f"Bearer {live}", "X-Organization": str(acme.id)}).call(
        "who_am_i", via=via
    )
    assert result.data == {"type": "user", "id": str(ada.id)}, (via, result)


HUGE: Final = 10**400
"""An integer `exp` too large for a float: compared exactly, as PyJWT compared it before Bast read `exp` itself."""


@pytest.mark.parametrize("via", DOORS)
async def test_an_integer_exp_too_large_for_a_float_is_accepted(client: TestClient, via: Via) -> None:
    """Never a 500: an integer is compared exactly (only a float `exp` is checked for being finite)."""
    acme, ada = await _ada(client)
    token = _crafted(ada, exp=HUGE)
    result = await client.with_headers({"Authorization": f"Bearer {token}", "X-Organization": str(acme.id)}).call(
        "who_am_i", via=via
    )
    assert result.data == {"type": "user", "id": str(ada.id)}, (via, result)


@pytest.mark.parametrize("via", DOORS)
async def test_a_negative_integer_exp_too_large_for_a_float_is_session_expired(client: TestClient, via: Via) -> None:
    _, ada = await _ada(client)
    _refused(await _call(client, _crafted(ada, exp=-HUGE), via), "session_expired", via, EXPIRED_MESSAGE)


async def test_a_realtime_connection_with_an_integer_exp_too_large_for_a_float_stays_open(client: TestClient) -> None:
    """Its expiry watch never comes due (and never fails reading the time)."""
    _, ada = await _ada(client)
    runtime = client.app._hooks.realtime  # pyright: ignore[reportPrivateUsage]
    assert runtime is not None
    async with client.websocket(authenticate=False) as socket:
        assert (await socket.auth(token=_crafted(ada, exp=HUGE)))["type"] == "ready"
        assert (await socket.ping())["type"] == "pong"
        assert (await socket.call("who_am_i"))["type"] == "result"
        (connection,) = runtime.live
        assert connection.expires_at == HUGE
        watchers = connection._watchers  # pyright: ignore[reportPrivateUsage]
        assert len(watchers) == 2  # the re-check timer and the expiry watch: neither failed
        assert [watcher.exception() for watcher in watchers if watcher.done()] in ([], [None])


@pytest.mark.parametrize("via", DOORS)
async def test_an_expired_token_of_a_session_signed_out_of_is_session_expired(client: TestClient, via: Via) -> None:
    """Deliberate: expiry is checked before the account, so a token Bast issued that has run out is answered
    `session_expired` even if its session was also signed out of since (it was validly held: nothing to probe)."""
    _, ada = await _ada(client)
    token = _expired(ada)
    async with context(actor=SEED, org=None):
        user = await User.find_or_fail(ada.id)
        user.session_generation = (user.session_generation or 0) + 1
        await user.save()
    _refused(await _call(client, token, via), "session_expired", via, EXPIRED_MESSAGE)


@pytest.mark.parametrize("via", DOORS)
async def test_an_expired_token_without_exp_is_unauthenticated(client: TestClient, via: Via) -> None:
    _, ada = await _ada(client)
    _refused(await _call(client, _crafted(ada, exp=None), via), "unauthenticated", via, INVALID_MESSAGE)


@pytest.mark.parametrize("via", DOORS)
async def test_a_token_of_a_session_signed_out_of_is_unauthenticated(client: TestClient, via: Via) -> None:
    """Signing out everywhere (or a password change) moves the generation on: that is not "expired"."""
    _, ada = await _ada(client)
    token = issue_access_token(ada.id, generation=ada.session_generation or 0)
    async with context(actor=SEED, org=None):
        user = await User.find_or_fail(ada.id)
        user.session_generation = (user.session_generation or 0) + 1
        await user.save()
    _refused(await _call(client, token, via), "unauthenticated", via)


def test_decoding_an_expired_token_raises_outside_any_except(settings: Settings) -> None:
    """Both refusals are raised with no `__context__`: a PyJWT error may quote the token's parts."""
    from bast.auth.tokens import decode_access_claims
    from bast.errors import CredentialExpired, Unauthenticated
    from bast.settings import configure_settings

    configure_settings(settings)
    now = int(time.time())
    claims: dict[str, Any] = {
        "sub": "1",
        "iat": now - 60,
        "exp": now - 5,
        "typ": ACCESS_TOKEN_TYPE,
        GENERATION_CLAIM: 0,
    }
    expired = jwt.encode(claims, _signing_key(), algorithm=ALGORITHM)  # pyright: ignore[reportUnknownMemberType]
    with pytest.raises(CredentialExpired) as caught:
        decode_access_claims(expired)
    assert caught.value.__context__ is None
    assert caught.value.credential is None
    with pytest.raises(Unauthenticated) as refused:
        decode_access_claims(expired[:-4] + "AAAA")
    assert type(refused.value) is Unauthenticated
    assert refused.value.__context__ is None


@pytest.mark.parametrize(
    ("exp", "expected"),
    [
        (1_800_000_000, 1_800_000_000),
        (1_800_000_000.9, 1_800_000_000),
        (-5.5, -6),
        (HUGE, HUGE),
        (True, None),
        (float("nan"), None),
        (float("inf"), None),
        (float("-inf"), None),
        ("1800000000", None),
        (None, None),
    ],
    ids=repr,
)
def test_access_token_expiry_reads_an_integer_or_a_finite_float(
    settings: Settings, exp: object, expected: int | None
) -> None:
    """A finite float `exp` is floored to whole seconds; a bool, a non-finite float or anything else is None."""
    from bast.auth.tokens import access_token_expiry

    claims: dict[str, Any] = {"sub": "1", "iat": int(time.time()), "typ": ACCESS_TOKEN_TYPE, GENERATION_CLAIM: 0}
    if exp is not None:
        claims["exp"] = exp
    if isinstance(exp, float) and not math.isfinite(exp):
        signing_input = ".".join(
            base64.urlsafe_b64encode(json.dumps(part).encode()).rstrip(b"=").decode()
            for part in ({"alg": ALGORITHM, "typ": "JWT"}, claims)
        )
        token = f"{signing_input}.c2ln"  # read without checking the signature
    else:
        token = jwt.encode(claims, _signing_key(), algorithm=ALGORITHM)  # pyright: ignore[reportUnknownMemberType]
    assert access_token_expiry(token) == expected


# --- personal MCP tokens ---------------------------------------------------------------------------------


async def _entries(action: str) -> list[tuple[str, str | None, str | None]]:
    async with context(actor=SEED, org=None):
        found = await AuditEntry.where(action=action).order_by("id").get()
    return [(entry.outcome, entry.error, entry.credential) for entry in found]


async def test_an_expired_mcp_token_is_session_expired_and_audited_with_its_name(client: TestClient) -> None:
    acme, ada = await _ada(client)
    gone = datetime.now(UTC) - timedelta(microseconds=1)
    token = await make_token(ada.id, acme.id, name=TOKEN_NAME, expires_at=gone)
    read = await _call(client, token, "tool")
    _refused(read, "session_expired", "tool", "Your MCP token has expired")
    write = await _call(client, token, "tool", "owner_only")
    _refused(write, "session_expired", "tool", "Your MCP token has expired")
    assert await _entries("owner_only") == [("denied", "Unauthenticated", TOKEN_NAME)]


async def test_an_expired_mcp_token_of_an_inactive_user_is_session_expired(client: TestClient) -> None:
    """Deliberate: the expiry is checked before the account, once the secret matched."""
    acme, ada = await _ada(client)
    gone = datetime.now(UTC) - timedelta(microseconds=1)
    token = await make_token(ada.id, acme.id, name=TOKEN_NAME, expires_at=gone)
    async with context(actor=SEED, org=None):
        user = await User.find_or_fail(ada.id)
        user.is_active = False
        await user.save()
    _refused(await _call(client, token, "tool"), "session_expired", "tool", "Your MCP token has expired")


async def test_an_unknown_or_wrong_mcp_token_is_unauthenticated(client: TestClient) -> None:
    acme, ada = await _ada(client)
    gone = datetime.now(UTC) - timedelta(microseconds=1)
    good = await make_token(ada.id, acme.id, name=TOKEN_NAME, expires_at=gone)
    wrong_secret = good[:-1] + ("A" if good[-1] != "A" else "B")
    for token in (new_mcp_token()[0], wrong_secret):
        _refused(await _call(client, token, "tool", "owner_only"), "unauthenticated", "tool", "Invalid MCP token")
    assert await _entries("owner_only") == [("denied", "Unauthenticated", None)] * 2


# --- the setting, and the realtime door ------------------------------------------------------------------


@pytest.mark.parametrize("via", DOORS)
async def test_mapping_session_expired_back_gives_the_old_answer(errorcodes: AppFactory, via: Via) -> None:
    async with errorcodes(error_codes={"session_expired": "unauthenticated"}) as client:
        _, ada = await _ada(client)
        result = await _call(client, _expired(ada), via)
        _refused(result, "unauthenticated", via, EXPIRED_MESSAGE)


async def test_realtime_refuses_an_expired_token_with_session_expired_then_4401(client: TestClient) -> None:
    _, ada = await _ada(client)
    async with client.websocket(authenticate=False) as socket:
        answer = await socket.auth(token=_expired(ada))
        assert (answer["type"], answer["error"]["code"]) == ("error", "session_expired")
        assert answer["error"]["message"] == EXPIRED_MESSAGE
        with pytest.raises(WebSocketClosed) as closed:
            await socket.receive_json()
        assert closed.value.code == CloseCode.UNAUTHENTICATED == 4401
