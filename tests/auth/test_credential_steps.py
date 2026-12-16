"""An app's own credential steps (`Bast(credential_steps=...)`, `bast.auth.CredentialStep`): the app decides
which user a request's credential stands for; Bast still checks the account, the organization membership and
its role, then runs the same pipeline. Every door that resolves a caller from headers runs the same steps:
REST, GraphQL, the MCP tool door, the realtime WebSocket, and the test client's internal calls.

The app here (tests/apps/sessionshop.py) keeps opaque session tokens in its own table, each with its own expiry,
and gives an expired one its own code (`SESSION_EXPIRED`).
"""

import hashlib
import secrets
import sys
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from starlette.datastructures import Headers

from bast import Actor, Bast, Settings
from bast._context import context, system
from bast.actors import ActorRef
from bast.auth import BUILTIN_CREDENTIALS, Credential, User
from bast.database import engine as bast_db
from bast.errors import ConfigurationError, CredentialExpired, InvalidInput, Unauthenticated
from bast.hooks import get_hooks
from bast.realtime import CloseCode
from bast.mcp import tokens as _mcp_tokens  # noqa: F401  # pyright: ignore[reportUnusedImport]  # registers once, outside any snapshot
from bast.testing import TestClient
from bast.testing.database import create_tables, drop_tables, test_database_url
from bast.testing.fakes import JobsFake
from tests.support.mcp_tokens import make_token

SHOP = "tests.apps.sessionshop"
SHOP_ORGS = "tests.apps.sessionshop_orgs"  # served only with organizations: an organization argument needs them
FEATURES = ("database", "auth", "organizations", "audit", "mcp", "realtime", "jobs")
DOORS = ("rest", "graphql", "tool", "websocket", "internal")
SEED = system("seed")


class SessionExpired(Unauthenticated):
    """The app's own refusal for a session past its expiry."""

    code = "SESSION_EXPIRED"
    default_message = "Your session has expired"


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class AppSessions:
    """The app's credential step: `Authorization: Bearer app_<secret>`, looked up by its hash."""

    def __init__(self) -> None:
        self.seen: list[Mapping[str, str]] = []

    async def authenticate(self, headers: Mapping[str, str]) -> Credential | None:
        from tests.apps.sessionshop import AppSession

        self.seen.append(headers)
        authorization = headers.get("authorization", "")
        if not authorization.startswith("Bearer app_"):
            return None
        row = await AppSession.where(token_hash=_hash(authorization.removeprefix("Bearer "))).first()
        if row is None:
            raise Unauthenticated("Invalid session")
        if row.expires_at <= datetime.now(UTC):
            raise SessionExpired()
        return Credential(user_id=row.user_id, generation=row.generation, id=row.uid)


type ShopFactory = Callable[..., AbstractAsyncContextManager[TestClient]]


@pytest.fixture
def shop(tmp_path: Path, settings: Settings, fresh_process: None) -> ShopFactory:
    """Build and run the shop: `async with shop(steps=[...], features=...) as client`."""

    @asynccontextmanager
    async def build(
        *,
        steps: Sequence[Any] | None = None,
        features: Sequence[str] = FEATURES,
        mcp_caller_steps: Sequence[Any] | None = None,
        **overrides: Any,
    ) -> AsyncIterator[TestClient]:
        sys.modules.pop(SHOP, None)
        sys.modules.pop(SHOP_ORGS, None)
        configured = settings.model_copy(
            update={
                "database_url": test_database_url(tmp_path),
                "realtime_broker": "memory",
                "rate_limit_store": "memory",
                "queue_driver": "memory",
                **overrides,
            }
        )
        app = Bast(
            modules=[SHOP, SHOP_ORGS] if "organizations" in features else [SHOP],
            features=tuple(features),
            settings=configured,
            credential_steps=[AppSessions()] if steps is None else steps,
            mcp_caller_steps=mcp_caller_steps,
        )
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
async def client(shop: ShopFactory) -> AsyncIterator[TestClient]:
    async with shop() as running:
        yield running


