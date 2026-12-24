"""App-chosen error codes: `CredentialExpired`, `organization_not_found`, `BAST_ERROR_CODES`, `public_code` and the
`ERROR_CODES` setting, and every door writing the mapped code (tests/apps/errorcodes.py): REST, GraphQL, the MCP
tool door, the realtime WebSocket and internal calls, and the refusals made outside the pipeline."""

import asyncio
import sys
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from pathlib import Path
from typing import Any, Final
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx
import pytest
from pydantic import SecretStr
from starlette.applications import Starlette

from bast import Bast, _json
from bast import settings as bast_settings
from bast._context import context, system
from bast.audit import AuditEntry
from bast.auth import User
from bast.auth.tokens import issue_access_token
from bast.database import engine as bast_db
from bast.errors import BAST_ERROR_CODES, ConfigurationError, CredentialExpired, Unauthenticated, public_code
from bast.hooks import OrganizationNotFound
from bast.jobs import run_pending
from bast.jobs.runtime import runtime as jobs_runtime
from bast.mcp import PATH as MCP_PATH
from bast.organizations import Organization
from bast.realtime import CloseCode
from bast.settings import Settings, configure_settings
from bast.storage.local import LocalDisk
from bast.storage.routes import storage_routes
from bast.testing import TestClient
from bast.testing.database import create_tables, drop_tables, test_database_url
from bast.testing.doors import MCP_HEADERS, rest_routes
from bast.testing.result import Result, Via, status_for, statuses_for
from bast.testing.websocket import WebSocketClosed, WebSocketRejected


def _settings(**values: object) -> Settings:
    return Settings(
        database_url="sqlite+aiosqlite://",
        app_key=SecretStr("test-secret-key-at-least-32-bytes-long"),
        **values,  # pyright: ignore[reportArgumentType]
    )


def test_credential_expired_is_an_unauthenticated_with_its_own_code() -> None:
    assert issubclass(CredentialExpired, Unauthenticated)
    assert CredentialExpired.code == "session_expired"
    assert CredentialExpired.status == 401
    assert CredentialExpired(credential="laptop").credential == "laptop"
    assert CredentialExpired().credential is None
    assert CredentialExpired().message == "Your session has expired; sign in again"


def test_organization_not_found_has_its_own_code() -> None:
    assert OrganizationNotFound.code == "organization_not_found"
    assert OrganizationNotFound.status == 404


def test_bast_error_codes_lists_every_code() -> None:
    assert BAST_ERROR_CODES >= {
        "unauthenticated",
        "session_expired",
        "forbidden",
        "not_found",
        "organization_not_found",
        "validation_error",
        "too_large",
        "unsupported_media_type",
        "busy",
        "rate_limited",
        "ai_limit_reached",
        "ai_unavailable",
        "ai_refused",
        "ai_invalid_answer",
        "internal_error",
        "bad_request",
        "method_not_allowed",
        "unavailable",
        "too_many_connections",
        "conflict",
        "request_timeout",
    }


@pytest.mark.usefixtures("settings")
def test_public_code_is_the_code_itself_without_a_mapping() -> None:
    assert public_code("forbidden") == "forbidden"


def test_public_code_maps_a_bast_code(settings: Settings) -> None:
    configure_settings(settings.model_copy(update={"error_codes": {"forbidden": "FORBIDDEN"}}))
    assert public_code("forbidden") == "FORBIDDEN"
    assert public_code("not_found") == "not_found"
    assert public_code("EMAIL_NOT_VERIFIED") == "EMAIL_NOT_VERIFIED"


def test_an_unknown_key_is_refused() -> None:
    with pytest.raises(ConfigurationError) as caught:
        _settings(error_codes={"forbiden": "X"})
    assert "forbiden" not in str(caught.value)  # the value is withheld
    assert "forbidden" in str(caught.value)


@pytest.mark.parametrize("value", ["", "1ABC", "has space", "x" * 65, "a\nb"])
def test_a_bad_value_is_refused(value: str) -> None:
    with pytest.raises(ConfigurationError):
        _settings(error_codes={"forbidden": value})


