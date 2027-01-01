"""Email verification foundation: settings, the `users.email_verified` column, the `EmailVerification` model."""

import json
import logging
import re
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import sqlalchemy as sa

from bast import settings as bast_settings
from bast._context import ANONYMOUS, Actor, Context, context
from bast.actions import Action, spec_for
from bast.app import Bast
from bast.audit import AuditEntry
from bast.auth import ConfirmEmail, EmailVerification, RefreshToken, User, decode_access_token, hash_token, is_verified
from bast.auth import verification
from bast.auth.actions import Login, Refresh, RegisterWithoutOrganizations, RequestPasswordReset, ResetPassword
from bast.auth.models import email_verified
from bast.auth.verification import ChangeEmail, RequestEmailVerification
from bast.database import Database
from bast.errors import ConfigurationError, DatabaseRefusal, InvalidInput, PolicyDenied, Unauthenticated
from bast.hooks import get_hooks
from bast.organizations import AcceptInvitation, InviteMember
from bast.pipeline import run_action
from bast.policies import _policies, policy  # pyright: ignore[reportPrivateUsage]
from bast.settings import Settings
from tests.auth.test_auth_actions import PASSWORD, SYSTEM, outbox, register, run, token_in, user_actor

BAD_TOKEN = "Invalid or expired verification token"


def test_settings_defaults(settings: Settings) -> None:
    s = Settings()
    assert s.email_verification == "off"
    assert s.email_verification_url is None
    assert s.email_verification_ttl == 86400


def test_url_without_token_placeholder_refused(settings: Settings) -> None:
    with pytest.raises(ConfigurationError):
        Settings(email_verification_url="https://app.example.com/verify")


def test_url_with_two_placeholders_refused(settings: Settings) -> None:
    with pytest.raises(ConfigurationError):
        Settings(email_verification_url="https://a.example.com/{token}?t={token}")


def test_empty_url_reads_as_unset(settings: Settings) -> None:
    assert Settings(email_verification_url="").email_verification_url is None


def test_url_with_one_placeholder_accepted(settings: Settings) -> None:
    s = Settings(email_verification_url="https://a.example.com/verify?t={token}")
    assert s.email_verification_url == "https://a.example.com/verify?t={token}"


@pytest.mark.parametrize(
    "url", ["javascript:alert('{token}')", "http://example.com/verify?t={token}", "/verify?t={token}", "verify/{token}"]
)
def test_url_not_absolute_https_refused(settings: Settings, url: str) -> None:
    with pytest.raises(ConfigurationError, match="EMAIL_VERIFICATION_URL: .*https"):
        Settings(email_verification_url=url)


@pytest.mark.parametrize(
    "url",
    [
        "https://app.example.com/verify#token={token}",
        "http://localhost:3000/verify?t={token}",
        "http://127.0.0.1:8000/verify?t={token}",
        "http://[::1]:8000/verify?t={token}",
    ],
)
def test_url_https_or_local_http_accepted(settings: Settings, url: str) -> None:
    assert Settings(email_verification_url=url).email_verification_url == url


def test_ttl_below_60_refused(settings: Settings) -> None:
    with pytest.raises(ConfigurationError):
        Settings(email_verification_ttl=59)
    assert Settings(email_verification_ttl=60).email_verification_ttl == 60


def test_unknown_mode_refused(settings: Settings) -> None:
    with pytest.raises(ConfigurationError):
        Settings(email_verification="strict")  # type: ignore[arg-type]


@pytest.mark.parametrize("mode", ["optional", "required"])
def test_verification_without_mail_refused_at_startup(settings: Settings, fresh_process: None, mode: str) -> None:
    cfg = settings.model_copy(update={"email_verification": mode})
    with pytest.raises(ConfigurationError, match=r"EMAIL_VERIFICATION.*mail|mail.*EMAIL_VERIFICATION"):
        Bast(features=["database", "auth"], settings=cfg)


def test_verification_off_without_mail_starts(settings: Settings, fresh_process: None) -> None:
    Bast(features=["database", "auth"], settings=settings)


async def test_new_user_defaults_to_unknown(database: Database) -> None:
    async with context(actor=SYSTEM, org=None):
        user = User(email="a@example.com", password_hash="x", name="A")
        await user.save()
        stored = await User.where(email="a@example.com").first()
    assert user.email_verified is None
    assert stored is not None and stored.email_verified is None
    assert email_verified(user) is True


async def test_email_verified_false_is_unverified(database: Database) -> None:
    async with context(actor=SYSTEM, org=None):
        user = User(email="b@example.com", password_hash="x", name="B")
        await user.save()
    user.email_verified = False
    assert email_verified(user) is False
    user.email_verified = True
    assert email_verified(user) is True


async def test_email_verification_row_round_trips(database: Database) -> None:
    async with context(actor=SYSTEM, org=None):
        user = User(email="c@example.com", password_hash="x", name="C")
        await user.save()
        row = EmailVerification(
            user_id=user.id,
            email="c@example.com",
            purpose="register",
            token_hash="a" * 64,
            expires_at=datetime.now(UTC) + timedelta(days=1),
        )
        await row.save()
        stored = await EmailVerification.where(user_id=user.id).first()
    assert stored is not None
    assert (stored.email, stored.purpose, stored.generation, stored.used_at) == ("c@example.com", "register", 0, None)


