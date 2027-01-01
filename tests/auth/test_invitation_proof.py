"""Accepting an invitation for an existing account needs proof of control (ClickUp 17tnw2bq3qq).

The token proves only the mailbox. Someone may have registered the address first (a squatter), or a mailbox
may have changed hands: the token alone must not hand them the invitation's membership and role. The caller
proves control by being signed in as the account, or by sending its password. A refusal writes nothing.
"""

import asyncio
from typing import Any

import pytest

from bast._context import Actor, context, system
from bast.audit import REDACTED, AuditEntry
from bast.auth import User, decode_access_token, hash_password, hash_token, verify_password
from bast.auth.actions import Login, RequestPasswordReset, ResetPassword
from bast.database import Database
from bast.errors import InvalidInput, Unauthenticated
from bast.organizations import AcceptInvitation, Invitation, InviteMember, Membership
from bast.organizations import actions as organization_actions
from tests.auth.test_auth_actions import PASSWORD, outbox, register, run, token_in, user_actor
from tests.auth.test_auth_actions import _owner_org  # pyright: ignore[reportPrivateUsage]

SYSTEM = system("test")
ALICE = "alice@example.com"
MISSING_PROOF = "This invitation is for an existing account: sign in as that account, or send its password"
INCORRECT = "Incorrect password"
NEW_PASSWORD = "the owner's new passphrase"


async def _registered(email: str = ALICE, org_name: str = "Alice Org") -> int:
    return decode_access_token((await register(email, org_name))["access_token"])


async def _invite(email: str = ALICE, role: str = "admin") -> tuple[int, int, str]:
    """An owner's organization invites `email` with `role`: (owner id, organization id, invitation token)."""
    owner_id, org_id = await _owner_org()
    await run(InviteMember, {"email": email, "role": role}, actor=user_actor(owner_id, "owner"), org=org_id)
    return owner_id, org_id, token_in(outbox()[-1].text or "")


async def _refused(payload: dict[str, Any], message: str, *, actor: Actor | None = None) -> InvalidInput:
    with pytest.raises(InvalidInput) as raised:
        if actor is None:
            await run(AcceptInvitation, payload)
        else:
            await run(AcceptInvitation, payload, actor=actor)
    assert str(raised.value) == message
    assert raised.value.details == {
        "password": [
            {"code": "proof_required", "message": "Sign in as the invited account, or send its password"}
            if message == MISSING_PROOF
            else {"code": "wrong_password", "message": INCORRECT}
        ]
    }
    return raised.value


async def _nothing_written(user_id: int, org_id: int, token: str) -> None:
    async with context(actor=SYSTEM, org=None):
        assert await Membership.where(user_id=user_id, organization_id=org_id).count() == 0
        assert (await Invitation.where(token_hash=hash_token(token)).first_or_fail()).accepted_at is None


def _ok(org_id: int) -> dict[str, Any]:
    return {"ok": True, "organization_id": org_id}


async def _role_of(user_id: int, org_id: int) -> str:
    async with context(actor=SYSTEM, org=None):
        return (await Membership.where(user_id=user_id, organization_id=org_id).first_or_fail()).role


async def test_squatted_address_token_alone_is_refused(database: Database) -> None:
    squatter_id = await _registered()
    _, org_id, token = await _invite()
    await _refused({"token": token}, MISSING_PROOF)
    await _nothing_written(squatter_id, org_id, token)


async def test_squatted_address_with_name_and_new_password_is_refused(database: Database) -> None:
    """The real owner of the mailbox fills in the sign-up form: the squatter's account is not theirs to join."""
    squatter_id = await _registered()
    _, org_id, token = await _invite()
    async with context(actor=SYSTEM, org=None):
        hash_before = (await User.find_or_fail(squatter_id)).password_hash
    await _refused({"token": token, "password": "a different long password", "name": "Alice"}, INCORRECT)
    await _nothing_written(squatter_id, org_id, token)
    async with context(actor=SYSTEM, org=None):
        user = await User.find_or_fail(squatter_id)
        assert user.password_hash == hash_before and user.name == "Owner"