def test_error_codes_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ERROR_CODES", '{"forbidden":"FORBIDDEN"}')
    monkeypatch.setenv("DATABASE_URL", "sqlite+aiosqlite://")
    monkeypatch.setenv("APP_KEY", "test-secret-key-at-least-32-bytes-long")
    assert Settings().error_codes == {"forbidden": "FORBIDDEN"}


# --- every door writes the mapped code (tests/apps/errorcodes.py) ---------------------------------------

APP = "tests.apps.errorcodes"
FEATURES = ("database", "auth", "organizations", "audit", "mcp", "realtime", "jobs", "rate_limits")
DOORS: tuple[Via, ...] = ("rest", "graphql", "tool", "websocket", "internal")
UPPER = {code: code.upper() for code in BAST_ERROR_CODES}
SEED = system("seed")

type AppFactory = Callable[..., AbstractAsyncContextManager[TestClient]]


@pytest.fixture
def errorcodes(tmp_path: Path, settings: Settings, fresh_process: None) -> AppFactory:
    """Build and run the app: `async with errorcodes(error_codes={...}, **settings) as client`."""

    @asynccontextmanager
    async def build(*, error_codes: dict[str, str] | None = None, **overrides: Any) -> AsyncIterator[TestClient]:
        sys.modules.pop(APP, None)
        configured = settings.model_copy(
            update={
                "database_url": test_database_url(tmp_path),
                "realtime_broker": "memory",
                "rate_limit_store": "memory",
                "queue_driver": "memory",
                "organization_refusal": "not_found",
                "error_codes": UPPER if error_codes is None else error_codes,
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


def _status(via: Via, status: int) -> int:
    """The status a refusal comes with on `via`: GraphQL and the realtime door carry errors in a 200 body."""
    return 200 if via in ("graphql", "websocket") else status


def _refused(result: Result, code: str, via: Via, status: int) -> None:
    assert result.error == code, (via, result.error, result.message)
    assert result.failed_with(code), (via, result.status)
    assert result.status == _status(via, status), (via, result.status)


async def _owner_and_member(client: TestClient) -> tuple[Organization, User, User]:
    acme = await client.orgs.create("Acme")
    ada = await client.users.create(org=acme, role="owner")
    bo = await client.users.create(org=acme, role="member")
    return acme, ada, bo


@pytest.mark.parametrize("via", DOORS)
async def test_no_credential_is_refused_with_the_mapped_code(client: TestClient, via: Via) -> None:
    """No credential is the anonymous caller, refused by the `authenticated` policy (as without a mapping)."""
    _refused(await client.anonymous().call("who_am_i", via=via), "FORBIDDEN", via, 403)


@pytest.mark.parametrize("via", DOORS)
async def test_a_bad_token_is_refused_with_the_mapped_code(client: TestClient, via: Via) -> None:
    result = await client.with_headers({"Authorization": "Bearer not-a-token"}).call("who_am_i", via=via)
    _refused(result, "UNAUTHENTICATED", via, 401)


@pytest.mark.parametrize("via", DOORS)
async def test_an_expired_bast_access_token_is_refused_with_a_mapped_code(client: TestClient, via: Via) -> None:
    acme = await client.orgs.create("Acme")
    ada = await client.users.create(org=acme, role="owner")
    token = issue_access_token(ada.id, generation=ada.session_generation or 0, ttl=-5)
    result = await client.with_headers({"Authorization": f"Bearer {token}"}).call("who_am_i", via=via)
    _refused(result, "SESSION_EXPIRED", via, 401)


@pytest.mark.parametrize("via", DOORS)
async def test_a_policy_refusal_is_the_mapped_code(client: TestClient, via: Via) -> None:
    acme, _, bo = await _owner_and_member(client)
    _refused(await client.as_user(bo, acme).call("owner_only", via=via), "FORBIDDEN", via, 403)


@pytest.mark.parametrize("via", DOORS)
async def test_a_missing_record_is_the_mapped_code(client: TestClient, via: Via) -> None:
    acme, ada, _ = await _owner_and_member(client)
    _refused(await client.as_user(ada, acme).call("note_get", {"note_id": 987_654}, via=via), "NOT_FOUND", via, 404)


@pytest.mark.parametrize("via", DOORS)
async def test_an_organization_refusal_is_the_mapped_code(client: TestClient, via: Via) -> None:
    _, ada, _ = await _owner_and_member(client)
    other = await client.orgs.create("Other")
    by_header = await client.as_user(ada, other).call("who_am_i", via=via)
    _refused(by_header, "ORGANIZATION_NOT_FOUND", via, 404)
    no_header = client.with_headers({"Authorization": f"Bearer {issue_access_token(ada.id)}"})  # as_user adds one
    by_argument = await no_header.call("in_org", {"organization_id": other.id}, via=via)
    _refused(by_argument, "ORGANIZATION_NOT_FOUND", via, 404)


@pytest.mark.parametrize("via", DOORS)
async def test_invalid_input_is_the_mapped_code(client: TestClient, via: Via) -> None:
    acme, ada, _ = await _owner_and_member(client)
    _refused(await client.as_user(ada, acme).call("note_create", {"title": ""}, via=via), "VALIDATION_ERROR", via, 422)


@pytest.mark.parametrize("via", DOORS)
async def test_without_a_mapping_codes_are_bast_s_own(errorcodes: AppFactory, via: Via) -> None:
    async with errorcodes(error_codes={}) as client:
        acme, _, bo = await _owner_and_member(client)
        _refused(await client.as_user(bo, acme).call("owner_only", via=via), "forbidden", via, 403)


@pytest.mark.parametrize("via", DOORS)
async def test_the_mapping_is_applied_once(errorcodes: AppFactory, via: Via) -> None:
    async with errorcodes(error_codes={"forbidden": "not_found", "not_found": "X"}) as client:
        acme, _, bo = await _owner_and_member(client)
        _refused(await client.as_user(bo, acme).call("owner_only", via=via), "not_found", via, 403)


async def test_status_for_maps_a_mapped_code_back(client: TestClient) -> None:
    assert status_for("FORBIDDEN") == 403
    assert status_for("TOO_LARGE") == 413
    assert status_for("ORGANIZATION_NOT_FOUND") == 404
    assert status_for("NO_ERROR_HAS_THIS_CODE") == 500  # no error carries it


TWO_TO_ONE: Final = {"forbidden": "ACCESS_DENIED", "unauthenticated": "ACCESS_DENIED"}


def test_failed_with_accepts_each_status_of_a_code_several_map_to(settings: Settings) -> None:
    configure_settings(settings.model_copy(update={"error_codes": TWO_TO_ONE}))
    assert statuses_for("ACCESS_DENIED") == {401, 403}
    assert status_for("ACCESS_DENIED") == 403  # the first key: ambiguous, as its docstring says
    assert Result(via="rest", error="ACCESS_DENIED", status=401).failed_with("ACCESS_DENIED")
    assert Result(via="rest", error="ACCESS_DENIED", status=403).failed_with("ACCESS_DENIED")
    assert not Result(via="rest", error="ACCESS_DENIED", status=404).failed_with("ACCESS_DENIED")
    assert statuses_for("forbidden") == {403}  # a Bast code mapped away still has its own status
    assert statuses_for("NO_ERROR_HAS_THIS_CODE") == {500}


async def test_two_codes_shown_as_one_both_fail_with_it_over_rest(errorcodes: AppFactory) -> None:
    async with errorcodes(error_codes=TWO_TO_ONE) as client:
        acme, _, bo = await _owner_and_member(client)
        bad_token = await client.with_headers({"Authorization": "Bearer not-a-token"}).call("who_am_i")
        assert (bad_token.status, bad_token.failed_with("ACCESS_DENIED")) == (401, True)
        denied = await client.as_user(bo, acme).call("owner_only")
        assert (denied.status, denied.failed_with("ACCESS_DENIED")) == (403, True)


async def test_audit_records_the_refusal_unchanged(client: TestClient) -> None:
    acme, _, bo = await _owner_and_member(client)
    assert (await client.as_user(bo, acme).call("owner_only")).failed_with("FORBIDDEN")
    async with context(actor=SEED, org=None):
        entries = await AuditEntry.where(action="owner_only").get()
    assert [(entry.outcome, entry.error) for entry in entries] == [("denied", "PolicyDenied")]


# --- refusals outside the pipeline ----------------------------------------------------------------------


def _code(response: httpx.Response) -> str:
    return response.json()["error"]["code"]


async def test_an_unknown_route_is_the_mapped_not_found(client: TestClient) -> None:
    response = await client.rest.get("/no/such/route")
    assert (response.status_code, _code(response)) == (404, "NOT_FOUND")


async def test_a_wrong_method_is_the_mapped_method_not_allowed(client: TestClient) -> None:
    route = rest_routes(client.app)["note_create"]
    assert route.method != "PATCH"
    response = await client.rest.patch(route.path, json={})
    assert (response.status_code, _code(response)) == (405, "METHOD_NOT_ALLOWED")


async def test_a_body_over_the_cap_is_the_mapped_too_large(errorcodes: AppFactory) -> None:
    async with errorcodes(request_max_bytes=1024) as client:
        acme = await client.orgs.create("Acme")
        ada = await client.users.create(org=acme, role="owner")
        view = client.as_user(ada, acme)
        route = rest_routes(client.app)["note_create"]
        big = {"title": "x" * 4096}
        rest = await view.rest.post(route.path, json=big)
        assert (rest.status_code, _code(rest)) == (413, "TOO_LARGE")
        graphql = await view.rest.post("/graphql", json={"query": "{ __typename }", "padding": "x" * 4096})
        assert (graphql.status_code, _code(graphql)) == (413, "TOO_LARGE")
        mcp = await view.rest.post(MCP_PATH, content=b'{"padding": "' + b"x" * 4096 + b'"}', headers=MCP_HEADERS)
        assert mcp.status_code == 413
        assert mcp.json()["error"]["data"]["code"] == "TOO_LARGE"


async def test_a_graphql_syntax_error_is_the_mapped_bad_request(client: TestClient) -> None:
    body = await client.graphql("{ whoAmI ")
    assert body["errors"][0]["extensions"]["code"] == "BAD_REQUEST"


async def test_graphql_over_get_is_the_mapped_method_not_allowed(client: TestClient) -> None:
    response = await client.rest.get("/graphql", params={"query": "{ __typename }"})
    assert (response.status_code, _code(response)) == (405, "METHOD_NOT_ALLOWED")


async def test_a_refused_cors_preflight_is_the_mapped_forbidden(errorcodes: AppFactory) -> None:
    async with errorcodes(cors_allowed_origins=["https://app.example"]) as client:
        response = await client.rest.options(
            "/graphql", headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "POST"}
        )
        assert (response.status_code, _code(response)) == (403, "FORBIDDEN")


async def test_a_refused_mcp_origin_is_the_mapped_forbidden(client: TestClient) -> None:
    response = await client.rest.post(
        MCP_PATH,
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        headers={**MCP_HEADERS, "Origin": "https://evil.example"},
    )
    assert (response.status_code, _code(response)) == (403, "FORBIDDEN")


async def test_a_refused_realtime_auth_is_the_mapped_code_before_the_close(client: TestClient) -> None:
    async with client.websocket(authenticate=False) as socket:
        answer = await socket.auth(token="not-a-token")
        assert (answer["type"], answer["error"]["code"]) == ("error", "UNAUTHENTICATED")
        with pytest.raises(WebSocketClosed) as closed:
            await socket.receive_json()
        assert closed.value.code == CloseCode.UNAUTHENTICATED


async def test_graphql_ws_refusals_carry_the_mapped_code(errorcodes: AppFactory) -> None:
    """graphql-ws closes a refused `connection_init` with nothing sent first (its protocol has no frame for it);
    the frames it does send carry the mapped code: a refused document (`error`) and a refused subscribe check
    (`next` with the error)."""
    async with errorcodes(graphql_max_subscription_document_bytes=64) as client:
        acme, _, bo = await _owner_and_member(client)
        async with client.graphql_socket(authenticate=False) as socket:
            assert await socket.init({"token": "not-a-token"}) == CloseCode.UNAUTHENTICATED
        async with client.as_user(bo, acme).graphql_socket() as socket:
            too_big = await socket.subscribe("subscription { notesAdded }" + " " * 100)
            assert too_big.error is not None
            assert too_big.error[0]["extensions"]["code"] == "BAD_REQUEST"
            denied = await socket.subscribe("subscription { notesAdded }")
            event = await denied.next()
            assert event["errors"][0]["extensions"]["code"] == "FORBIDDEN"


# --- a policy refuses with its own code (tests/apps/errorcodes.py: EmailNotVerified) ---------------------

NOT_VERIFIED = "Verify your email address first"


def _unverified(*users: User) -> None:
    """Make `users` unverified for the app's `verified` policy (the app module is rebuilt for each test)."""
    sys.modules[APP].UNVERIFIED.update(str(user.id) for user in users)


@pytest.mark.parametrize("via", DOORS)
async def test_a_policy_raising_its_own_denial_is_refused_with_its_code(client: TestClient, via: Via) -> None:
    acme, _, bo = await _owner_and_member(client)
    _unverified(bo)
    result = await client.as_user(bo, acme).call("verified_only", via=via)
    _refused(result, "EMAIL_NOT_VERIFIED", via, 403)
    assert result.message == NOT_VERIFIED


@pytest.mark.parametrize("via", DOORS)
async def test_a_verified_user_passes_the_policy(client: TestClient, via: Via) -> None:
    acme, ada, _ = await _owner_and_member(client)
    assert (await client.as_user(ada, acme).call("verified_only", via=via)).ok() == {"ok": True}


def test_an_app_code_cannot_be_a_key_of_the_mapping() -> None:
    """App codes are never mapped: the setting refuses one as a key (the full mapping above leaves it as it is)."""
    with pytest.raises(ConfigurationError) as caught:
        _settings(error_codes={"EMAIL_NOT_VERIFIED": "NOT_VERIFIED"})
    assert "ERROR_CODES" in str(caught.value) and "EMAIL_NOT_VERIFIED" not in str(caught.value)


@pytest.mark.parametrize("via", DOORS)
async def test_the_own_code_is_the_same_without_a_mapping(errorcodes: AppFactory, via: Via) -> None:
    async with errorcodes(error_codes={}) as client:
        acme, _, bo = await _owner_and_member(client)
        _unverified(bo)
        _refused(await client.as_user(bo, acme).call("verified_only", via=via), "EMAIL_NOT_VERIFIED", via, 403)


@pytest.mark.parametrize("via", DOORS)
async def test_audit_records_the_own_denial_as_denied_with_its_class(client: TestClient, via: Via) -> None:
    acme, _, bo = await _owner_and_member(client)
    _unverified(bo)
    assert (await client.as_user(bo, acme).call("verified_only", via=via)).failed_with("EMAIL_NOT_VERIFIED")
    async with context(actor=SEED, org=None):
        entries = await AuditEntry.where(action="verified_only").get()
    assert [(entry.outcome, entry.error) for entry in entries] == [("denied", "EmailNotVerified")]


async def test_a_queued_job_whose_policy_raises_is_parked_denied(client: TestClient) -> None:
    acme, _, bo = await _owner_and_member(client)
    queued = await client.as_user(bo, acme).call("queue_verified_job")
    job_id = queued.ok()
    _unverified(bo)  # unverified between queueing and running
    assert await run_pending() == 1
    status = await jobs_runtime().driver.get_status(job_id)
    assert status is not None
    assert (status.state, status.attempts, status.error) == ("denied", 1, "EmailNotVerified")
    assert sys.modules[APP].ran == []
    async with context(actor=SEED, org=None):
        entries = await AuditEntry.where(action="verified_job").get()
    assert [(entry.outcome, entry.error) for entry in entries] == [("denied", "EmailNotVerified")]


async def test_a_subscription_the_policy_refuses_carries_its_code(client: TestClient) -> None:
    acme, _, bo = await _owner_and_member(client)
    _unverified(bo)
    async with client.as_user(bo, acme).graphql_socket() as socket:
        denied = await socket.subscribe("subscription { notesVerified }")
        event = await denied.next()
        assert event["errors"][0]["extensions"]["code"] == "EMAIL_NOT_VERIFIED"
        assert event["errors"][0]["message"] == NOT_VERIFIED


async def test_a_push_to_a_user_the_policy_refuses_is_not_delivered(client: TestClient) -> None:
    acme, _, bo = await _owner_and_member(client)
    async with client.as_user(bo, acme).graphql_socket() as socket:
        subscribed = await socket.subscribe("subscription { notesVerified }")
        _unverified(bo)  # after the subscribe check: the push checks the policy again
        async with context(actor=SEED, org=acme.id, label="t") as ctx:
            ctx.emit("notes.verified", {"n": 1})
        async with asyncio.timeout(5):
            while not sys.modules[APP].refused:  # the push was checked, and refused
                await asyncio.sleep(0.01)
        sys.modules[APP].UNVERIFIED.clear()
        async with context(actor=SEED, org=acme.id, label="t") as ctx:
            ctx.emit("notes.verified", {"n": 2})
        assert (await subscribed.next())["data"] == {"notesVerified": {"n": 2}}  # the refused push never came


# --- more refusals under the mapping: rate limits, CSRF, storage links, GraphQL batches, realtime --------

LIMITED_DOORS: tuple[Via, ...] = ("rest", "graphql", "tool", "websocket")
"""The doors a rate limit applies on: an internal call is never rate limited."""


@pytest.mark.parametrize("via", LIMITED_DOORS)
async def test_a_rate_limited_call_is_the_mapped_code_with_its_retry_after(client: TestClient, via: Via) -> None:
    assert (await client.call("ping", via=via)).ok() == {"ok": True}
    second = await client.call("ping", via=via)
    _refused(second, "RATE_LIMITED", via, 429)
    assert second.message
    if via == "rest":
        assert second.raw is not None
        assert int(second.raw.headers["retry-after"]) > 0
    elif via == "graphql":
        assert second.raw is not None
        assert second.raw.json()["errors"][0]["extensions"]["retryAfter"] > 0
    else:
        assert second.details["retry_after"] > 0


async def test_a_cross_site_refusal_is_the_mapped_forbidden(client: TestClient) -> None:
    route = rest_routes(client.app)["note_create"]
    cross_site = {"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"}
    response = await client.rest.request(route.method, route.path, json={"title": "x"}, headers=cross_site)
    assert (response.status_code, _code(response)) == (403, "FORBIDDEN")
    assert response.json()["error"]["message"] == "Cross-site request refused"


def _tampered(signature: str) -> str:
    """`signature` with its first character changed: one that started with `x` stayed the same when `x` was put
    there, about one run in 64, and the link was served."""
    return ("y" if signature[:1] == "x" else "x") + signature[1:]


@pytest.mark.parametrize("signature", ["xAbC", "yAbC", "AbC", "x"])
def test_a_tampered_signature_is_never_the_signature(signature: str) -> None:
    assert _tampered(signature) != signature
    assert _tampered(signature)[1:] == signature[1:]


async def test_a_refused_storage_link_is_the_mapped_forbidden(tmp_path: Path, settings: Settings) -> None:
    configure_settings(settings.model_copy(update={"error_codes": UPPER}))
    disk = LocalDisk("local", tmp_path / "root", url="http://testserver", signing_key=b"k" * 32)
    await disk.put("a.txt", b"hello")
    link = urlsplit(await disk.download_link("a.txt"))
    query = dict(parse_qsl(link.query))
    tampered = urlunsplit(link._replace(query=urlencode({**query, "signature": _tampered(query["signature"])})))
    app = Starlette(routes=storage_routes({"local": disk}))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as http:
        assert (await http.get(urlunsplit(link))).content == b"hello"  # the link itself is good
        response = await http.get(tampered)
    assert (response.status_code, _code(response)) == (403, "FORBIDDEN")


async def test_a_batched_graphql_post_is_the_mapped_bad_request(client: TestClient) -> None:
    response = await client.rest.post("/graphql", json=[{"query": "{ __typename }"}])
    assert (response.status_code, _code(response)) == (400, "BAD_REQUEST")
    assert response.json()["error"]["message"] == "Batching is not enabled"


@pytest.mark.parametrize("via", DOORS)
async def test_an_organization_refused_as_forbidden_is_the_mapped_forbidden(errorcodes: AppFactory, via: Via) -> None:
    """`ORGANIZATION_REFUSAL=forbidden`: the header's refusal is a 403 `forbidden`, shown mapped; an organization
    named by an argument is still `organization_not_found` (that setting is for the header alone)."""
    async with errorcodes(organization_refusal="forbidden") as client:
        _, ada, _ = await _owner_and_member(client)
        other = await client.orgs.create("Other")
        by_header = await client.as_user(ada, other).call("who_am_i", via=via)
        _refused(by_header, "FORBIDDEN", via, 403)
        assert by_header.message == "You are not a member of this organization"
        no_header = client.with_headers({"Authorization": f"Bearer {issue_access_token(ada.id)}"})
        by_argument = await no_header.call("in_org", {"organization_id": other.id}, via=via)
        _refused(by_argument, "ORGANIZATION_NOT_FOUND", via, 404)


async def test_error_codes_from_the_environment_rename_a_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None
) -> None:
    """A real `Bast(...)` build reading its settings from the environment: `ERROR_CODES` as JSON."""
    environment = {
        "ERROR_CODES": '{"forbidden": "ACCESS_DENIED"}',
        "DATABASE_URL": test_database_url(tmp_path),
        "APP_KEY": "test-secret-key-at-least-32-bytes-long",
        "REALTIME_BROKER": "memory",
        "RATE_LIMIT_STORE": "memory",
        "QUEUE_DRIVER": "memory",
    }
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(bast_settings, "_settings", None)
    sys.modules.pop(APP, None)
    app = Bast(modules=[APP], features=FEATURES)
    assert app.settings.error_codes == {"forbidden": "ACCESS_DENIED"}
    engine = app.database.engine
    try:
        await create_tables(engine)
        async with TestClient(app) as client:
            acme, _, bo = await _owner_and_member(client)
            for via in DOORS:
                _refused(await client.as_user(bo, acme).call("owner_only", via=via), "ACCESS_DENIED", via, 403)
    finally:
        try:
            await drop_tables(engine)
        finally:
            await engine.dispose()
            bast_db.reset()