# --- registration mails a link; ConfirmEmail (registration) ---------------------------------------


def use(settings: Settings, monkeypatch: pytest.MonkeyPatch, **update: Any) -> None:
    monkeypatch.setattr(bast_settings, "_settings", settings.model_copy(update=update))


async def _stored(email: str = "owner@example.com") -> User:
    async with context(actor=SYSTEM, org=None):
        return await User.where(email=email).first_or_fail()


async def _rows(user_id: int) -> list[EmailVerification]:
    async with context(actor=SYSTEM, org=None):
        return await EmailVerification.where(user_id=user_id).get()


async def _registered_token(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> tuple[dict[str, Any], str]:
    """Register under `optional`; the result and the verification token mailed."""
    use(settings, monkeypatch, email_verification="optional")
    result = await register()
    return result, token_in(outbox()[-1].text or "")


async def test_off_register_unchanged(database: Database) -> None:
    result = await register()
    assert set(result) == {"access_token", "refresh_token", "token_type", "organization_id"}
    assert outbox() == []
    user = await _stored()
    assert user.email_verified is None
    assert await _rows(user.id) == []


async def test_optional_register_returns_tokens_and_mails_link(
    database: Database, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    use(settings, monkeypatch, email_verification="optional")
    before = datetime.now(UTC)
    result = await register()
    assert set(result) == {"access_token", "refresh_token", "token_type", "organization_id"}
    user = await _stored()
    assert user.email_verified is False
    [mail] = outbox()
    assert mail.to == ("owner@example.com",)
    [row] = await _rows(user.id)
    assert row.email == "owner@example.com" and row.used_at is None
    assert row.token_hash == hash_token(token_in(mail.text or ""))
    ttl = timedelta(seconds=settings.email_verification_ttl)
    assert before + ttl - timedelta(seconds=60) < row.expires_at <= datetime.now(UTC) + ttl


async def test_required_register_returns_no_tokens(
    database: Database, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    use(settings, monkeypatch, email_verification="required")
    result = await register()
    assert result == {"ok": True, "verification": "sent", "organization_id": result["organization_id"]}
    assert isinstance(result["organization_id"], int)
    user = await _stored()
    assert user.email_verified is False
    async with context(actor=SYSTEM, org=None):
        assert await RefreshToken.query().count() == 0
    assert [m.to for m in outbox()] == [("owner@example.com",)]


async def test_required_register_without_organizations_returns_no_tokens(
    database: Database, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    use(settings, monkeypatch, email_verification="required")
    monkeypatch.setattr(get_hooks(), "features", get_hooks().features - {"organizations"})
    payload = {"email": "solo@example.com", "password": PASSWORD, "name": "Solo"}
    result = await run_action(
        spec_for(RegisterWithoutOrganizations), payload, actor=ANONYMOUS, organization_id=None, via="internal"
    )
    assert result == {"ok": True, "verification": "sent"}
    assert (await _stored("solo@example.com")).email_verified is False
    assert [m.to for m in outbox()] == [("solo@example.com",)]


async def test_url_template_used_in_mail(
    database: Database, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    use(
        settings,
        monkeypatch,
        email_verification="optional",
        email_verification_url="https://app.test/verify?token={token}",
    )
    await register()
    [mail] = outbox()
    match = re.search(r"https://app\.test/verify\?token=(\S+)", mail.text or "")
    assert match is not None, mail.text
    [row] = await _rows((await _stored()).id)
    assert row.token_hash == hash_token(match.group(1))


async def test_register_mail_failure_rolls_back(
    database: Database, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A verification mail that cannot be handed over fails the registration: no account without a link."""
    use(settings, monkeypatch, email_verification="required")

    async def refusing(*args: Any, **kwargs: Any) -> None:
        raise ConfigurationError("no mailer")

    monkeypatch.setattr("bast.mail.send", refusing)
    with pytest.raises(ConfigurationError):
        await register()
    async with context(actor=SYSTEM, org=None):
        assert await User.query().count() == 0
        assert await EmailVerification.query().count() == 0


async def test_confirm_marks_verified_and_signs_out(
    database: Database, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    registered, token = await _registered_token(settings, monkeypatch)
    before = await _stored()
    assert await run(ConfirmEmail, {"token": token}) == {"ok": True}
    after = await _stored()
    assert after.email_verified is True
    assert (after.session_generation or 0) == (before.session_generation or 0) + 1
    with pytest.raises(Unauthenticated):
        await run(Refresh, {"refresh_token": registered["refresh_token"]})
    assert all(row.used_at is not None for row in await _rows(after.id))
    confirmation = outbox()[-1]
    assert len(outbox()) == 2 and confirmation.to == ("owner@example.com",)
    assert "reset" in (confirmation.text or "").lower() and "password" in (confirmation.text or "").lower()


async def _refused(token: str) -> None:
    with pytest.raises(InvalidInput) as refused:
        await run(ConfirmEmail, {"token": token})
    assert refused.value.message == BAD_TOKEN
    assert refused.value.details == {"token": [{"code": "invalid_or_expired", "message": "Invalid or expired"}]}


async def test_confirm_twice_refused(database: Database, settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    _, token = await _registered_token(settings, monkeypatch)
    await run(ConfirmEmail, {"token": token})
    await _refused(token)


async def test_confirm_expired_refused(database: Database, settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    _, token = await _registered_token(settings, monkeypatch)
    async with context(actor=SYSTEM, org=None):
        row = await EmailVerification.where(token_hash=hash_token(token)).first_or_fail()
        row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await row.save()
    await _refused(token)
    assert (await _stored()).email_verified is False


async def test_confirm_unknown_refused(database: Database, settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    await _registered_token(settings, monkeypatch)
    await _refused("not-a-token-anyone-was-sent")


async def test_confirm_inactive_user_refused(
    database: Database, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, token = await _registered_token(settings, monkeypatch)
    async with context(actor=SYSTEM, org=None):
        user = await User.where(email="owner@example.com").first_or_fail()
        user.is_active = False
        await user.save()
    generation = (await _stored()).session_generation
    await _refused(token)
    after = await _stored()
    assert after.email_verified is False and after.session_generation == generation
    assert len(outbox()) == 1  # no confirmation mail


async def test_confirm_returns_no_tokens(database: Database, settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    _, token = await _registered_token(settings, monkeypatch)
    assert await run(ConfirmEmail, {"token": token}) == {"ok": True}


async def test_confirm_served_when_off(database: Database, settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    """A link mailed before an app switched verification off still confirms."""
    _, token = await _registered_token(settings, monkeypatch)
    use(settings, monkeypatch, email_verification="off")
    assert await run(ConfirmEmail, {"token": token}) == {"ok": True}
    assert (await _stored()).email_verified is True


async def test_confirm_mail_failure_still_confirms(
    database: Database, settings: Settings, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The confirmation mail is a notice: one that cannot be handed over is logged, never raised."""
    _, token = await _registered_token(settings, monkeypatch)

    async def refusing(*args: Any, **kwargs: Any) -> None:
        raise InvalidInput("cannot send")

    monkeypatch.setattr("bast.mail.send", refusing)
    with caplog.at_level(logging.ERROR, logger="bast.auth"):
        assert await run(ConfirmEmail, {"token": token}) == {"ok": True}
    assert "Could not queue the email verified mail: InvalidInput" in caplog.text
    assert "cannot send" not in caplog.text
    assert (await _stored()).email_verified is True


async def test_token_redacted_in_audit(database: Database, settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    _, token = await _registered_token(settings, monkeypatch)
    await run(ConfirmEmail, {"token": token})
    async with context(actor=SYSTEM, org=None):
        [entry] = await AuditEntry.where(action="confirm_email").get()
    assert entry.inputs["token"] == "[redacted]"
    assert token not in json.dumps(entry.inputs)


def test_confirm_email_is_registered() -> None:
    spec = spec_for(ConfirmEmail)
    assert spec.path == "/auth/email-verification/confirm"
    assert spec.policy == "public"
    assert set(spec.requires) == {"auth", "mail"}


async def test_confirm_user_id_matches_token(database: Database, settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    """Confirming one account's token verifies that account only."""
    use(settings, monkeypatch, email_verification="optional")
    first = await register("a@example.com", "A")
    await register("b@example.com", "B")
    token = token_in(outbox()[0].text or "")
    await run(ConfirmEmail, {"token": token})
    assert (await _stored("a@example.com")).id == decode_access_token(first["access_token"])
    assert (await _stored("a@example.com")).email_verified is True
    assert (await _stored("b@example.com")).email_verified is False


# --- RequestEmailVerification (resend) -------------------------------------------------------------


async def _set_verified(email: str, value: bool | None, *, active: bool = True) -> None:
    async with context(actor=SYSTEM, org=None):
        user = await User.where(email=email).first_or_fail()
        user.email_verified = value
        user.is_active = active
        await user.save()


async def test_resend_mails_unverified_account(
    database: Database, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, first = await _registered_token(settings, monkeypatch)
    assert await run(RequestEmailVerification, {"email": "owner@example.com"}) == {"ok": True}
    assert len(outbox()) == 2 and outbox()[-1].to == ("owner@example.com",)
    newest = token_in(outbox()[-1].text or "")
    await _refused(first)
    assert await run(ConfirmEmail, {"token": newest}) == {"ok": True}
    assert (await _stored()).email_verified is True


async def test_resend_same_answer_for_unknown_verified_inactive_and_odd(
    database: Database, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    use(settings, monkeypatch, email_verification="optional")
    await register("owner@example.com")
    await register("verified@example.com")
    await register("inactive@example.com")
    await _set_verified("verified@example.com", True)
    await _set_verified("inactive@example.com", False, active=False)
    sent = len(outbox())
    answers = [
        await run(RequestEmailVerification, {"email": address})
        for address in (
            "not-an-address",
            "nobody@example.com",
            "verified@example.com",
            "inactive@example.com",
            " Owner@Example.COM ",
        )
    ]
    assert answers == [{"ok": True}] * 5
    new = outbox()[sent:]
    assert [m.to for m in new] == [("owner@example.com",)]  # only the unverified one, at the stored address


async def test_resend_sends_nothing_when_off(
    database: Database, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _registered_token(settings, monkeypatch)
    use(settings, monkeypatch, email_verification="off")
    sent = len(outbox())
    assert await run(RequestEmailVerification, {"email": "owner@example.com"}) == {"ok": True}
    assert len(outbox()) == sent
    assert len(await _rows((await _stored()).id)) == 1


async def test_resend_mail_failure_still_ok(
    database: Database, settings: Settings, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _, first = await _registered_token(settings, monkeypatch)

    async def refusing(*args: Any, **kwargs: Any) -> None:
        raise InvalidInput("secret detail for owner@example.com")

    monkeypatch.setattr("bast.mail.send", refusing)
    with caplog.at_level(logging.ERROR, logger="bast.auth"):
        assert await run(RequestEmailVerification, {"email": "owner@example.com"}) == {"ok": True}
    assert "InvalidInput" in caplog.text
    assert "secret detail" not in caplog.text and "owner@example.com" not in caplog.text
    # No new link went out, so the one already mailed still works.
    assert await run(ConfirmEmail, {"token": first}) == {"ok": True}


async def test_resend_a_statement_the_database_refuses_still_ok(
    database: Database, settings: Settings, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The refusal finishes the transaction, and the answer must not say so: only an account gets this far."""
    _, first = await _registered_token(settings, monkeypatch)

    async def refused(ctx: Context, *args: Any, **kwargs: Any) -> None:
        await ctx.session.execute(sa.text("SELECT * FROM no_such_table_ev"))

    monkeypatch.setattr(verification, "_spend_unused", refused)
    with caplog.at_level(logging.ERROR, logger="bast.auth"):
        assert await run(RequestEmailVerification, {"email": "owner@example.com"}) == {"ok": True}
    assert "Could not queue the verification mail" in caplog.text
    monkeypatch.undo()
    use(settings, monkeypatch, email_verification="optional")
    assert await run(ConfirmEmail, {"token": first}) == {"ok": True}


async def test_resend_for_null_user_sends_nothing(
    database: Database, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _registered_token(settings, monkeypatch)
    await _set_verified("owner@example.com", None)
    sent = len(outbox())
    assert await run(RequestEmailVerification, {"email": "owner@example.com"}) == {"ok": True}
    assert len(outbox()) == sent


def test_request_email_verification_is_registered() -> None:
    spec = spec_for(RequestEmailVerification)
    assert spec.path == "/auth/email-verification/resend"
    assert spec.policy == "public"
    assert set(spec.requires) == {"auth", "mail"}


async def test_mail_queued_before_a_failed_write_is_not_delivered(
    database: Database, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`start_verification` queues the mail first; a write that fails after it rolls the action back, and the
    queued mail goes with it."""
    use(settings, monkeypatch, email_verification="optional")

    async def failing(self: EmailVerification, *args: Any, **kwargs: Any) -> None:
        raise ConfigurationError("write failed")

    monkeypatch.setattr(EmailVerification, "save", failing)
    with pytest.raises(ConfigurationError):
        await register()
    assert outbox() == []
    async with context(actor=SYSTEM, org=None):
        assert await User.query().count() == 0


# --- Login and Refresh under `required` ------------------------------------------------------------


async def _login(password: str = PASSWORD, email: str = "owner@example.com") -> dict[str, Any]:
    return await run(Login, {"email": email, "password": password})


async def test_required_login_unverified_refused(
    database: Database, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _registered_token(settings, monkeypatch)  # registered under optional: unverified
    use(settings, monkeypatch, email_verification="required")
    with pytest.raises(PolicyDenied, match="Email address not verified"):
        await _login()
    # Only the right password learns the account is unverified.
    with pytest.raises(Unauthenticated, match="Invalid email or password"):
        await _login("wrong password entirely")


@pytest.mark.parametrize("value", [True, None])
async def test_required_login_verified_and_null_ok(
    database: Database, settings: Settings, monkeypatch: pytest.MonkeyPatch, value: bool | None
) -> None:
    await _registered_token(settings, monkeypatch)
    await _set_verified("owner@example.com", value)
    use(settings, monkeypatch, email_verification="required")
    assert "access_token" in await _login()


async def test_optional_login_unverified_ok(
    database: Database, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _registered_token(settings, monkeypatch)
    assert (await _stored()).email_verified is False
    assert "access_token" in await _login()


async def test_switch_to_required_refuses_refresh(
    database: Database, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    result, _ = await _registered_token(settings, monkeypatch)
    use(settings, monkeypatch, email_verification="required")
    with pytest.raises(Unauthenticated, match="Invalid or expired refresh token"):
        await run(Refresh, {"refresh_token": result["refresh_token"]})
    async with context(actor=SYSTEM, org=None):
        presented = await RefreshToken.where(token_hash=hash_token(result["refresh_token"])).first_or_fail()
    assert presented.revoked_at is None  # refused, not rotated


# --- ChangeEmail, and ConfirmEmail confirming a change ----------------------------------------------

NEW_EMAIL = "new@example.com"


async def _change(new_email: str = NEW_EMAIL, password: str = PASSWORD, *, actor: Actor | None = None) -> Any:
    if actor is None:
        actor = user_actor((await _stored()).id)
    return await run(ChangeEmail, {"password": password, "new_email": new_email}, actor=actor)


async def _change_token(new_email: str = NEW_EMAIL) -> str:
    """Ask to change the account's address to `new_email`; the token mailed there."""
    assert await _change(new_email) == {"ok": True}
    message = next(m for m in reversed(outbox()) if m.to == (new_email,))
    return token_in(message.text or "")


async def _refresh_revoked(refresh_token: str) -> bool:
    async with context(actor=SYSTEM, org=None):
        row = await RefreshToken.where(token_hash=hash_token(refresh_token)).first_or_fail()
    return row.revoked_at is not None


def test_change_email_is_registered() -> None:
    spec = spec_for(ChangeEmail)
    assert spec.path == "/auth/email/change"
    assert spec.policy == "authenticated"
    assert set(spec.requires) == {"auth", "mail"}


async def test_change_email_mails_new_address_only(database: Database) -> None:
    await register()
    assert await _change(" NEW@Example.com ") == {"ok": True}
    message, notice = outbox()
    assert message.to == (NEW_EMAIL,)
    assert notice.to == ("owner@example.com",)  # the request notice (no link in it)
    assert "token:" not in (notice.text or "")
    assert message.subject == "Confirm your new email address"
    assert "Someone asked to use this email address for their account" in (message.text or "")
    assert "If it was not you, ignore this email." in (message.text or "")
    assert "create an account" not in (message.text or "")
    token = token_in(message.text or "")
    user = await _stored()  # the address is unchanged until confirmed
    [row] = await _rows(user.id)
    assert (row.email, row.token_hash, row.used_at) == (NEW_EMAIL, hash_token(token), None)


async def test_change_wrong_password_refused(database: Database) -> None:
    await register()
    with pytest.raises(InvalidInput) as refused:
        await _change(password="not the password at all")
    assert refused.value.message == "Incorrect password"
    assert refused.value.details == {"password": [{"code": "wrong_password", "message": "Incorrect password"}]}
    assert outbox() == []
    assert await _rows((await _stored()).id) == []


async def test_change_to_same_address_refused(database: Database) -> None:
    await register()
    with pytest.raises(InvalidInput) as refused:
        await _change(" OWNER@example.com")
    assert refused.value.message == "This is already the account's email"
    assert refused.value.details == {"new_email": [{"code": "unchanged", "message": "Unchanged"}]}
    assert outbox() == []
    assert await _rows((await _stored()).id) == []


async def test_change_to_taken_address_answers_ok_and_sends_nothing(database: Database) -> None:
    await register()
    await register(NEW_EMAIL, "Other Org")
    assert await _change() == {"ok": True}
    assert outbox() == []
    assert await _rows((await _stored()).id) == []


@pytest.mark.parametrize(
    "actor", [Actor(type="api_key", id="1", roles=frozenset({"owner"})), Actor(type="agent", id="1"), SYSTEM]
)
async def test_change_by_api_key_or_system_refused(database: Database, actor: Actor) -> None:
    await register()
    with pytest.raises(PolicyDenied) as refused:
        await _change(actor=actor)
    assert refused.value.message == "Only a signed-in user can change their email"
    assert outbox() == []


async def test_change_by_missing_or_inactive_user_refused(database: Database) -> None:
    await register()
    with pytest.raises(PolicyDenied, match="Only a signed-in user can change their email"):
        await _change(actor=user_actor(999_999))
    await _set_verified("owner@example.com", None, active=False)
    with pytest.raises(PolicyDenied, match="Only a signed-in user can change their email"):
        await _change()
    assert outbox() == []


@pytest.mark.parametrize("mode", ["off", "optional", "required"])
async def test_change_works_when_setting_off(
    database: Database, settings: Settings, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """Served whatever `EMAIL_VERIFICATION` is: a change is confirmed from the new address in every mode."""
    use(settings, monkeypatch, email_verification=mode)
    await register()
    token = await _change_token()
    assert await run(ConfirmEmail, {"token": token}) == {"ok": True}
    user = await _stored(NEW_EMAIL)
    assert user.email_verified is True


async def test_old_address_stays_until_confirmed(database: Database) -> None:
    await register()
    await _change_token()
    assert "access_token" in await _login()
    with pytest.raises(Unauthenticated):
        await _login(email=NEW_EMAIL)


async def test_confirm_change_swaps_and_signs_out(database: Database) -> None:
    registered = await register()
    before = await _stored()
    token = await _change_token()
    assert await run(ConfirmEmail, {"token": token}) == {"ok": True}
    after = await _stored(NEW_EMAIL)
    assert after.id == before.id
    assert after.email_verified is True
    assert (after.session_generation or 0) == (before.session_generation or 0) + 1
    with pytest.raises(Unauthenticated):
        await run(Refresh, {"refresh_token": registered["refresh_token"]})
    assert all(row.used_at is not None for row in await _rows(after.id))
    notice = outbox()[-1]
    assert len(outbox()) == 3 and notice.to == ("owner@example.com",)  # link, request notice, changed notice
    assert notice.subject == "Your email address was changed"
    text = notice.text or ""
    assert "changed" in text and "contact the app's support straight away" in text
    assert "a password reset would now go to the new address" in text
    assert NEW_EMAIL not in text
    assert "access_token" in await _login(email=NEW_EMAIL)
    with pytest.raises(Unauthenticated):
        await _login()


async def test_confirm_change_voids_password_resets(database: Database) -> None:
    await register()
    await run(RequestPasswordReset, {"email": "owner@example.com"})
    reset_token = token_in(outbox()[-1].text or "")
    token = await _change_token()
    await run(ConfirmEmail, {"token": token})
    with pytest.raises(InvalidInput, match="Invalid or expired reset token"):
        await run(ResetPassword, {"token": reset_token, "password": "an entirely new passphrase"})


async def _assert_nothing_changed(before: User, refresh_token: str, change_token: str) -> None:
    after = await _stored()
    assert (after.email, after.email_verified, after.session_generation) == (
        before.email,
        before.email_verified,
        before.session_generation,
    )
    assert not await _refresh_revoked(refresh_token)
    async with context(actor=SYSTEM, org=None):
        row = await EmailVerification.where(token_hash=hash_token(change_token)).first_or_fail()
    assert row.used_at is None
    assert len(outbox()) == 2  # the link and the request notice only: no changed notice


async def _refused_as_taken(token: str) -> None:
    with pytest.raises(InvalidInput) as refused:
        await run(ConfirmEmail, {"token": token})
    assert refused.value.message == "An account with this email already exists"
    assert refused.value.details == {"email": [{"code": "already_registered", "message": "Already registered"}]}
    assert [refused.value.__cause__, refused.value.__context__] == [None, None]  # not the save's refusal


async def test_confirm_change_refused_if_address_taken_meanwhile(database: Database) -> None:
    registered = await register()
    before = await _stored()
    token = await _change_token()
    async with context(actor=SYSTEM, org=None):  # another account takes the address (no mail)
        await User(email=NEW_EMAIL, password_hash="x", name="Other").save()
    await _refused_as_taken(token)
    await _assert_nothing_changed(before, registered["refresh_token"], token)


async def test_confirm_change_unique_violation_refused_as_taken(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An account registered between the check and the update: the unique constraint refuses it, with the same
    answer, and nothing changes."""
    registered = await register()
    before = await _stored()
    token = await _change_token()
    async with context(actor=SYSTEM, org=None):
        await User(email=NEW_EMAIL, password_hash="x", name="Other").save()

    async def nobody(email: str) -> None:  # the check ran before the other account committed
        return None

    monkeypatch.setattr(verification, "user_by_email", nobody)
    await _refused_as_taken(token)
    await _assert_nothing_changed(before, registered["refresh_token"], token)


@pytest.mark.parametrize(
    ("constraint", "answer"),
    [
        ("ck_users_email_lower", ("Invalid input", {"email": [{"code": "not_an_email", "message": "Must be an email address"}]})),
        (None, ("An account with this email already exists", {"email": [{"code": "already_registered", "message": "Already registered"}]})),
    ],
    ids=["check-named", "unnamed"],
)
async def test_confirm_change_refused_by_the_lower_case_check_is_not_taken(
    database: Database,
    monkeypatch: pytest.MonkeyPatch,
    constraint: str | None,
    answer: tuple[str, dict[str, str]],
) -> None:
    """A refusal by `ck_users_email_lower` (the database's `lower()` folds a character Python's left) is not a
    taken address: a 422 on `email` with the address's own message. A driver that does not name the constraint
    gives no way to tell it from the unique key: still taken."""
    registered = await register()
    before = await _stored()
    token = await _change_token()
    save = User.save

    async def refuse(self: User) -> None:
        if self.email == NEW_EMAIL:
            error = InvalidInput("refused")
            error.database = DatabaseRefusal("IntegrityError", "23514", constraint)
            raise error
        await save(self)

    monkeypatch.setattr(User, "save", refuse)
    with pytest.raises(InvalidInput) as refused:
        await run(ConfirmEmail, {"token": token})
    assert (refused.value.message, refused.value.details) == answer
    if constraint is not None:  # named, as `save` names it (the taken answer is Register's word for word, unnamed)
        assert refused.value.database is not None and refused.value.database.constraint == constraint
    assert [refused.value.__cause__, refused.value.__context__] == [None, None]  # not the save's refusal
    monkeypatch.setattr(User, "save", save)
    await _assert_nothing_changed(before, registered["refresh_token"], token)


@pytest.mark.parametrize("refusal", [None, DatabaseRefusal("DataError", "22001")], ids=["not-database", "data-error"])
async def test_confirm_change_other_refusals_are_not_taken(
    database: Database, monkeypatch: pytest.MonkeyPatch, refusal: DatabaseRefusal | None
) -> None:
    """Only a unique violation is answered as a taken address: any other refusal of the save is raised as it is."""
    await register()
    token = await _change_token()
    save = User.save

    async def refuse(self: User) -> None:
        if self.email == NEW_EMAIL:
            error = InvalidInput("Some other refusal")
            error.database = refusal
            raise error
        await save(self)

    monkeypatch.setattr(User, "save", refuse)
    with pytest.raises(InvalidInput) as refused:
        await run(ConfirmEmail, {"token": token})
    assert refused.value.message == "Some other refusal"
    assert refused.value.database == refusal


async def test_second_change_supersedes_first(database: Database) -> None:
    await register()
    first = await _change_token("first@example.com")
    second = await _change_token("second@example.com")
    await _refused(first)
    assert await run(ConfirmEmail, {"token": second}) == {"ok": True}
    assert (await _stored("second@example.com")).email_verified is True


async def test_change_keeps_registration_link(
    database: Database, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A change link supersedes earlier change links only: the link for the current address still works."""
    _, registration = await _registered_token(settings, monkeypatch)
    await _change_token()
    assert await run(ConfirmEmail, {"token": registration}) == {"ok": True}
    assert (await _stored()).email_verified is True


async def test_registration_link_refused_after_change_confirmed(
    database: Database, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, registration = await _registered_token(settings, monkeypatch)
    change = await _change_token()
    await run(ConfirmEmail, {"token": change})
    await _refused(registration)


async def test_confirm_change_notice_failure_logged(
    database: Database, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    await register()
    token = await _change_token()

    async def refusing(*args: Any, **kwargs: Any) -> None:
        raise InvalidInput("cannot send")

    monkeypatch.setattr("bast.mail.send", refusing)
    with caplog.at_level(logging.ERROR, logger="bast.auth"):
        assert await run(ConfirmEmail, {"token": token}) == {"ok": True}
    assert "Could not queue the email changed mail: InvalidInput" in caplog.text
    assert "cannot send" not in caplog.text
    assert (await _stored(NEW_EMAIL)).email_verified is True


async def test_change_password_redacted_in_audit(database: Database) -> None:
    await register()
    await _change()
    async with context(actor=SYSTEM, org=None):
        [entry] = await AuditEntry.where(action="change_email").get()
    assert entry.inputs["password"] == "[redacted]"
    assert PASSWORD not in json.dumps(entry.inputs)


# --- invitations verify the address they create; the "email.verified" policy ------------------------


async def _invite(email: str) -> str:
    """Register an owner and invite `email`; the invitation token."""
    result = await register()
    owner_id, org_id = decode_access_token(result["access_token"]), result["organization_id"]
    await run(InviteMember, {"email": email, "role": "member"}, actor=user_actor(owner_id, "owner"), org=org_id)
    return token_in(outbox()[-1].text or "")


async def test_invitation_creates_verified_user(database: Database) -> None:
    token = await _invite("new@example.com")
    await run(AcceptInvitation, {"token": token, "password": PASSWORD, "name": "New"})
    assert (await _stored("new@example.com")).email_verified is True


async def test_invitation_leaves_existing_unverified_user_unverified(database: Database) -> None:
    await register("new@example.com", "Other Org")
    await _set_verified("new@example.com", False)
    token = await _invite("new@example.com")
    await run(AcceptInvitation, {"token": token, "password": PASSWORD})
    assert (await _stored("new@example.com")).email_verified is False


async def test_invitation_does_not_verify_an_account_someone_else_registered(
    database: Database, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under `required` an attacker registers the victim's address; the victim, holding only the token, cannot
    accept onto the attacker's account (ClickUp 17tnw2bq3qq), and an acceptance with the account's password
    leaves it unverified too: accepting never verifies an existing account's address."""
    use(settings, monkeypatch, email_verification="required")
    await register("victim@example.com", "Attacker Org")
    use(settings, monkeypatch, email_verification="off")  # an owner who can invite (no tokens under required)
    token = await _invite("victim@example.com")
    use(settings, monkeypatch, email_verification="required")
    with pytest.raises(InvalidInput, match="existing account"):
        await run(AcceptInvitation, {"token": token})
    await run(AcceptInvitation, {"token": token, "password": PASSWORD})
    with pytest.raises(PolicyDenied, match="Email address not verified"):
        await _login(email="victim@example.com")
    assert (await _stored("victim@example.com")).email_verified is False


async def test_invitation_leaves_unknown_verification_alone(database: Database) -> None:
    await register("new@example.com", "Other Org")
    token = await _invite("new@example.com")
    await run(AcceptInvitation, {"token": token, "password": PASSWORD})
    assert (await _stored("new@example.com")).email_verified is None


async def test_verified_policy(database: Database) -> None:
    await register("unknown@example.com", "A Org")
    await register("yes@example.com", "B Org")
    await register("no@example.com", "C Org")
    await _set_verified("yes@example.com", True)
    await _set_verified("no@example.com", False)
    async with context(actor=SYSTEM, org=None):
        ids = {e: (await User.where(email=e + "@example.com").first_or_fail()).id for e in ("unknown", "yes", "no")}
    async with context(actor=SYSTEM, org=None):
        assert await is_verified(user_actor(ids["yes"])) is True
        assert await is_verified(user_actor(ids["unknown"])) is True
        assert await is_verified(user_actor(ids["no"])) is False
        assert await is_verified(user_actor(999_999)) is False  # no such user
        assert await is_verified(ANONYMOUS) is False
        assert await is_verified(Actor(type="api_key", id=str(ids["yes"]))) is False
        assert await is_verified(SYSTEM) is True


async def test_verified_policy_guards_an_action(database: Database) -> None:
    class Guarded(Action):
        """Test-only: needs a verified account."""

        policy = "email.verified"

        async def handle(self, ctx: Context) -> dict[str, bool]:
            return {"ok": True}

    await register("yes@example.com", "B Org")
    await register("no@example.com", "C Org")
    await _set_verified("no@example.com", False)
    yes, no = (await _stored("yes@example.com")).id, (await _stored("no@example.com")).id
    assert await run(Guarded, {}, actor=user_actor(yes)) == {"ok": True}
    with pytest.raises(PolicyDenied):
        await run(Guarded, {}, actor=user_actor(no))


def test_app_policy_named_verified_registers_alongside() -> None:
    """The built-in is namespaced ("email.verified"), so an app may name its own policy "verified"."""

    @policy("verified")
    def mine(actor: Actor, record: Any | None = None) -> bool:
        return True

    assert _policies["verified"] is mine
    assert _policies["email.verified"] is is_verified


# --- a pending change dies on any sign-out everywhere; links carry their purpose ---------------------


async def test_change_request_notifies_current_address(database: Database) -> None:
    await register()
    await _change()
    [notice] = [m for m in outbox() if m.to == ("owner@example.com",)]
    assert notice.subject == "Someone asked to change your email address"
    text = notice.text or ""
    assert "reset your password" in text and "cancels the request" in text
    assert NEW_EMAIL not in text and "new@" not in text


async def test_change_request_notice_failure_logged(
    database: Database, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    await register()
    import bast.mail

    real_send = bast.mail.send

    async def refusing_old_address(to: str, *args: Any, **kwargs: Any) -> Any:
        if to == "owner@example.com":
            raise InvalidInput("cannot send")
        return await real_send(to, *args, **kwargs)

    monkeypatch.setattr("bast.mail.send", refusing_old_address)
    with caplog.at_level(logging.ERROR, logger="bast.auth"):
        assert await _change() == {"ok": True}
    assert "Could not queue the email change requested mail: InvalidInput" in caplog.text
    assert "cannot send" not in caplog.text
    assert [m.to for m in outbox()] == [(NEW_EMAIL,)]


async def test_password_reset_cancels_pending_change(database: Database) -> None:
    await register()
    token = await _change_token()
    await run(RequestPasswordReset, {"email": "owner@example.com"})
    reset_token = token_in(outbox()[-1].text or "")
    await run(ResetPassword, {"token": reset_token, "password": "an entirely new passphrase"})
    await _refused(token)
    assert (await _stored()).email == "owner@example.com"


async def test_confirmed_registration_cancels_pending_change(
    database: Database, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, registration = await _registered_token(settings, monkeypatch)
    change = await _change_token()
    assert await run(ConfirmEmail, {"token": registration}) == {"ok": True}
    await _refused(change)
    assert (await _stored()).email == "owner@example.com"


async def test_rows_record_purpose_and_generation(
    database: Database, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _registered_token(settings, monkeypatch)
    await _change_token()
    user = await _stored()
    rows = sorted(await _rows(user.id), key=lambda row: row.id)
    assert [(row.purpose, row.email) for row in rows] == [("register", "owner@example.com"), ("change", NEW_EMAIL)]
    assert {row.generation for row in rows} == {user.session_generation or 0}


async def _set_email(old: str, new: str) -> None:
    """App code moving an account to another address directly (an admin tool, a script)."""
    async with context(actor=SYSTEM, org=None):
        user = await User.where(email=old).first_or_fail()
        user.email = new
        await user.save()


async def test_registration_link_refused_after_app_changes_address(
    database: Database, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, token = await _registered_token(settings, monkeypatch)
    await _set_email("owner@example.com", "b@example.com")
    await _refused(token)
    after = await _stored("b@example.com")
    assert (after.email, after.email_verified) == ("b@example.com", False)


async def test_change_link_refused_once_address_already_applied(database: Database) -> None:
    await register()
    token = await _change_token()
    await _set_email("owner@example.com", NEW_EMAIL)
    await _refused(token)
    assert (await _stored(NEW_EMAIL)).email_verified is None


@pytest.mark.parametrize(
    ("actor", "expected"),
    [
        (Actor(type="user", id="42"), 42),
        (Actor(type="user", id="x42"), None),
        (Actor(type="user", id=None), None),
        (Actor(type="api_key", id="42"), None),
        (SYSTEM, None),
        (ANONYMOUS, None),
    ],
)
def test_user_id_of(actor: Actor, expected: int | None) -> None:
    from bast.auth.actions import user_id_of

    assert user_id_of(actor) == expected