async def test_signed_in_as_invited_account_accepts(database: Database) -> None:
    alice_id = await _registered()
    _, org_id, token = await _invite()
    result = await run(AcceptInvitation, {"token": token}, actor=user_actor(alice_id, "owner"))
    assert result == _ok(org_id)
    assert await _role_of(alice_id, org_id) == "admin"


async def test_session_wins_over_a_wrong_password(database: Database) -> None:
    """Signed in as the invited account, a wrong password sent alongside does not matter: the session is proof."""
    alice_id = await _registered()
    _, org_id, token = await _invite()
    result = await run(AcceptInvitation, {"token": token, "password": "not the password"}, actor=user_actor(alice_id))
    assert result == _ok(org_id)
    assert await _role_of(alice_id, org_id) == "admin"


async def test_correct_password_accepts(database: Database) -> None:
    alice_id = await _registered()
    _, org_id, token = await _invite()
    assert await run(AcceptInvitation, {"token": token, "password": PASSWORD}) == _ok(org_id)
    assert await _role_of(alice_id, org_id) == "admin"


async def test_wrong_password_refused(database: Database) -> None:
    alice_id = await _registered()
    _, org_id, token = await _invite()
    await _refused({"token": token, "password": "not the password"}, INCORRECT)
    await _nothing_written(alice_id, org_id, token)
    # The invitation is unspent: the right password still accepts it.
    assert await run(AcceptInvitation, {"token": token, "password": PASSWORD}) == _ok(org_id)
    assert await _role_of(alice_id, org_id) == "admin"


async def test_signed_in_as_other_account_is_not_proof(database: Database) -> None:
    alice_id = await _registered()
    other_id = await _registered("other@example.com", "Other Org")
    _, org_id, token = await _invite()
    other = user_actor(other_id, "owner")
    await _refused({"token": token}, MISSING_PROOF, actor=other)
    await _nothing_written(alice_id, org_id, token)
    # The invited account's password is proof whoever is signed in; the membership goes to the invited account.
    await run(AcceptInvitation, {"token": token, "password": PASSWORD}, actor=other)
    assert await _role_of(alice_id, org_id) == "admin"
    async with context(actor=SYSTEM, org=None):
        assert await Membership.where(user_id=other_id, organization_id=org_id).count() == 0


async def test_api_key_actor_is_not_proof(database: Database) -> None:
    alice_id = await _registered()
    _, org_id, token = await _invite()
    # Even an API key whose id happens to equal the account's id: only a user actor is a session.
    await _refused({"token": token}, MISSING_PROOF, actor=Actor(type="api_key", id=str(alice_id)))
    await _refused({"token": token}, MISSING_PROOF, actor=Actor(type="api_key", id="1"))
    await _nothing_written(alice_id, org_id, token)


async def test_already_member_still_needs_proof(database: Database) -> None:
    """Inviting a member is refused (`InviteMember`), but an invitation sent before the address joined another
    way stays open: accepting it still needs proof, and leaves the membership as it is."""
    alice_id = await _registered()
    _, org_id, token = await _invite()
    async with context(actor=SYSTEM, org=None):
        await Membership(user_id=alice_id, organization_id=org_id, role="member").save()
    await _refused({"token": token}, MISSING_PROOF)
    async with context(actor=SYSTEM, org=None):
        assert (await Invitation.where(token_hash=hash_token(token)).first_or_fail()).accepted_at is None
    assert await run(AcceptInvitation, {"token": token}, actor=user_actor(alice_id)) == _ok(org_id)
    assert await _role_of(alice_id, org_id) == "member"


async def test_short_existing_password_proves_control(database: Database) -> None:
    """An account saved before the 12-character minimum still proves control with its (short) password."""
    alice_id = await _registered()
    async with context(actor=SYSTEM, org=None):
        user = await User.find_or_fail(alice_id)
        user.password_hash = hash_password("shortpw")
        await user.save()
    _, org_id, token = await _invite()
    assert await run(AcceptInvitation, {"token": token, "password": "shortpw"}) == _ok(org_id)
    assert await _role_of(alice_id, org_id) == "admin"


