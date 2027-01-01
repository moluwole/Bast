"""A credential step that opts in (`refusal_is_anonymous = True`) leaves the caller anonymous for a credential it
refuses, keeping the refusal as a mark (`Actor.credential_refusal`): actions anonymous may run run; one that
refuses anonymous answers the kept refusal, exactly as a step that does not opt in is answered at once. On every
door. The app here is tests/apps/sessionshop.py, as in tests/auth/test_credential_steps.py.
"""

import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any
from datetime import timedelta

import pytest
from starlette.datastructures import Headers

from bast import Settings
from bast._context import context
from bast.auth import BUILTIN_CREDENTIALS, Credential, User
from bast.errors import ConfigurationError, CredentialExpired, InvalidInput, Unauthenticated
from bast.hooks import get_hooks
from bast.realtime import CloseCode
from tests.auth.test_credential_steps import (  # noqa: F401  # pyright: ignore[reportUnusedImport]  # fixtures
    DOORS,
    SEED,
    SHOP,
    AppSessions,
    SessionExpired,
    ShopFactory,
    bearer,
    end,
    shop,
    sign_in,
)


class AnonymousSessions(AppSessions):
    """`AppSessions`, opted in, and refusing a deactivated user's session itself (as Mayventory's step does)."""

    refusal_is_anonymous = True

    async def authenticate(self, headers: Mapping[str, str]) -> Credential | None:
        credential = await super().authenticate(headers)
        if credential is not None:
            async with context(actor=SEED, org=None):
                user = await User.find(credential.user_id)
            if user is None or not user.is_active:
                raise Unauthenticated("Invalid session")
        return credential


ANONYMOUS_ANSWER = {"type": "anonymous", "id": None, "organization_id": None, "credential_id": None}


async def _deactivate(user: User) -> None:
    async with context(actor=SEED, org=None):
        row = await User.find_or_fail(user.id)
        row.is_active = False
        await row.save()


# --- a public action runs as anonymous ----------------------------------------------------------------


@pytest.mark.parametrize("via", DOORS)
async def test_an_expired_session_is_anonymous_on_a_public_action_on_every_door(shop: ShopFactory, via: str) -> None:
    async with shop(steps=[AnonymousSessions()]) as client:
        acme = await client.orgs.create("Acme")
        ada = await client.users.create(org=acme, role="owner")
        expired, _ = await sign_in(ada, expires_in=timedelta(seconds=-1))
        answer = (await client.with_headers(bearer(expired)).call("public_who", via=via)).ok()  # type: ignore[arg-type]
    assert answer == ANONYMOUS_ANSWER


@pytest.mark.parametrize("via", DOORS)
async def test_an_unknown_session_is_anonymous_on_a_public_action_on_every_door(shop: ShopFactory, via: str) -> None:
    async with shop(steps=[AnonymousSessions()]) as client:
        answer = (await client.with_headers(bearer("app_nope")).call("public_who", via=via)).ok()  # type: ignore[arg-type]
    assert answer == ANONYMOUS_ANSWER


@pytest.mark.parametrize("via", DOORS)
async def test_a_deactivated_users_session_refused_by_the_step_is_anonymous_on_every_door(
    shop: ShopFactory, via: str
) -> None:
    async with shop(steps=[AnonymousSessions()]) as client:
        acme = await client.orgs.create("Acme")
        ada = await client.users.create(org=acme, role="owner")
        token, _ = await sign_in(ada)
        await _deactivate(ada)
        answer = (await client.with_headers(bearer(token)).call("public_who", via=via)).ok()  # type: ignore[arg-type]
    assert answer == ANONYMOUS_ANSWER


async def test_an_opted_in_refusal_never_reaches_the_built_in_step(shop: ShopFactory) -> None:
    async with shop(steps=[AnonymousSessions(), BUILTIN_CREDENTIALS]) as client:
        answer = (await client.with_headers(bearer("app_nope")).call("public_who")).ok()
    assert answer == ANONYMOUS_ANSWER


async def test_a_step_that_does_not_opt_in_still_refuses_a_public_action(shop: ShopFactory) -> None:
    async with shop() as client:
        result = await client.with_headers(bearer("app_nope")).call("public_who")
    assert result.failed_with("unauthenticated")