async def sign_in(user: User, *, expires_in: timedelta = timedelta(hours=12)) -> tuple[str, str]:
    """A session of the app's for `user`: its token and its uid."""
    from tests.apps.sessionshop import AppSession

    token = f"app_{secrets.token_urlsafe(24)}"
    uid = secrets.token_hex(8)
    async with context(actor=SEED, org=None):
        current = await User.find_or_fail(user.id)
        await AppSession(
            token_hash=_hash(token),
            uid=uid,
            user_id=user.id,
            generation=current.session_generation or 0,
            expires_at=datetime.now(UTC) + expires_in,
        ).save()
    return token, uid


async def end(uid: str) -> None:
    """End the app's session `uid`, as its own sign-out would."""
    from tests.apps.sessionshop import AppSession

    async with context(actor=SEED, org=None):
        await (await AppSession.where(uid=uid).first_or_fail()).delete()


def bearer(token: str, org: int | None = None) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {token}"}
    if org is not None:
        headers["X-Organization"] = str(org)
    return headers


# --- every door runs the app's step --------------------------------------------------------------------


@pytest.mark.parametrize("via", DOORS)
async def test_every_door_acts_as_the_steps_user_with_the_membership_role(client: TestClient, via: str) -> None:
    acme = await client.orgs.create("Acme")
    ada = await client.users.create(org=acme, role="owner")
    token, uid = await sign_in(ada)
    answer = (await client.with_headers(bearer(token, acme.id)).call("who_am_i", via=via)).ok()  # type: ignore[arg-type]
    assert answer == {
        "type": "user",
        "id": str(ada.id),
        "roles": ["owner"],
        "organization_id": acme.id,
        "credential_id": uid,
    }


@pytest.mark.parametrize("via", DOORS)
async def test_an_organization_argument_checks_the_steps_user_on_every_door(client: TestClient, via: str) -> None:
    """The organization an action takes from its argument (#172) gets the same membership check, and the
    call keeps its credential id; a non-member gets the one not-found answer."""
    acme = await client.orgs.create("Acme")
    other = await client.orgs.create("Other")
    ada = await client.users.create(org=acme, role="owner")
    token, uid = await sign_in(ada)
    view = client.with_headers(bearer(token))
    answer = (await view.call("who_am_i_in", {"organization_id": acme.id}, via=via)).ok()  # type: ignore[arg-type]
    assert (answer["roles"], answer["organization_id"], answer["credential_id"]) == (["owner"], acme.id, uid)
    refused = await view.call("who_am_i_in", {"organization_id": other.id}, via=via)  # type: ignore[arg-type]
    assert refused.failed_with("organization_not_found")


async def test_one_graphql_request_resolves_each_argument_organization_on_its_own(client: TestClient) -> None:
    """The per-request caller is cached by the organization argument's value too: a member of two
    organizations gets each one's role in one request, and a non-member field fails alone."""
    acme = await client.orgs.create("Acme")
    globex = await client.orgs.create("Globex")
    other = await client.orgs.create("Other")
    ada = await client.users.create(org=acme, role="owner")
    from bast.organizations import Membership

    async with context(actor=SEED, org=None):
        await Membership(user_id=ada.id, organization_id=globex.id, role="member").save()
    token, uid = await sign_in(ada)
    body = await client.with_headers(bearer(token)).graphql(
        "query($a: Int!, $g: Int!, $o: Int!) {"
        " a: whoAmIIn(organizationId: $a) g: whoAmIIn(organizationId: $g) o: whoAmIIn(organizationId: $o) }",
        {"a": acme.id, "g": globex.id, "o": other.id},
    )
    data = body["data"]
    assert (data["a"]["roles"], data["a"]["organization_id"], data["a"]["credential_id"]) == (["owner"], acme.id, uid)
    assert (data["g"]["roles"], data["g"]["organization_id"], data["g"]["credential_id"]) == (["member"], globex.id, uid)
    assert data["o"] is None
    assert [(e["path"], e["extensions"]["code"]) for e in body["errors"]] == [(["o"], "organization_not_found")]


@pytest.mark.parametrize("via", DOORS)
async def test_a_policy_refuses_the_steps_user_on_every_door(client: TestClient, via: str) -> None:
    acme = await client.orgs.create("Acme")
    bo = await client.users.create(org=acme, role="member")
    token, _ = await sign_in(bo)
    result = await client.with_headers(bearer(token, acme.id)).call("owner_only", via=via)  # type: ignore[arg-type]
    assert result.failed_with("forbidden")