async def test_new_account_still_needs_long_password(database: Database) -> None:
    _, org_id, token = await _invite("new@example.com", "member")
    with pytest.raises(InvalidInput) as raised:
        await run(AcceptInvitation, {"token": token, "password": "short", "name": "New"})
    assert str(raised.value) == "The password does not meet the password policy"
    assert raised.value.details == {"password": [{"code": "password_too_short", "message": "Must be at least 12 characters"}]}
    async with context(actor=SYSTEM, org=None):
        assert await User.where(email="new@example.com").count() == 0
    assert await run(AcceptInvitation, {"token": token, "password": PASSWORD, "name": "New"}) == {
        "ok": True,
        "organization_id": org_id,
    }
    async with context(actor=SYSTEM, org=None):
        user = await User.where(email="new@example.com").first_or_fail()
        assert verify_password(PASSWORD, user.password_hash)
    assert await _role_of(user.id, org_id) == "member"


async def test_disabled_account_refused_before_proof(database: Database) -> None:
    alice_id = await _registered()
    async with context(actor=SYSTEM, org=None):
        user = await User.find_or_fail(alice_id)
        user.is_active = False
        await user.save()
    _, org_id, token = await _invite()
    for actor, payload in ((None, {"token": token, "password": PASSWORD}), (user_actor(alice_id), {"token": token})):
        with pytest.raises(InvalidInput) as raised:
            if actor is None:
                await run(AcceptInvitation, payload)
            else:
                await run(AcceptInvitation, payload, actor=actor)
        assert str(raised.value) == "This account is disabled"
        assert raised.value.details == {"token": [{"code": "account_disabled", "message": "Account disabled"}]}
    await _nothing_written(alice_id, org_id, token)


async def _reset_by_mailbox() -> None:
    """The real owner of the mailbox resets the account's password through the mailed link."""
    await run(RequestPasswordReset, {"email": ALICE})
    await run(ResetPassword, {"token": token_in(outbox()[-1].text or ""), "password": NEW_PASSWORD})


async def test_real_owner_resets_then_accepts(database: Database) -> None:
    """The squatter's account is reclaimed by a reset; the new password proves control and joins that account."""
    alice_id = await _registered()
    _, org_id, token = await _invite()
    await _reset_by_mailbox()
    assert await run(AcceptInvitation, {"token": token, "password": NEW_PASSWORD}) == _ok(org_id)
    assert await _role_of(alice_id, org_id) == "admin"
    async with context(actor=SYSTEM, org=None):
        assert await User.where(email=ALICE).count() == 1
    with pytest.raises(Unauthenticated):
        await run(Login, {"email": ALICE, "password": PASSWORD})


async def test_old_password_refused_after_reset(database: Database) -> None:
    """After the reset, the squatter's old password proves nothing."""
    alice_id = await _registered()
    _, org_id, token = await _invite()
    await _reset_by_mailbox()
    await _refused({"token": token, "password": PASSWORD}, INCORRECT)
    await _nothing_written(alice_id, org_id, token)


