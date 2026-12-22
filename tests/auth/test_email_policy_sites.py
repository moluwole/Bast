"""Every built-in action that takes a new address (both Registers, InviteMember, ChangeEmail's `new_email`) applies the
installed address policy (`Bast(email_policy=...)`): sync rules in the same 422 as the other fields, async rules once
every input has passed. The default answers exactly as before."""

from typing import Any

import pytest

from bast.actions import Action, spec_for
from bast.auth import (
    ChangeEmail,
    DefaultAddress,
    Login,
    Register,
    RegisterWithoutOrganizations,
    RequestPasswordReset,
    User,
    decode_access_token,
    hash_password,
)
from bast._context import ANONYMOUS, Actor, context, system
from bast.database import Database
from bast.errors import InvalidInput, PolicyDenied
from bast.hooks import get_hooks
from bast.organizations import Invitation, InviteMember
from bast.pipeline import run_action
from tests.auth.test_auth_actions import outbox

SYSTEM = system("test")
PASSWORD = "correct horse battery staple"
NOT_AN_EMAIL = "Must be an email address"
ONLY_EXAMPLE = "Must be an example.com address"
DISPOSABLE = "Must not be a disposable address"


@pytest.fixture
def user_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """As an app built with REGISTER_ORGANIZATION=off: the user-only Register is served."""
    monkeypatch.setattr(get_hooks(), "register_user_only", True)


@pytest.fixture
def policy(monkeypatch: pytest.MonkeyPatch) -> Any:
    def install(*rules: object) -> None:
        monkeypatch.setattr(get_hooks(), "email_policy", tuple(rules))

    return install


def only_example_com(address: str) -> str | None:
    return None if address.endswith("@example.com") else ONLY_EXAMPLE


class NotDisposable:
    """An async rule (a lookup, say) that records what it was asked."""

    def __init__(self) -> None:
        self.seen: list[str] = []

    async def __call__(self, address: str) -> str | None:
        self.seen.append(address)
        return DISPOSABLE if address.endswith("@mailinator.com") else None


async def run(action: type[Action], payload: dict[str, Any], *, actor: Actor = ANONYMOUS, org: int | None = None) -> Any:
    return await run_action(spec_for(action), payload, actor=actor, organization_id=org, via="internal")


def owner(user_id: int) -> Actor:
    return Actor(type="user", id=str(user_id), roles=frozenset({"owner"}))


async def register(email: str, password: str = PASSWORD) -> dict[str, Any]:
    return await run(Register, {"email": email, "password": password, "name": "Owner", "organization_name": "Acme"})


async def signed_in_owner() -> tuple[Actor, int]:
    result = await register("owner@example.com")
    return owner(decode_access_token(result["access_token"])), result["organization_id"]


async def emails() -> list[str]:
    async with context(actor=SYSTEM, org=None):
        return sorted(user.email for user in await User.with_deleted().get())


async def invitations() -> list[str]:
    async with context(actor=SYSTEM, org=None):
        return [invitation.email for invitation in await Invitation.where().get()]


async def refusal(action: type[Action], payload: dict[str, Any], **who: Any) -> dict[str, Any] | None:
    with pytest.raises(InvalidInput) as refused:
        await run(action, payload, **who)
    return refused.value.details


# The default: unchanged, answered with the other fields.


async def test_by_default_register_answers_a_refused_address_with_the_other_fields(database: Database) -> None:
    details = await refusal(Register, {"email": "a@intranet", "password": "", "name": "Owner", "organization_name": "Acme"})
    assert details is not None and details["email"] == [{"code": "not_an_email", "message": NOT_AN_EMAIL}] and "password" in details
    assert await emails() == []


async def test_by_default_an_invitation_answers_a_refused_address_with_the_other_fields(database: Database) -> None:
    actor, org = await signed_in_owner()
    details = await refusal(InviteMember, {"email": "a@intranet"}, actor=actor, org=org)
    assert details is not None and details["email"] == [{"code": "not_an_email", "message": NOT_AN_EMAIL}] and "role" in details


async def test_by_default_change_email_answers_a_refused_address_with_the_other_fields(database: Database) -> None:
    actor, _ = await signed_in_owner()
    details = await refusal(ChangeEmail, {"password": "", "new_email": "a@intranet"}, actor=actor)
    assert details is not None and details["new_email"] == [{"code": "not_an_email", "message": NOT_AN_EMAIL}] and "password" in details


# An empty policy: only the mail check, so a single-label domain is accepted.


async def test_with_no_rules_register_accepts_a_single_label_domain_lower_cased(database: Database, policy: Any) -> None:
    policy()
    await register(" A@Intranet ")
    assert await emails() == ["a@intranet"]


async def test_with_no_rules_register_without_organizations_accepts_a_single_label_domain(
    database: Database, policy: Any, user_only: None
) -> None:
    policy()
    await run(RegisterWithoutOrganizations, {"email": "a@intranet", "password": PASSWORD, "name": "Ada"})
    assert await emails() == ["a@intranet"]