class FailingAnonymousSessions:
    refusal_is_anonymous = True

    async def authenticate(self, headers: Mapping[str, str]) -> Credential | None:
        raise RuntimeError("the session store is down")


async def test_an_opted_in_step_that_fails_is_still_an_internal_error(shop: ShopFactory) -> None:
    async with shop(steps=[FailingAnonymousSessions()]) as client:
        result = await client.with_headers(bearer("app_x")).call("public_who")
    assert result.failed_with("internal_error")


class NotABool(AppSessions):
    refusal_is_anonymous = "yes"


def test_the_flag_must_be_a_bool() -> None:
    from bast.auth.credentials import check_credential_steps

    with pytest.raises(ConfigurationError, match="refusal_is_anonymous"):
        check_credential_steps([NotABool()])


def test_the_mark_is_left_out_of_equality_and_repr() -> None:
    from bast._context import ANONYMOUS, Actor

    marked = Actor(type="anonymous", id=None, credential_refusal=Unauthenticated("Invalid session"))
    assert marked == ANONYMOUS
    assert hash(marked) == hash(ANONYMOUS)
    assert "Invalid session" not in repr(marked)



# --- an action that refuses anonymous answers the kept refusal --------------------------------------------


@pytest.mark.parametrize("via", DOORS)
async def test_an_expired_session_is_the_steps_own_answer_on_a_guarded_action_on_every_door(
    shop: ShopFactory, via: str
) -> None:
    async with shop(steps=[AnonymousSessions()]) as client:
        acme = await client.orgs.create("Acme")
        ada = await client.users.create(org=acme, role="owner")
        expired, _ = await sign_in(ada, expires_in=timedelta(seconds=-1))
        for headers in (bearer(expired), bearer(expired, acme.id)):
            result = await client.with_headers(headers).call("who_am_i", via=via)  # type: ignore[arg-type]
            assert result.failed_with("SESSION_EXPIRED"), headers
            assert result.message == "Your session has expired"


@pytest.mark.parametrize("via", DOORS)
async def test_an_unknown_session_is_the_steps_own_answer_on_a_guarded_action_on_every_door(
    shop: ShopFactory, via: str
) -> None:
    async with shop(steps=[AnonymousSessions()]) as client:
        acme = await client.orgs.create("Acme")
        for headers in (bearer("app_nope"), bearer("app_nope", acme.id)):
            result = await client.with_headers(headers).call("who_am_i", via=via)  # type: ignore[arg-type]
            assert result.failed_with("unauthenticated"), headers
            assert result.message == "Invalid session"


async def test_each_graphql_field_answers_the_kept_refusal(shop: ShopFactory) -> None:
    async with shop(steps=[AnonymousSessions()]) as client:
        acme = await client.orgs.create("Acme")
        ada = await client.users.create(org=acme, role="owner")
        expired, _ = await sign_in(ada, expires_in=timedelta(seconds=-1))
        body = await client.with_headers(bearer(expired)).graphql("{ a: whoAmI b: whoAmI p: publicWho }")
    assert body["data"]["p"]["type"] == "anonymous"
    assert sorted((e["path"], e["extensions"]["code"]) for e in body["errors"]) == [
        (["a"], "SESSION_EXPIRED"),
        (["b"], "SESSION_EXPIRED"),
    ]


@pytest.mark.parametrize("via", DOORS)
async def test_a_policys_own_refusal_is_kept_for_the_marked_caller(shop: ShopFactory, via: str) -> None:
    async with shop(steps=[AnonymousSessions()]) as client:
        result = await client.with_headers(bearer("app_nope")).call("own_denial", via=via)  # type: ignore[arg-type]
    assert result.failed_with("own_denial")


# --- the mark, as actions and policies read it --------------------------------------------------------------


