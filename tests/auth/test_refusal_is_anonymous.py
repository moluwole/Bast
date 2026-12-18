"""A credential step that opts in (`refusal_is_anonymous = True`) leaves the caller anonymous for a credential it
refuses, keeping the refusal as a mark (`Actor.credential_refusal`): actions anonymous may run run; one that
refuses anonymous answers the kept refusal, exactly as a step that does not opt in is answered at once. On every
door. The app here is tests/apps/sessionshop.py, as in tests/auth/test_credential_steps.py.
"""

import sys
from collections.abc import Mapping
from datetime import timedelta

import pytest

from bast._context import context
from bast.auth import BUILTIN_CREDENTIALS, Credential, User
from bast.errors import ConfigurationError, Unauthenticated
from tests.auth.test_credential_steps import (  # noqa: F401  # pyright: ignore[reportUnusedImport]  # fixtures
    DOORS,
    SEED,
    SHOP,
    AppSessions,
    ShopFactory,
    bearer,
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