@pytest.mark.parametrize("via", DOORS)
async def test_an_expired_session_gets_the_apps_own_code_on_every_door(client: TestClient, via: str) -> None:
    acme = await client.orgs.create("Acme")
    ada = await client.users.create(org=acme, role="owner")
    token, _ = await sign_in(ada, expires_in=timedelta(seconds=-1))
    result = await client.with_headers(bearer(token, acme.id)).call("who_am_i", via=via)  # type: ignore[arg-type]
    assert result.failed_with("SESSION_EXPIRED")
    assert result.message == "Your session has expired"


@pytest.mark.parametrize("via", DOORS)
async def test_an_inactive_account_is_refused_on_every_door(client: TestClient, via: str) -> None:
    acme = await client.orgs.create("Acme")
    ada = await client.users.create(org=acme, role="owner")
    token, _ = await sign_in(ada)
    async with context(actor=SEED, org=None):
        user = await User.find_or_fail(ada.id)
        user.is_active = False
        await user.save()
    for headers in (bearer(token), bearer(token, acme.id)):
        result = await client.with_headers(headers).call("who_am_i", via=via)  # type: ignore[arg-type]
        assert result.failed_with("unauthenticated"), headers


@pytest.mark.parametrize("via", DOORS)
async def test_a_session_whose_user_is_gone_is_refused_on_every_door(client: TestClient, via: str) -> None:
    """The app's session outlived its user: a step that answers for an id with no account signs nobody in."""
    from tests.apps.sessionshop import AppSession

    acme = await client.orgs.create("Acme")
    token = f"app_{secrets.token_urlsafe(24)}"
    async with context(actor=SEED, org=None):
        await AppSession(
            token_hash=_hash(token),
            uid=secrets.token_hex(8),
            user_id=987_654,
            generation=0,
            expires_at=datetime.now(UTC) + timedelta(hours=1),
        ).save()
    for headers in (bearer(token), bearer(token, acme.id)):
        result = await client.with_headers(headers).call("who_am_i", via=via)  # type: ignore[arg-type]
        assert result.failed_with("unauthenticated"), headers


@pytest.mark.parametrize("via", DOORS)
async def test_the_step_cannot_put_a_user_in_an_organization_they_are_not_a_member_of(
    client: TestClient, via: str
) -> None:
    acme = await client.orgs.create("Acme")
    other = await client.orgs.create("Other")
    ada = await client.users.create(org=acme, role="owner")
    token, _ = await sign_in(ada)
    result = await client.with_headers(bearer(token, other.id)).call("who_am_i", via=via)  # type: ignore[arg-type]
    assert result.failed_with("forbidden")


@pytest.mark.parametrize("via", DOORS)
async def test_bast_access_tokens_are_refused_when_the_built_in_step_is_left_out(
    client: TestClient, via: str
) -> None:
    acme = await client.orgs.create("Acme")
    ada = await client.users.create(org=acme, role="owner")
    result = await client.as_user(ada).call("who_am_i", via=via)  # type: ignore[arg-type]  # a Bast JWT
    assert result.failed_with("unauthenticated")


async def test_an_api_key_is_refused_when_the_built_in_step_is_left_out(client: TestClient) -> None:
    acme = await client.orgs.create("Acme")
    key = await client.api_keys.create(org=acme, role="owner")
    assert (await client.as_api_key(key).call("who_am_i")).failed_with("unauthenticated")


async def test_no_credential_is_anonymous(client: TestClient) -> None:
    assert (await client.anonymous().call("who_am_i")).failed_with("forbidden")


async def test_an_unknown_app_token_is_the_steps_own_refusal(client: TestClient) -> None:
    result = await client.with_headers(bearer("app_nope")).call("who_am_i")
    assert result.failed_with("unauthenticated")
    assert result.message == "Invalid session"


async def test_the_step_sees_the_requests_headers(shop: ShopFactory) -> None:
    step = AppSessions()
    async with shop(steps=[step]) as client:
        await client.with_headers({"Authorization": "Bearer app_x", "X-Trace": "t1"}).call("who_am_i")
    assert step.seen and step.seen[-1].get("x-trace") == "t1"