@pytest.mark.parametrize("via", DOORS)
async def test_an_action_reads_the_kept_refusal_on_every_door(shop: ShopFactory, via: str) -> None:
    async with shop(steps=[AnonymousSessions()]) as client:
        acme = await client.orgs.create("Acme")
        ada = await client.users.create(org=acme, role="owner")
        expired, _ = await sign_in(ada, expires_in=timedelta(seconds=-1))
        token, _ = await sign_in(ada)
        seen = [
            (await view.call("refusal_seen", via=via)).ok()["refusal"]  # type: ignore[arg-type]
            for view in (client.with_headers(bearer(expired)), client.with_headers(bearer("app_nope")),
                         client.with_headers(bearer(token)), client.anonymous())
        ]
    assert seen == ["SESSION_EXPIRED", "unauthenticated", None, None]


@pytest.mark.parametrize("via", DOORS)
async def test_a_policy_reads_the_kept_refusal_on_every_door(shop: ShopFactory, via: str) -> None:
    async with shop(steps=[AnonymousSessions()]) as client:
        sessionshop = sys.modules[SHOP]  # the app's own copy of the module, imported as it was built
        acme = await client.orgs.create("Acme")
        ada = await client.users.create(org=acme, role="owner")
        expired, _ = await sign_in(ada, expires_in=timedelta(seconds=-1))
        sessionshop.peeked.clear()
        assert (await client.with_headers(bearer(expired)).call("peek", via=via)).ok()  # type: ignore[arg-type]
        assert (await client.anonymous().call("peek", via=via)).ok()  # type: ignore[arg-type]
        assert sessionshop.peeked == ["SESSION_EXPIRED", None]


def test_outside_any_policy_or_context_there_is_no_kept_refusal() -> None:
    from bast.auth import credential_refusal

    assert credential_refusal() is None


# --- audit: as without the opt-in -----------------------------------------------------------------------------


AUDITED = ("actor_type", "actor_id", "organization_id", "action", "via", "record_id", "inputs", "outcome", "error", "credential", "chunks")


@pytest.mark.parametrize("opted_in", [False, True], ids=["without_the_opt_in", "opted_in"])
@pytest.mark.parametrize("via", ["rest", "graphql"])  # end_session is no MCP tool; the WebSocket: below
async def test_a_kept_refusal_is_audited_as_the_refusal_is_without_the_opt_in(
    shop: ShopFactory, via: str, opted_in: bool
) -> None:
    """The same entries either way: a refused credential, anonymous, "denied" as "Unauthenticated", with only the
    organization the request claimed as inputs."""
    from bast.audit import AuditEntry

    async with shop(steps=[AnonymousSessions() if opted_in else AppSessions()]) as client:
        acme = await client.orgs.create("Acme")
        ada = await client.users.create(org=acme, role="owner")
        expired, _ = await sign_in(ada, expires_in=timedelta(seconds=-1))
        for headers in (bearer(expired), bearer(expired, acme.id), bearer("app_nope")):
            assert (await client.with_headers(headers).call("end_session", via=via)).error is not None  # type: ignore[arg-type]
        async with context(actor=SEED, org=None):
            entries = await AuditEntry.where(action="end_session").order_by("id").get()
    refused: tuple[Any, ...] = ("anonymous", None, None, "end_session", via, None)
    denied: tuple[Any, ...] = ("denied", "Unauthenticated", None, None)
    assert [tuple(getattr(entry, name) for name in AUDITED) for entry in entries] == [
        (*refused, {"claimed_organization": None}, *denied),
        (*refused, {"claimed_organization": str(acme.id)}, *denied),
        (*refused, {"claimed_organization": None}, *denied),
    ]


async def test_a_kept_refusal_on_a_websocket_call_is_audited_as_the_rest_door_audits_it(shop: ShopFactory) -> None:
    """Without the opt-in the socket's handshake is refused (audited as `realtime.connect`); opted in it opens as
    anonymous, so the call itself is refused and audited, as on REST. An organization header still refuses the
    handshake: no caller may act in an organization anonymously."""
    from bast.audit import AuditEntry

    async with shop(steps=[AnonymousSessions()]) as client:
        acme = await client.orgs.create("Acme")
        ada = await client.users.create(org=acme, role="owner")
        expired, _ = await sign_in(ada, expires_in=timedelta(seconds=-1))
        for headers in (bearer(expired), bearer("app_nope")):
            assert (await client.with_headers(headers).call("end_session", via="websocket")).error is not None
        async with context(actor=SEED, org=None):
            entries = await AuditEntry.where(action="end_session").order_by("id").get()
    expected = ("anonymous", None, None, "end_session", "websocket", None, {"claimed_organization": None}, "denied", "Unauthenticated", None, None)
    assert [tuple(getattr(entry, name) for name in AUDITED) for entry in entries] == [expected, expected]


