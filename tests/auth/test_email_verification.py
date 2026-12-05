"""Email verification foundation: settings, the `users.email_verified` column, the `EmailVerification` model."""

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from bast._context import context
from bast.app import Bast
from bast.auth import EmailVerification, User
from bast.auth.models import email_verified
from bast.database import Database
from bast.errors import ConfigurationError
from bast.settings import Settings
from tests.auth.test_auth_actions import SYSTEM


def test_settings_defaults(settings: Settings) -> None:
    s = Settings()
    assert s.email_verification == "off"
    assert s.email_verification_url is None
    assert s.email_verification_ttl == 86400


def test_url_without_token_placeholder_refused(settings: Settings) -> None:
    with pytest.raises(ValidationError):
        Settings(email_verification_url="https://app.example.com/verify")


def test_url_with_two_placeholders_refused(settings: Settings) -> None:
    with pytest.raises(ValidationError):
        Settings(email_verification_url="https://a.example.com/{token}?t={token}")


def test_url_with_one_placeholder_accepted(settings: Settings) -> None:
    s = Settings(email_verification_url="https://a.example.com/verify?t={token}")
    assert s.email_verification_url == "https://a.example.com/verify?t={token}"


def test_ttl_below_60_refused(settings: Settings) -> None:
    with pytest.raises(ValidationError):
        Settings(email_verification_ttl=59)
    assert Settings(email_verification_ttl=60).email_verification_ttl == 60


def test_unknown_mode_refused(settings: Settings) -> None:
    with pytest.raises(ValidationError):
        Settings(email_verification="strict")  # type: ignore[arg-type]


@pytest.mark.parametrize("mode", ["optional", "required"])
def test_verification_without_mail_refused_at_startup(settings: Settings, mode: str) -> None:
    cfg = settings.model_copy(update={"email_verification": mode})
    with pytest.raises(ConfigurationError, match=r"EMAIL_VERIFICATION.*mail|mail.*EMAIL_VERIFICATION"):
        Bast(features=["database", "auth"], settings=cfg)


def test_verification_off_without_mail_starts(settings: Settings) -> None:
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
            user_id=user.id, email="c@example.com", token_hash="a" * 64, expires_at=datetime.now(UTC) + timedelta(days=1)
        )
        await row.save()
        stored = await EmailVerification.where(user_id=user.id).first()
    assert stored is not None
    assert stored.email == "c@example.com" and stored.used_at is None