async def test_a_reset_committing_during_verification_refuses_the_old_password(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As for Login: the old password verified, but a reset committed before the user row was locked."""
    alice_id = await _registered()
    _, org_id, invitation_token = await _invite()
    await run(RequestPasswordReset, {"email": ALICE})
    reset_token = token_in(outbox()[-1].text or "")
    real_verify = organization_actions.verify_password_async
    done: dict[str, Any] = {}

    async def verify_while_the_owner_resets(password: str, password_hash: str) -> bool:
        ok = await real_verify(password, password_hash)
        if not done:
            done["reset"] = await run(ResetPassword, {"token": reset_token, "password": NEW_PASSWORD})
        return ok

    monkeypatch.setattr(organization_actions, "verify_password_async", verify_while_the_owner_resets)
    await _refused({"token": invitation_token, "password": PASSWORD}, INCORRECT)
    assert done["reset"] == {"ok": True}
    await _nothing_written(alice_id, org_id, invitation_token)


async def test_an_account_deactivated_during_verification_is_refused(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    alice_id = await _registered()
    _, org_id, token = await _invite()
    real_verify = organization_actions.verify_password_async

    async def verify_while_deactivated(password: str, password_hash: str) -> bool:
        ok = await real_verify(password, password_hash)
        async with context(actor=SYSTEM, org=None):
            user = await User.find_or_fail(alice_id)
            user.is_active = False
            await user.save()
        return ok

    monkeypatch.setattr(organization_actions, "verify_password_async", verify_while_deactivated)
    await _refused({"token": token, "password": PASSWORD}, INCORRECT)
    await _nothing_written(alice_id, org_id, token)


async def test_login_still_works_after_a_refusal(database: Database) -> None:
    """A refused acceptance changes nothing about the account: its own password still signs it in."""
    await _registered()
    _, _, token = await _invite()
    await _refused({"token": token, "password": "a different long password", "name": "Alice"}, INCORRECT)
    assert "access_token" in await run(Login, {"email": ALICE, "password": PASSWORD})


async def test_agent_and_system_actors_are_not_proof(database: Database) -> None:
    alice_id = await _registered()
    _, org_id, token = await _invite()
    await _refused({"token": token}, MISSING_PROOF, actor=Actor(type="agent", id=str(alice_id)))
    await _refused({"token": token}, MISSING_PROOF, actor=SYSTEM)
    await _nothing_written(alice_id, org_id, token)


async def test_session_path_rechecks_the_account_under_lock(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Signed in as the account, but it is deactivated (committed elsewhere) after the caller check and before
    the user row is locked: the session no longer proves control, and nothing is written."""
    alice_id = await _registered()
    _, org_id, token = await _invite()
    real_locked_user = organization_actions.locked_user

    async def deactivated_then_locked(ctx: Any, user_id: int) -> User | None:
        async with context(actor=SYSTEM, org=None):
            user = await User.find_or_fail(alice_id)
            user.is_active = False
            await user.save()
        return await real_locked_user(ctx, user_id)

    monkeypatch.setattr(organization_actions, "locked_user", deactivated_then_locked)
    await _refused({"token": token}, MISSING_PROOF, actor=user_actor(alice_id))
    await _nothing_written(alice_id, org_id, token)


async def test_concurrent_accepts_spend_the_invitation_once(database: Database) -> None:
    """Two accepts of one invitation at once (both with the right password): one succeeds, the other is refused
    as a spent invitation, and there is a single membership."""
    alice_id = await _registered()
    _, org_id, token = await _invite()
    payload = {"token": token, "password": PASSWORD}
    results = await asyncio.gather(
        run(AcceptInvitation, payload), run(AcceptInvitation, payload), return_exceptions=True
    )
    assert sorted(type(result).__name__ for result in results) == ["InvalidInput", "dict"], results
    [refusal] = [result for result in results if isinstance(result, BaseException)]
    assert isinstance(refusal, InvalidInput) and str(refusal) == "Invalid or expired invitation"
    assert _ok(org_id) in results
    async with context(actor=SYSTEM, org=None):
        assert await Membership.where(user_id=alice_id, organization_id=org_id).count() == 1


async def test_audit_redacts_password_and_token(database: Database) -> None:
    await _registered()
    _, _, token = await _invite()
    await _refused({"token": token, "password": "a wrong passphrase"}, INCORRECT)
    await run(AcceptInvitation, {"token": token, "password": PASSWORD})
    async with context(actor=SYSTEM, org=None):
        entries = await AuditEntry.where(action="accept_invitation").order_by("id").get()
    assert [entry.outcome for entry in entries] == ["failed", "succeeded"]
    for entry in entries:
        assert entry.inputs["password"] == REDACTED and entry.inputs["token"] == REDACTED
        for secret in (token, PASSWORD, "a wrong passphrase"):
            assert secret not in repr(entry.inputs)