async def test_with_no_rules_the_mail_check_still_refuses(database: Database, policy: Any) -> None:
    policy()
    for unmailable in ('"ab"@example.com', "a@[127.0.0.1]", "Ada <a@example.com>"):
        assert await refusal(Register, {"email": unmailable, "password": PASSWORD, "name": "O", "organization_name": "A"}) == {
            "email": [{"code": "not_an_email", "message": NOT_AN_EMAIL}]
        }
    assert await emails() == []


async def test_with_no_rules_an_invitation_accepts_a_single_label_domain(database: Database, policy: Any) -> None:
    actor, org = await signed_in_owner()
    policy()
    await run(InviteMember, {"email": "A@Intranet", "role": "member"}, actor=actor, org=org)
    assert await invitations() == ["a@intranet"]


async def test_with_no_rules_change_email_accepts_a_single_label_domain(database: Database, policy: Any) -> None:
    actor, _ = await signed_in_owner()
    policy()
    outbox().clear()
    assert await run(ChangeEmail, {"password": PASSWORD, "new_email": "a@intranet"}, actor=actor) == {"ok": True}
    assert ("a@intranet",) in [message.to for message in outbox()]


# Refusing more: a sync rule, answered with the other fields.


async def test_a_sync_rule_refuses_more_at_register_with_the_other_fields(database: Database, policy: Any) -> None:
    policy(DefaultAddress(), only_example_com)
    details = await refusal(Register, {"email": "a@other.com", "password": "", "name": "O", "organization_name": "A"})
    assert details is not None and details["email"] == [{"code": "invalid", "message": ONLY_EXAMPLE}] and "password" in details
    await register("a@example.com")
    assert await emails() == ["a@example.com"]


async def test_the_default_rule_kept_in_the_list_still_refuses_first(database: Database, policy: Any) -> None:
    policy(DefaultAddress(), only_example_com)
    assert await refusal(Register, {"email": "a@intranet", "password": PASSWORD, "name": "O", "organization_name": "A"}) == {
        "email": [{"code": "not_an_email", "message": NOT_AN_EMAIL}]
    }


async def test_a_sync_rule_refuses_more_at_an_invitation(database: Database, policy: Any) -> None:
    actor, org = await signed_in_owner()
    policy(DefaultAddress(), only_example_com)
    assert await refusal(InviteMember, {"email": "a@other.com", "role": "member"}, actor=actor, org=org) == {
        "email": [{"code": "invalid", "message": ONLY_EXAMPLE}]
    }
    assert await invitations() == []


async def test_a_sync_rule_refuses_more_at_change_email(database: Database, policy: Any) -> None:
    actor, _ = await signed_in_owner()
    policy(DefaultAddress(), only_example_com)
    assert await refusal(ChangeEmail, {"password": PASSWORD, "new_email": "a@other.com"}, actor=actor) == {
        "new_email": [{"code": "invalid", "message": ONLY_EXAMPLE}]
    }


# An async rule: in the action, once every input passed.


async def test_an_async_rule_refuses_at_register_and_writes_nothing(database: Database, policy: Any) -> None:
    rule = NotDisposable()
    policy(DefaultAddress(), rule)
    assert await refusal(Register, {"email": "A@Mailinator.com", "password": PASSWORD, "name": "O", "organization_name": "A"}) == {
        "email": [{"code": "invalid", "message": DISPOSABLE}]
    }
    assert rule.seen == ["a@mailinator.com"]
    assert await emails() == []
    assert outbox() == []


async def test_an_async_rule_runs_before_the_password_policy(database: Database, policy: Any) -> None:
    policy(NotDisposable())
    assert await refusal(Register, {"email": "a@mailinator.com", "password": "short", "name": "O", "organization_name": "A"}) == {
        "email": [{"code": "invalid", "message": DISPOSABLE}]
    }


async def test_an_async_rule_runs_before_the_address_taken_check(database: Database, policy: Any) -> None:
    async with context(actor=SYSTEM, org=None):
        await User(email="a@mailinator.com", password_hash=hash_password(PASSWORD), name="Old").save()
    policy(NotDisposable())
    assert await refusal(Register, {"email": "a@mailinator.com", "password": PASSWORD, "name": "O", "organization_name": "A"}) == {
        "email": [{"code": "invalid", "message": DISPOSABLE}]
    }


async def test_an_async_rule_is_not_run_until_the_other_inputs_pass(database: Database, policy: Any) -> None:
    rule = NotDisposable()
    policy(rule)
    details = await refusal(Register, {"email": "a@mailinator.com", "password": "", "name": "O", "organization_name": "A"})
    assert details is not None and "email" not in details and "password" in details
    assert rule.seen == []


async def test_an_async_rule_is_not_run_when_a_sync_rule_refused(database: Database, policy: Any) -> None:
    rule = NotDisposable()
    policy(rule, only_example_com)
    assert await refusal(Register, {"email": "a@mailinator.com", "password": PASSWORD, "name": "O", "organization_name": "A"}) == {
        "email": [{"code": "invalid", "message": ONLY_EXAMPLE}]
    }
    assert rule.seen == []