# --- the built-in step kept after the app's -------------------------------------------------------------


async def test_the_built_in_step_answers_what_the_apps_step_passes_on(shop: ShopFactory) -> None:
    async with shop(steps=[AppSessions(), BUILTIN_CREDENTIALS]) as client:
        acme = await client.orgs.create("Acme")
        ada = await client.users.create(org=acme, role="owner")
        token, uid = await sign_in(ada)
        by_jwt = (await client.as_user(ada).call("who_am_i")).ok()
        assert (by_jwt["id"], by_jwt["roles"], by_jwt["credential_id"]) == (str(ada.id), ["owner"], None)
        by_app = (await client.with_headers(bearer(token, acme.id)).call("who_am_i")).ok()
        assert (by_app["id"], by_app["credential_id"]) == (str(ada.id), uid)
        key = await client.api_keys.create(org=acme, role="owner")
        assert (await client.as_api_key(key).call("who_am_i")).ok()["type"] == "api_key"


# --- revoking exactly one session ---------------------------------------------------------------------


async def test_end_session_ends_only_the_session_it_came_with(client: TestClient) -> None:
    acme = await client.orgs.create("Acme")
    ada = await client.users.create(org=acme, role="owner")
    laptop, _ = await sign_in(ada)
    phone, _ = await sign_in(ada)
    assert (await client.with_headers(bearer(laptop, acme.id)).call("end_session")).ok() == {"ended": 1}
    assert (await client.with_headers(bearer(laptop, acme.id)).call("who_am_i")).failed_with("unauthenticated")
    assert (await client.with_headers(bearer(phone, acme.id)).call("who_am_i")).ok()["id"] == str(ada.id)


async def test_the_credential_id_is_not_audited(client: TestClient) -> None:
    from bast.audit import AuditEntry

    acme = await client.orgs.create("Acme")
    ada = await client.users.create(org=acme, role="owner")
    token, uid = await sign_in(ada)
    await client.with_headers(bearer(token, acme.id)).call("end_session")
    async with context(actor=SEED, org=None):
        [entry] = await AuditEntry.where(action="end_session").get()
    assert (entry.actor_type, entry.actor_id, entry.credential) == ("user", str(ada.id), None)
    assert uid not in repr(entry.inputs)


# --- jobs run as the user ------------------------------------------------------------------------------


async def test_a_job_queued_by_the_steps_user_runs_as_that_member(client: TestClient) -> None:
    from tests.apps import sessionshop

    acme = await client.orgs.create("Acme")
    ada = await client.users.create(org=acme, role="owner")
    token, _ = await sign_in(ada)
    assert (await client.with_headers(bearer(token, acme.id)).call("queue_who")).ok() == {"queued": True}
    assert await JobsFake.for_app(client.app).run_all() == 1
    # A job has no credential: it runs as the user, looked up again, with no credential id.
    assert sessionshop.runs == [(Actor(type="user", id=str(ada.id), roles=frozenset({"owner"})), acme.id, None)]
    resolver = get_hooks().actors
    assert resolver is not None
    actor = await resolver.resolve(ActorRef(type="user", id=str(ada.id), organization_id=acme.id))
    assert actor.roles == frozenset({"owner"})


# --- without organizations: the user's app-wide roles ----------------------------------------------------


@pytest.mark.parametrize("via", DOORS)
async def test_without_organizations_the_user_gets_their_app_wide_roles(shop: ShopFactory, via: str) -> None:
    async with shop(features=("database", "auth", "audit", "mcp", "realtime")) as client:
        ada = await client.users.create(roles=["owner"])
        token, uid = await sign_in(ada)
        view = client.with_headers(bearer(token))
        answer = (await view.call("who_am_i", via=via)).ok()  # type: ignore[arg-type]
        assert answer == {"type": "user", "id": str(ada.id), "roles": ["owner"], "organization_id": None, "credential_id": uid}
        refused = await client.with_headers(bearer(token, 1)).call("who_am_i", via=via)  # type: ignore[arg-type]
        assert refused.failed_with("validation_error")  # no organizations: the header is refused, as for Bast's tokens
        async with context(actor=SEED, org=None):
            user = await User.find_or_fail(ada.id)
            user.is_active = False
            await user.save()
        assert (await view.call("who_am_i", via=via)).failed_with("unauthenticated")  # type: ignore[arg-type]