# --- the WebSocket: an anonymous connection opens; a signed-in one never turns anonymous ------------------------


async def test_a_socket_opens_as_anonymous_and_its_guarded_subscriptions_answer_the_kept_refusal(
    shop: ShopFactory,
) -> None:
    async with shop(steps=[AnonymousSessions()]) as client:
        acme = await client.orgs.create("Acme")
        ada = await client.users.create(org=acme, role="owner")
        expired, _ = await sign_in(ada, expires_in=timedelta(seconds=-1))
        view = client.with_headers(bearer(expired))
        async with view.websocket() as ws:
            answer = await ws.call("public_who")
            assert answer["data"]["type"] == "anonymous", answer
            refused = await ws.subscribe("shop.alerts")
        async with view.graphql_socket() as socket:
            subscription = await socket.subscribe("subscription { alertsRaised }")
    assert refused["error"]["code"] == "SESSION_EXPIRED", refused
    # A refused subscription is answered by its root resolver: a `next` carrying the error, then `complete`.
    errors = subscription.error or [error for event in subscription.events for error in event.get("errors", [])]
    assert [error["extensions"]["code"] for error in errors] == ["SESSION_EXPIRED"], (subscription.events, subscription.error)


class ExpiringAnonymousSessions(AnonymousSessions):
    """`AnonymousSessions`, refusing a session past its expiry with Bast's own `CredentialExpired`."""

    async def authenticate(self, headers: Mapping[str, str]) -> Credential | None:
        try:
            return await super().authenticate(headers)
        except SessionExpired:
            raise CredentialExpired() from None


async def test_a_signed_in_socket_whose_session_expires_still_closes_4440(shop: ShopFactory) -> None:
    async with shop(steps=[ExpiringAnonymousSessions()], realtime_recheck_interval=1) as client:
        acme = await client.orgs.create("Acme")
        ada = await client.users.create(org=acme, role="owner")
        for org in (None, acme.id):
            token, _ = await sign_in(ada, expires_in=timedelta(seconds=2))
            async with client.with_headers(bearer(token, org)).websocket() as ws:
                assert await ws.closed(timeout=8) == CloseCode.EXPIRED == 4440, org
                assert ws.close_reason == "Token expired"


async def test_a_signed_in_socket_whose_session_ends_still_closes_4441(shop: ShopFactory) -> None:
    async with shop(steps=[AnonymousSessions()], realtime_recheck_interval=1) as client:
        acme = await client.orgs.create("Acme")
        ada = await client.users.create(org=acme, role="owner")
        token, uid = await sign_in(ada)
        async with client.with_headers(bearer(token)).websocket() as ws:
            await end(uid)
            assert await ws.closed(timeout=6) == CloseCode.REVOKED == 4441
            assert ws.close_reason == "Credential revoked"


# --- review round 1 ------------------------------------------------------------------------------------------


class KeywordRefusal(Unauthenticated):
    """An app's refusal whose `__init__` takes keywords only: it cannot be rebuilt from its args."""

    code = "KEYWORD_REFUSAL"

    def __init__(self, *, user: str) -> None:
        super().__init__(f"Session of {user} refused")


class KeywordSessions:
    refusal_is_anonymous = True

    async def authenticate(self, headers: Mapping[str, str]) -> Credential | None:
        if not headers.get("authorization", "").startswith("Bearer app_"):
            return None
        try:
            raise LookupError("the token row: Bearer app_secret")  # the step's own inner error, chained
        except LookupError:
            raise KeywordRefusal(user="ada")  # noqa: B904  # chained on purpose: the chain must not be kept


@pytest.mark.parametrize("via", DOORS)
async def test_an_app_refusal_with_its_own_init_is_answered_on_every_door(shop: ShopFactory, via: str) -> None:
    async with shop(steps=[KeywordSessions()]) as client:
        acme = await client.orgs.create("Acme")
        for headers in (bearer("app_x"), bearer("app_x", acme.id)):
            result = await client.with_headers(headers).call("who_am_i", via=via)  # type: ignore[arg-type]
            assert result.failed_with("KEYWORD_REFUSAL"), (headers, result)
            assert result.message == "Session of ada refused"