async def test_an_async_rule_refuses_at_register_without_organizations(
    database: Database, policy: Any, user_only: None
) -> None:
    policy(NotDisposable())
    assert await refusal(RegisterWithoutOrganizations, {"email": "a@mailinator.com", "password": PASSWORD, "name": "O"}) == {
        "email": [{"code": "invalid", "message": DISPOSABLE}]
    }
    assert await emails() == []


async def test_an_async_rule_refuses_at_an_invitation_and_writes_nothing(database: Database, policy: Any) -> None:
    actor, org = await signed_in_owner()
    policy(NotDisposable())
    outbox().clear()
    assert await refusal(InviteMember, {"email": "a@mailinator.com", "role": "member"}, actor=actor, org=org) == {
        "email": [{"code": "invalid", "message": DISPOSABLE}]
    }
    assert await invitations() == []
    assert outbox() == []


async def test_an_async_rule_refuses_at_change_email_and_sends_nothing(database: Database, policy: Any) -> None:
    actor, _ = await signed_in_owner()
    policy(NotDisposable())
    outbox().clear()
    assert await refusal(ChangeEmail, {"password": PASSWORD, "new_email": "a@mailinator.com"}, actor=actor) == {
        "new_email": [{"code": "invalid", "message": DISPOSABLE}]
    }
    assert outbox() == []


async def test_change_email_checks_the_password_before_an_async_rule(database: Database, policy: Any) -> None:
    actor, _ = await signed_in_owner()
    rule = NotDisposable()
    policy(rule)
    details = await refusal(ChangeEmail, {"password": "wrong password", "new_email": "a@mailinator.com"}, actor=actor)
    assert details == {"password": [{"code": "wrong_password", "message": "Incorrect password"}]}
    assert rule.seen == []


# Addresses already on an account are never checked against the policy.


async def test_an_existing_account_signs_in_and_gets_reset_mail_whatever_the_policy(database: Database, policy: Any) -> None:
    async with context(actor=SYSTEM, org=None):
        await User(email="a@intranet", password_hash=hash_password(PASSWORD), name="Old").save()
    policy(lambda address: "Refused by the app", NotDisposable())
    assert "access_token" in await run(Login, {"email": "A@Intranet", "password": PASSWORD})
    assert await run(RequestPasswordReset, {"email": "a@intranet"}) == {"ok": True}
    assert [message.to for message in outbox()] == [("a@intranet",)]


# Whatever the policy, the 320-character cap holds once the address is lower-cased.

LONGER_ONCE_LOWERED = "a@" + "\u0130" * 300 + ".com"  # 306 characters; `İ` lower-cases to two


async def test_the_cap_holds_after_lower_casing_at_register(database: Database, policy: Any) -> None:
    policy()
    assert len(LONGER_ONCE_LOWERED) <= 320 < len(LONGER_ONCE_LOWERED.lower())
    assert await refusal(Register, {"email": LONGER_ONCE_LOWERED, "password": PASSWORD, "name": "O", "organization_name": "A"}) == {
        "email": [{"code": "not_an_email", "message": NOT_AN_EMAIL}]
    }
    assert await emails() == []


async def test_the_cap_holds_after_lower_casing_at_an_invitation(database: Database, policy: Any) -> None:
    actor, org = await signed_in_owner()
    policy()
    assert await refusal(InviteMember, {"email": LONGER_ONCE_LOWERED, "role": "member"}, actor=actor, org=org) == {
        "email": [{"code": "not_an_email", "message": NOT_AN_EMAIL}]
    }


async def test_the_cap_holds_after_lower_casing_at_change_email(database: Database, policy: Any) -> None:
    actor, _ = await signed_in_owner()
    policy()
    assert await refusal(ChangeEmail, {"password": PASSWORD, "new_email": LONGER_ONCE_LOWERED}, actor=actor) == {
        "new_email": [{"code": "not_an_email", "message": NOT_AN_EMAIL}]
    }


async def test_an_invitation_checks_the_role_before_an_async_rule(database: Database, policy: Any) -> None:
    actor, org = await signed_in_owner()
    rule = NotDisposable()
    policy(rule)
    admin = Actor(type="user", id=actor.id, roles=frozenset({"admin"}))  # may invite, may not grant owner
    with pytest.raises(PolicyDenied):
        await run(InviteMember, {"email": "a@mailinator.com", "role": "owner"}, actor=admin, org=org)
    assert rule.seen == []


async def test_a_sync_rule_that_raises_fails_the_action_rather_than_answering_422(database: Database, policy: Any) -> None:
    def broken(address: str) -> str | None:
        raise ValueError(f"nope {address}")

    policy(broken)
    with pytest.raises(RuntimeError, match="raised ValueError"):
        await register("a@example.com")
    assert await emails() == []


async def test_an_async_rule_that_raises_fails_the_registration_and_writes_nothing(database: Database, policy: Any) -> None:
    async def broken(address: str) -> str | None:
        raise LookupError("the lookup service is down")

    policy(broken)
    with pytest.raises(LookupError):
        await register("a@example.com")
    assert await emails() == []
    assert outbox() == []