# --- what the app gives is checked when the app is built ---------------------------------------------


def _build(settings: Settings, tmp_path: Path, **options: Any) -> Bast:
    sys.modules.pop(SHOP, None)
    return Bast(
        modules=[SHOP],
        features=options.pop("features", ("database", "auth")),
        settings=settings.model_copy(update={"database_url": test_database_url(tmp_path)}),
        **options,
    )


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"features": ("database",), "credential_steps": [AppSessions()]}, "needs the 'auth' feature"),
        ({"credential_steps": []}, "at least one"),
        ({"credential_steps": [object()]}, "authenticate"),
        ({"credential_steps": [AppSessions]}, "an instance"),
        ({"credential_steps": [BUILTIN_CREDENTIALS, BUILTIN_CREDENTIALS]}, "once"),
        ({"credential_steps": [BUILTIN_CREDENTIALS, AppSessions()]}, "last"),
    ],
)
def test_bad_credential_steps_stop_the_build(
    settings: Settings, tmp_path: Path, fresh_process: None, options: dict[str, Any], message: str
) -> None:
    with pytest.raises(ConfigurationError, match=message):
        _build(settings, tmp_path, **options)
    bast_db.reset()


@pytest.mark.parametrize("user_id", [0, -3, True, "1", 1.0, None])
def test_a_credential_needs_a_positive_integer_user_id(user_id: Any) -> None:
    with pytest.raises(ConfigurationError, match="user_id"):
        Credential(user_id=user_id, generation=0)


@pytest.mark.parametrize("generation", [-1, True, "0", 0.0, None])
def test_a_credential_needs_the_users_session_generation(generation: Any) -> None:
    with pytest.raises(ConfigurationError, match="generation"):
        Credential(user_id=1, generation=generation)


def test_a_credential_id_is_text() -> None:
    with pytest.raises(ConfigurationError, match="id"):
        Credential(user_id=1, generation=0, id=5)  # type: ignore[arg-type]
    assert Credential(user_id=1, generation=0).id is None


def test_the_credential_id_is_left_out_of_reprs() -> None:
    from bast._context import Context
    from bast.hooks import Caller

    assert "sess-7" not in repr(Caller(credential_id="sess-7"))
    assert "sess-7" not in repr(Context(actor=SEED, organization_id=None, credential_id="sess-7"))


async def test_headers_reach_the_step_as_a_mapping(shop: ShopFactory) -> None:
    step = AppSessions()
    async with shop(steps=[step]) as client:
        await client.with_headers(bearer("app_x")).call("who_am_i", via="graphql")
    assert isinstance(step.seen[-1], Headers)


# --- what it costs, and personal MCP tokens beside it -------------------------------------------------


async def test_the_app_step_and_the_membership_check_share_one_caller_lookup(client: TestClient) -> None:
    from tests.support.caller_counts import count_caller_queries

    acme = await client.orgs.create("Acme")
    ada = await client.users.create(org=acme, role="owner")
    token, _ = await sign_in(ada)
    view = client.with_headers(bearer(token, acme.id))
    with count_caller_queries(client.app.database.engine) as counts:
        assert (await view.call("who_am_i")).ok()["roles"] == ["owner"]
    # One checkout and transaction: the app's own query, then the account and membership in one more.
    assert (counts.caller_checkouts, counts.caller_transactions, counts.caller_statements) == (1, 1, 2), counts
    assert counts.lookups == ["caller.resolve"]


async def test_a_personal_mcp_token_still_works_beside_the_apps_step(client: TestClient) -> None:
    acme = await client.orgs.create("Acme")
    ada = await client.users.create(org=acme, role="owner")
    token = await make_token(ada.id, acme.id)
    answer = (await client.with_headers(bearer(token)).tool("who_am_i", {})).ok()
    assert (answer["id"], answer["roles"], answer["organization_id"]) == (str(ada.id), ["owner"], acme.id)
    # REST never takes a personal token: the app's step does not know it, and Bast's own step is left out.
    assert (await client.with_headers(bearer(token)).call("who_am_i")).failed_with("unauthenticated")


# --- signing out everywhere ends the app's sessions too ---------------------------------------------


