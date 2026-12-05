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
from datetime import datetime, timedelta
from typing import Annotated, Any, Final, cast

from pydantic import Field
from sqlalchemy import CursorResult, select, update

from bast._context import Context, current_context
from bast.actions import Action
from bast.auth.actions import (
    REVOKE_BATCH,
    Token,
    _normalise_email,  # pyright: ignore[reportPrivateUsage]
    locked_by_hash,
    locked_user,
    user_by_email,
    utcnow,
)
from bast.auth.actions import _sign_out_everywhere  # pyright: ignore[reportPrivateUsage]  # the one sign-out
from bast.auth.models import EmailVerification, User, email_verified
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


async def _spend_unused(ctx: Context, user_id: int, now: datetime, *, email: str | None = None) -> None:
    """Mark the user's unused verification rows (for `email` only, when given) used at `now`.

    The ids are read first and the update goes by primary key, as `_revoke_refresh_tokens` does: an UPDATE
    through the `user_id` index makes InnoDB (MySQL, MariaDB) lock every row it scans and, when it matches
    nothing (a new account), the gap at the end of the index. Two registrations holding that gap then
    deadlock (1213) on each other's insert of their new row. With no ids there is no UPDATE at all."""
    table = EmailVerification.__table__
    unused = select(table.c.id).where(table.c.user_id == user_id, table.c.used_at.is_(None))
    if email is not None:
        unused = unused.where(table.c.email == email)
    ids = (await ctx.session.execute(unused.order_by(table.c.id))).scalars().all()
    for start in range(0, len(ids), REVOKE_BATCH):
        batch = ids[start : start + REVOKE_BATCH]
        await ctx.session.execute(
            update(table).where(table.c.id.in_(batch), table.c.used_at.is_(None)).values(used_at=now)
        )


async def start_verification(user: User, email: str) -> None:
    """Mail `email` a new verification link for `user`, in the current action.

    The mail is queued first, then the user's earlier unused tokens for `email` are marked used (only the newest
    link works) and a new row is written. A mail that cannot be queued raises before any write.
    `email` must be an address stored in the database."""
    ctx = current_context()
    now = utcnow()
    plaintext, token_hash = new_opaque_token()
    from bast.mail import send  # only apps with the `mail` feature turn verification on (checked at start-up)

    # The mail goes first. Inside an action `send` only queues the message, which is delivered when the action
    # commits, so a rollback after it sends nothing. A mail that cannot be queued then raises before anything is
    # written: the user's earlier link still works, and no row is left for a link nobody received.
    await send(email, "Confirm your email address", verification_mail_body(plaintext))
    await _spend_unused(ctx, user.id, now, email=email)
    expires_at = now + timedelta(seconds=get_settings().email_verification_ttl)
    await EmailVerification(user_id=user.id, email=email, token_hash=token_hash, expires_at=expires_at).save()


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
        await _spend_unused(ctx, user.id, now)
        from bast.mail import send  # only apps with the `mail` feature serve this action

        try:
            await send(user.email, "Your email address is verified", _CONFIRMED_BODY)
        except Exception as error:  # a notice: the address is verified either way
            logger.error("Could not queue the email verified mail: %s", type(error).__name__)
        return {"ok": True}


class RequestEmailVerification(Action):
    """Mail a new verification link to an account whose address is not yet verified. Always answers ok.

    The same answer for an address of any shape, an unknown or inactive account, a verified one, and a mail
    that cannot be sent: it must not say which accounts exist. Only an active account whose
    `email_verified` is False is mailed, at its stored address; its earlier unused links stop working. With
    `EMAIL_VERIFICATION` off it sends nothing. As with the password reset, a mailed answer takes longer than
    an unmailed one (documented).
    """

    policy = "public"
    requires = ("auth", "mail")
    path = "/auth/email-verification/resend"

    async def handle(self, ctx: Context, email: Annotated[str, Field(max_length=320)]) -> dict[str, Any]:
        if get_settings().email_verification == "off":
            return {"ok": True}
        try:
            email = _normalise_email(email)
        except ValueError:
            return {"ok": True}
        user = await user_by_email(email)
        if user is None or not user.is_active or email_verified(user):
            return {"ok": True}
        try:
            await start_verification(user, user.email)  # the stored address, never the typed one
        except Exception as error:  # never told to the caller: it would say the account exists
            logger.error("Could not queue the verification mail: %s", type(error).__name__)
        return {"ok": True}


__all__ = [
    "BAD_VERIFICATION",
    "ConfirmEmail",
    "RequestEmailVerification",
    "start_verification",
    "verification_mail_body",
]
