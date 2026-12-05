"""Email verification (the `auth` feature with `mail`): proving a user owns the address on their account.

`EMAIL_VERIFICATION` decides what registration does: `off` (the default) changes nothing; `optional` stores
the account unverified and mails it a verification link; `required` does the same and returns no tokens.
A link is a single-use token (only its sha256 hex is stored, in an `EmailVerification` row) valid for
`EMAIL_VERIFICATION_TTL` seconds.

`ConfirmEmail` takes the token. It never signs its holder in (a forwarded mail must not become a session):
it marks the address verified, signs the account out everywhere, and mails the owner a notice that tells
them to reset the password if they did not create the account (someone may have registered their address
first, with a password of their own).

Lock order, as everywhere: the token row (`locked_by_hash`), then the user's refresh tokens and the user row
(`_sign_out_everywhere`, `locked_user`).
"""

import logging
from datetime import timedelta
from typing import Any, Final, cast

from sqlalchemy import CursorResult, update

from bast._context import Context, current_context
from bast.actions import Action
from bast.auth.actions import Token, locked_by_hash, locked_user, utcnow
from bast.auth.actions import _sign_out_everywhere  # pyright: ignore[reportPrivateUsage]  # the one sign-out
from bast.auth.models import EmailVerification, User
from bast.auth.tokens import hash_token, new_opaque_token
from bast.errors import InvalidInput
from bast.settings import get_settings

logger = logging.getLogger("bast.auth")

BAD_VERIFICATION: Final = "Invalid or expired verification token"


def _refused() -> InvalidInput:
    return InvalidInput(BAD_VERIFICATION, details={"token": "Invalid or expired"})


def _lifetime(seconds: int) -> str:
    """`seconds` in words: "24 hours", "30 minutes", "90 seconds"."""
    for unit, size in (("hour", 3600), ("minute", 60)):
        if seconds % size == 0:
            count = seconds // size
            return f"{count} {unit}{'' if count == 1 else 's'}"
    return f"{seconds} seconds"


def verification_mail_body(token: str) -> str:
    """The text of a verification mail: the `EMAIL_VERIFICATION_URL` link with `token` in it, or (unset)
    the bare token on a `token: ...` line."""
    settings = get_settings()
    template = settings.email_verification_url
    if template is None:
        proof = f"Use this verification\ntoken: {token}"
    else:
        proof = f"Open this link to confirm it:\n{template.replace('{token}', token)}"
    return (
        f"Please confirm this email address for your account. {proof}\n\n"
        f"It expires in {_lifetime(settings.email_verification_ttl)}. "
        "If you did not create an account, ignore this email."
    )


async def start_verification(user: User, email: str) -> None:
    """Mail `email` a new verification link for `user`, in the current action.

    The user's earlier unused tokens for `email` are marked used (only the newest link works), a new row is
    written, and the mail handed over. A mail that cannot be handed over raises, failing the action (and
    rolling the row back with it). `email` must be an address stored in the database."""
    ctx = current_context()
    now = utcnow()
    table = EmailVerification.__table__
    await ctx.session.execute(
        update(table)
        .where(table.c.user_id == user.id, table.c.email == email, table.c.used_at.is_(None))
        .values(used_at=now)
    )
    plaintext, token_hash = new_opaque_token()
    expires_at = now + timedelta(seconds=get_settings().email_verification_ttl)
    await EmailVerification(user_id=user.id, email=email, token_hash=token_hash, expires_at=expires_at).save()
    from bast.mail import send  # only apps with the `mail` feature turn verification on (checked at start-up)

    await send(email, "Confirm your email address", verification_mail_body(plaintext))


_CONFIRMED_BODY: Final = (
    "The email address of your account is now verified, and every session of the account was signed out.\n\n"
    "If you did not create this account, someone else registered it with your address: reset the password "
    "to take it over."
)


class ConfirmEmail(Action):
    """Confirm an email address with the token from a verification mail. Never signs the caller in.

    Marks the address verified and signs the account out of every session, then mails the owner a notice
    (which says to reset the password if they did not create the account). An unknown, used or expired
    token, or an account that is gone or disabled, is refused. Served whatever `EMAIL_VERIFICATION` is: a
    link mailed before the app switched verification off still confirms.
    """

    policy = "public"
    requires = ("auth", "mail")
    path = "/auth/email-verification/confirm"

    async def handle(self, ctx: Context, token: Token) -> dict[str, Any]:
        row = await locked_by_hash(ctx, EmailVerification, hash_token(token))
        now = utcnow()
        if row is None or row.used_at is not None or row.expires_at <= now:
            raise _refused()
        table = EmailVerification.__table__
        spent = await ctx.session.execute(
            update(table).where(table.c.id == row.id, table.c.used_at.is_(None)).values(used_at=now)
        )
        # The row lock makes a concurrent confirm wait and then read the row as used; this guard covers
        # databases without row locks (SQLite), where the loser simply fails.
        if cast(CursorResult[Any], spent).rowcount != 1:
            raise _refused()
        # Revokes the refresh tokens, then locks the user row and moves its session generation on. A refusal
        # below rolls all of it back.
        if not await _sign_out_everywhere(ctx, row.user_id):
            raise _refused()
        user = await locked_user(ctx, row.user_id)
        if user is None or not user.is_active or row.email != user.email:
            raise _refused()  # gone, disabled, or a token for another address (an address change: not yet served)
        user.email_verified = True
        await user.save()
        await ctx.session.execute(
            update(table).where(table.c.user_id == user.id, table.c.used_at.is_(None)).values(used_at=now)
        )
        from bast.mail import send  # only apps with the `mail` feature serve this action

        try:
            await send(user.email, "Your email address is verified", _CONFIRMED_BODY)
        except Exception as error:  # a notice: the address is verified either way
            logger.error("Could not queue the email verified mail: %s", type(error).__name__)
        return {"ok": True}


__all__ = ["BAD_VERIFICATION", "ConfirmEmail", "start_verification", "verification_mail_body"]