@pytest.mark.parametrize("via", DOORS)
async def test_signing_out_everywhere_ends_the_apps_sessions_on_every_door(client: TestClient, via: str) -> None:
    acme = await client.orgs.create("Acme")
    ada = await client.users.create(org=acme, role="owner")
    token, _ = await sign_in(ada)
    view = client.with_headers(bearer(token, acme.id))
    assert (await view.call("sign_out_everywhere")).ok()
    for headers in (bearer(token), bearer(token, acme.id)):
        refused = await client.with_headers(headers).call("who_am_i", via=via)  # type: ignore[arg-type]
        assert refused.failed_with("unauthenticated"), headers
    fresh, _ = await sign_in(ada)  # a session made after it carries the new generation
    assert (await client.with_headers(bearer(fresh, acme.id)).call("who_am_i", via=via)).ok()["id"] == str(ada.id)  # type: ignore[arg-type]


async def test_signing_out_everywhere_ends_the_apps_sessions_without_organizations(shop: ShopFactory) -> None:
    async with shop(features=("database", "auth", "audit")) as client:
        ada = await client.users.create(roles=["owner"])
        token, _ = await sign_in(ada)
        view = client.with_headers(bearer(token))
        assert (await view.call("sign_out_everywhere")).ok()
        assert (await view.call("who_am_i")).failed_with("unauthenticated")


# --- ambiguous credentials are refused, as Bast's own step refuses them --------------------------------


@pytest.mark.parametrize(
    "raw",
    [
        [(b"authorization", b"Bearer app_one"), (b"authorization", b"Bearer app_two")],
        [(b"authorization", b"Bearer app_one"), (b"Authorization", b"Bearer app_two")],
        [(b"x-api-key", b"one"), (b"x-api-key", b"two")],
        [(b"authorization", b"Bearer app_one"), (b"x-api-key", b"bast_x_y")],
    ],
)
async def test_ambiguous_credentials_are_refused_before_any_step_runs(shop: ShopFactory, raw: list[tuple[bytes, bytes]]) -> None:
    from bast.doors import resolve_caller

    step = AppSessions()
    async with shop(steps=[step]) as client:
        spec = client.app.specs[[s.name for s in client.app.specs].index("who_am_i")]
        with pytest.raises(InvalidInput):
            await resolve_caller(spec, Headers(raw=raw), client.app.settings)
    assert step.seen == []


async def test_both_credential_headers_at_once_are_a_validation_error_over_rest(client: TestClient) -> None:
    acme = await client.orgs.create("Acme")
    ada = await client.users.create(org=acme, role="owner")
    token, _ = await sign_in(ada)
    key = await client.api_keys.create(org=acme, role="owner")
    result = await client.with_headers(bearer(token, acme.id) | {"X-API-Key": key.secret}).call("who_am_i")
    assert result.failed_with("validation_error")


# --- public actions, organizations without credentials, a step that fails --------------------------------


@pytest.mark.parametrize("via", DOORS)
async def test_a_public_action_still_resolves_and_refuses_app_credentials(client: TestClient, via: str) -> None:
    acme = await client.orgs.create("Acme")
    ada = await client.users.create(org=acme, role="owner")
    token, uid = await sign_in(ada)
    expired, _ = await sign_in(ada, expires_in=timedelta(seconds=-1))
    answer = (await client.with_headers(bearer(token, acme.id)).call("public_who", via=via)).ok()  # type: ignore[arg-type]
    # Ruling R14: a public action runs in no organization, as the caller the credential stands for.
    assert answer == {"type": "user", "id": str(ada.id), "organization_id": None, "credential_id": uid}
    assert (await client.with_headers(bearer(expired)).call("public_who", via=via)).failed_with("SESSION_EXPIRED")  # type: ignore[arg-type]
    assert (await client.anonymous().call("public_who", via=via)).ok()["type"] == "anonymous"  # type: ignore[arg-type]


@pytest.mark.parametrize("via", DOORS)
async def test_an_organization_without_credentials_is_unauthenticated(client: TestClient, via: str) -> None:
    acme = await client.orgs.create("Acme")
    result = await client.with_headers({"X-Organization": str(acme.id)}).call("who_am_i", via=via)  # type: ignore[arg-type]
    assert result.failed_with("unauthenticated")