async def test_the_kept_refusal_carries_no_chain_or_traceback(shop: ShopFactory) -> None:
    from bast.auth.credentials import AppCredentialSteps
    from bast.doors import run_caller_steps

    async with shop(steps=[KeywordSessions()]):
        steps = [step for step in get_hooks().callers if isinstance(step, AppCredentialSteps)]
        caller = await run_caller_steps(None, Headers(headers=bearer("app_x")), steps)  # type: ignore[arg-type]  # unread
    kept = caller.actor.credential_refusal
    assert isinstance(kept, KeywordRefusal)
    assert (kept.__context__, kept.__cause__, kept.__traceback__) == (None, None, None)


@pytest.mark.parametrize("via", ["rest", "graphql", "tool"])
async def test_the_kept_refusal_keeps_its_status(shop: ShopFactory, via: str) -> None:
    async with shop(steps=[AnonymousSessions()]) as client:
        result = await client.with_headers(bearer("app_nope")).call("who_am_i", via=via)  # type: ignore[arg-type]
    assert result.failed_with("unauthenticated")
    if via == "rest":
        assert result.status == 401


@pytest.mark.parametrize("via", ["rest", "graphql"])
async def test_a_stale_session_does_not_get_in_the_way_of_signing_in(shop: ShopFactory, via: str) -> None:
    async with shop(steps=[AnonymousSessions(), BUILTIN_CREDENTIALS]) as client:
        acme = await client.orgs.create("Acme")
        ada = await client.users.create(org=acme, role="owner")
        expired, _ = await sign_in(ada, expires_in=timedelta(seconds=-1))
        stale = client.with_headers(bearer(expired))
        signed_in = await stale.call("login", {"email": ada.email, "password": "password-for-tests"}, via=via)  # type: ignore[arg-type]
    assert "access_token" in signed_in.ok()


class NotFoundSessions:
    """Opted in, but refuses with an error that is no `Unauthenticated`."""

    refusal_is_anonymous = True

    async def authenticate(self, headers: Mapping[str, str]) -> Credential | None:
        raise InvalidInput("Malformed session")


async def test_an_opted_in_step_raising_another_bast_error_is_still_refused_with_it(shop: ShopFactory) -> None:
    async with shop(steps=[NotFoundSessions()]) as client:
        result = await client.with_headers(bearer("app_x")).call("public_who")
    assert result.failed_with("validation_error")
    assert result.message == "Malformed session"


class PassingSessions:
    """Opted in, recognises nothing: the next step is asked."""

    refusal_is_anonymous = True

    async def authenticate(self, headers: Mapping[str, str]) -> Credential | None:
        return None


@pytest.mark.parametrize(
    ("steps", "anonymous"),
    [
        (lambda: [AppSessions(), AnonymousSessions()], False),  # the plain step answers first: refused
        (lambda: [PassingSessions(), AppSessions()], False),  # an opted-in step passing on: the plain one refuses
        (lambda: [PassingSessions(), AnonymousSessions()], True),  # passing on to an opted-in one: kept
    ],
    ids=["plain_first", "opted_in_passes_to_plain", "opted_in_passes_to_opted_in"],
)
async def test_only_an_opted_in_steps_own_refusal_is_kept(
    shop: ShopFactory, steps: Callable[[], list[Any]], anonymous: bool
) -> None:
    async with shop(steps=steps()) as client:
        result = await client.with_headers(bearer("app_nope")).call("public_who")
    if anonymous:
        assert result.ok() == ANONYMOUS_ANSWER
    else:
        assert result.failed_with("unauthenticated")