def _denial(rejected: WebSocketRejected) -> tuple[int | None, str]:
    return rejected.status, _json.loads(rejected.body)["error"]["code"]


async def test_a_refused_realtime_origin_is_the_mapped_forbidden(client: TestClient) -> None:
    with pytest.raises(WebSocketRejected) as rejected:
        async with client.websocket(headers={"Origin": "https://evil.example"}):
            pass
    assert _denial(rejected.value) == (403, "FORBIDDEN")


async def test_too_many_realtime_sockets_waiting_is_the_mapped_too_many_connections(errorcodes: AppFactory) -> None:
    async with errorcodes(realtime_max_pending_per_address=1) as client, client.websocket(authenticate=False):
        with pytest.raises(WebSocketRejected) as rejected:
            async with client.websocket(authenticate=False):
                pass
        assert _denial(rejected.value) == (429, "TOO_MANY_CONNECTIONS")


async def test_an_unknown_realtime_action_is_the_mapped_not_found(client: TestClient) -> None:
    async with client.websocket() as socket:
        answer = await socket.call("no_such_action")
    assert answer["type"] == "error"
    assert (answer["error"]["code"], answer["error"]["message"]) == ("NOT_FOUND", "Unknown action")


AUDITED_DOORS: tuple[Via, ...] = ("rest", "graphql", "tool", "internal")
"""The doors a refused credential is audited on for the action it called: the realtime door refuses one at `auth`,
before any call names an action."""


@pytest.mark.parametrize("via", AUDITED_DOORS)
async def test_audit_records_an_expired_token_as_unauthenticated_with_no_credential(
    client: TestClient, via: Via
) -> None:
    """An expired Bast access token on a mutating, audited action: denied, `Unauthenticated` (the class family, as
    for any refused credential), and no credential named (a bare access token is no named credential)."""
    _, ada, _ = await _owner_and_member(client)
    token = issue_access_token(ada.id, generation=ada.session_generation or 0, ttl=-5)
    result = await client.with_headers({"Authorization": f"Bearer {token}"}).call("owner_only", via=via)
    _refused(result, "SESSION_EXPIRED", via, 401)
    async with context(actor=SEED, org=None):
        entries = await AuditEntry.where(action="owner_only").get()
    assert [(entry.outcome, entry.error, entry.credential) for entry in entries] == [
        ("denied", "Unauthenticated", None)
    ]