class Broken:
    async def authenticate(self, headers: Mapping[str, str]) -> Credential | None:
        raise RuntimeError("the session store's password is hunter2")


@pytest.mark.parametrize("via", ["rest", "graphql", "tool"])
async def test_a_step_that_fails_is_an_internal_error_that_shows_nothing(shop: ShopFactory, via: str) -> None:
    async with shop(steps=[Broken()]) as client:
        result = await client.with_headers(bearer("app_x")).call("who_am_i", via=via)  # type: ignore[arg-type]
    assert result.failed_with("internal_error")
    assert "hunter2" not in repr(result)


async def test_no_credential_costs_no_caller_query(client: TestClient) -> None:
    from tests.support.caller_counts import count_caller_queries

    with count_caller_queries(client.app.database.engine) as counts:
        assert (await client.anonymous().call("public_who")).ok()["type"] == "anonymous"
    # The step runs in the caller lookup, which takes the REST request's own connection (the action uses it next),
    # but a step that answers None without reading costs no transaction and no statement.
    assert (counts.caller_checkouts, counts.caller_transactions, counts.caller_statements) == (1, 0, 0), counts


# --- an open connection learns its session ended ----------------------------------------------------


class CookieSessions:
    """An app step that reads its session from a cookie, as a browser app's might."""

    def __init__(self) -> None:
        self.cookies: list[str | None] = []

    async def authenticate(self, headers: Mapping[str, str]) -> Credential | None:
        from tests.apps.sessionshop import AppSession

        cookie = headers.get("cookie")
        self.cookies.append(cookie)
        if cookie is None or not cookie.startswith("sid="):
            return None
        row = await AppSession.where(token_hash=_hash(cookie.removeprefix("sid="))).first()
        return None if row is None else Credential(user_id=row.user_id, generation=row.generation, id=row.uid)


async def test_a_cookie_on_the_realtime_handshake_never_reaches_a_step(shop: ShopFactory) -> None:
    """WebSockets are not bound by CORS, so a browser sends its cookies to a socket any page opens: the
    connection's credential is only ever the `auth` message's."""
    step = CookieSessions()
    async with shop(steps=[step], features=("database", "auth", "realtime")) as client:
        ada = await client.users.create()
        token, _ = await sign_in(ada)
        assert (await client.with_headers({"Cookie": f"sid={token}"}).call("who_am_i", via="rest")).ok()["id"] == str(ada.id)
        step.cookies.clear()
        async with client.anonymous().websocket(
            authenticate=False, headers={"cookie": f"sid={token}", "origin": client.app.settings.app_url}
        ) as socket:
            answer = await socket.auth()
            assert answer.get("actor", {}).get("type") != "user", answer
        assert step.cookies and set(step.cookies) == {None}


async def test_a_cookie_on_the_graphql_socket_handshake_never_reaches_a_step(shop: ShopFactory) -> None:
    """The GraphQL subscription socket takes its credential from `connection_init` only, as /realtime does."""
    step = CookieSessions()
    async with shop(steps=[step], features=("database", "auth", "realtime")) as client:
        ada = await client.users.create()
        token, _ = await sign_in(ada)
        async with client.anonymous().graphql_socket(
            authenticate=False, headers={"cookie": f"sid={token}", "origin": client.app.settings.app_url}
        ) as socket:
            await socket.init({})
        assert step.cookies and set(step.cookies) == {None}


async def test_a_realtime_connection_closes_once_its_app_session_is_ended(shop: ShopFactory) -> None:
    async with shop(realtime_recheck_interval=1) as client:
        acme = await client.orgs.create("Acme")
        ada = await client.users.create(org=acme, role="owner")
        token, uid = await sign_in(ada)
        async with client.with_headers(bearer(token, acme.id)).websocket() as ws:
            await end(uid)
            assert await ws.closed(timeout=6) == 4441


class ExpiringAppSessions(AppSessions):
    """`AppSessions`, refusing a session past its expiry with Bast's own `CredentialExpired`."""

    async def authenticate(self, headers: Mapping[str, str]) -> Credential | None:
        try:
            return await super().authenticate(headers)
        except SessionExpired:
            raise CredentialExpired() from None