@pytest.mark.parametrize("via", DOORS)
async def test_bast_still_refuses_an_inactive_user_a_step_answered_for(shop: ShopFactory, via: str) -> None:
    """Out of scope by design: only the step's own refusal is kept. A step that answers a `Credential` for an
    inactive account (it does not check the account itself) is refused by Bast, as without the opt-in."""

    class Unchecking(AppSessions):
        refusal_is_anonymous = True

    async with shop(steps=[Unchecking()]) as client:
        acme = await client.orgs.create("Acme")
        ada = await client.users.create(org=acme, role="owner")
        token, _ = await sign_in(ada)
        await _deactivate(ada)
        result = await client.with_headers(bearer(token)).call("public_who", via=via)  # type: ignore[arg-type]
    assert result.failed_with("unauthenticated")


async def test_both_credential_headers_are_still_a_validation_error(shop: ShopFactory) -> None:
    async with shop(steps=[AnonymousSessions()]) as client:
        result = await client.with_headers({"Authorization": "Bearer app_nope", "X-API-Key": "k"}).call("public_who")
    assert result.failed_with("validation_error")


async def test_an_anonymous_socket_stays_open_across_a_recheck(shop: ShopFactory) -> None:
    import asyncio

    async with shop(steps=[AnonymousSessions()], realtime_recheck_interval=1) as client:
        async with client.with_headers(bearer("app_nope")).websocket() as ws:
            await asyncio.sleep(2.5)  # two re-checks at least
            assert (await ws.call("public_who"))["data"]["type"] == "anonymous"


async def test_a_kept_refusal_from_another_header_is_audited_as_without_the_opt_in(shop: ShopFactory) -> None:
    """The doors audit a refused credential only when an `Authorization` or `X-API-Key` header was sent: a
    refusal kept from a cookie is not audited, as it is not without the opt-in."""
    from bast.audit import AuditEntry

    class CookieRefusals:
        refusal_is_anonymous = True

        async def authenticate(self, headers: Mapping[str, str]) -> Credential | None:
            if "cookie" not in headers:
                return None
            raise SessionExpired()

    async with shop(steps=[CookieRefusals()]) as client:
        result = await client.with_headers({"Cookie": "session=stale"}).call("end_session")
        async with context(actor=SEED, org=None):
            entries = await AuditEntry.where(action="end_session").get()
    assert result.failed_with("SESSION_EXPIRED")
    assert entries == []


# --- realtime pushes: a policy refusing the marked caller at push time drops the push, as PolicyDenied does ----


async def test_a_push_the_marked_callers_policy_refuses_is_dropped_not_an_error(
    shop: ShopFactory, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    async with shop(steps=[AnonymousSessions()]) as client:
        sessionshop = sys.modules[SHOP]
        sessionshop.flips_open[0] = True
        stale = client.with_headers(bearer("app_nope"))
        async with stale.graphql_socket() as socket:
            subscribed = await socket.subscribe("subscription { flipsRaised }")
            assert (await stale.call("raise_flip", {"text": "open"})).ok()
            assert (await subscribed.next())["data"] == {"flipsRaised": {"text": "open"}}
            sessionshop.flips_open[0] = False
            with caplog.at_level(logging.ERROR):
                assert (await stale.call("raise_flip", {"text": "closed"})).ok()
                with pytest.raises(TimeoutError):
                    await subscribed.next(timeout=1.5)  # refused at the push: not delivered
    assert [record.getMessage() for record in caplog.records if record.levelno >= logging.ERROR] == []


@pytest.mark.parametrize("first", [True, False], ids=["after_an_opted_in_app", "first"])
def test_each_app_build_decides_whether_policies_track_the_checked_actor(
    settings: Settings, tmp_path: Path, fresh_process: None, first: bool
) -> None:
    """Only an app with an opted-in step pays for `credential_refusal()` in policies; one built after it in the
    same process does not inherit it (the rung 1 call budget, tests/bench/test_ladder_call_budget.py)."""
    from bast import Bast, policies
    from bast.testing.database import test_database_url

    def build(**options: Any) -> Bast:
        configured = settings.model_copy(update={"database_url": test_database_url(tmp_path)})
        return Bast(features=("database", "auth"), settings=configured, **options)

    if first:
        build(credential_steps=[AnonymousSessions()])
        assert policies._tracking is True  # pyright: ignore[reportPrivateUsage]
    build(credential_steps=[AppSessions()])
    assert policies._tracking is False  # pyright: ignore[reportPrivateUsage]
    build()
    assert policies._tracking is False  # pyright: ignore[reportPrivateUsage]