async def test_a_realtime_connection_closes_4440_once_its_app_session_expires(shop: ShopFactory) -> None:
    """A re-check refused with `CredentialExpired` closes "Token expired" (4440), not "Credential revoked": the app's
    session had no `exp` Bast could watch, so only the re-check sees it end."""
    async with shop(steps=[ExpiringAppSessions()], realtime_recheck_interval=1) as client:
        acme = await client.orgs.create("Acme")
        ada = await client.users.create(org=acme, role="owner")
        token, _ = await sign_in(ada, expires_in=timedelta(seconds=1))
        async with client.with_headers(bearer(token, acme.id)).websocket() as ws:
            assert await ws.closed(timeout=6) == CloseCode.EXPIRED == 4440
            assert ws.close_reason == "Token expired"


async def test_a_sign_out_that_raises_credentials_changed_closes_the_users_sockets_at_once(
    shop: ShopFactory,
) -> None:
    """`end_session` emits `bast.events.CREDENTIALS_CHANGED`: the user's sockets are re-checked then, not at the
    interval (an hour here)."""
    async with shop(realtime_recheck_interval=3600) as client:
        acme = await client.orgs.create("Acme")
        ada = await client.users.create(org=acme, role="owner")
        token, _ = await sign_in(ada)
        other, _ = await sign_in(ada)
        async with client.with_headers(bearer(token, acme.id)).websocket() as ws:
            assert (await client.with_headers(bearer(token, acme.id)).call("end_session")).ok() == {"ended": 1}
            assert await ws.closed(timeout=6) == 4441
        async with client.with_headers(bearer(other, acme.id)).websocket() as ws:  # the other session lives on
            assert (await client.with_headers(bearer(other, acme.id)).call("who_am_i")).ok()["id"] == str(ada.id)


async def test_a_graphql_subscription_ends_once_its_app_session_is_ended(shop: ShopFactory) -> None:
    async with shop(realtime_recheck_interval=1) as client:
        acme = await client.orgs.create("Acme")
        ada = await client.users.create(org=acme, role="owner")
        token, uid = await sign_in(ada)
        view = client.with_headers(bearer(token, acme.id))
        async with view.graphql_socket() as socket:
            subscribed = await socket.subscribe("subscription { alertsRaised }")
            assert (await view.call("raise_alert", {"text": "hi"})).ok()
            assert await subscribed.next()
            await end(uid)
            assert await socket.closed(timeout=6) == 4441


# --- the MCP door's own caller steps replace the credential steps there ---------------------------------


async def test_mcp_caller_steps_replace_the_credential_steps_on_the_mcp_door(shop: ShopFactory) -> None:
    from bast.hooks import Caller

    tools = Actor(type="service", id="tools", roles=frozenset({"owner"}))

    class FixedTools:
        async def resolve(self, spec: Any, headers: Any, caller: Caller) -> Caller:
            return Caller(tools, None)  # the MCP door's own: the app's credential steps are not asked

    async with shop(features=("database", "auth", "mcp"), mcp_caller_steps=[FixedTools()]) as client:
        ada = await client.users.create(roles=["owner"])
        token, uid = await sign_in(ada)
        view = client.with_headers(bearer(token))
        on_mcp = (await view.call("who_am_i", via="tool")).ok()
        assert (on_mcp["type"], on_mcp["id"], on_mcp["credential_id"]) == ("service", "tools", None)
        on_rest = (await view.call("who_am_i", via="rest")).ok()  # the other doors still run the app's step
        assert (on_rest["id"], on_rest["credential_id"]) == (str(ada.id), uid)


# --- resolve_request, which runs Bast's own step only ---------------------------------------------------


async def test_resolve_request_is_refused_when_bast_tokens_are_turned_off(client: TestClient) -> None:
    from bast.auth import resolve_request

    with pytest.raises(ConfigurationError, match="credential_steps"):
        await resolve_request({}, client.app.settings)


async def test_resolve_request_still_works_beside_the_built_in_step(shop: ShopFactory) -> None:
    from bast.auth import resolve_request

    async with shop(steps=[AppSessions(), BUILTIN_CREDENTIALS]) as client:
        assert await resolve_request({}, client.app.settings) == (Actor(type="anonymous", id=None), None)
