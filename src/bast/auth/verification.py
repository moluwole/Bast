"""Email verification (the `auth` feature with `mail`): proving a user owns the address on their account.

`EMAIL_VERIFICATION` decides what registration does: `off` (the default) changes nothing; `optional` stores
the account unverified and mails it a verification link; `required` does the same and returns no tokens.
A link is a single-use token (only its sha256 hex is stored, in an `EmailVerification` row) valid for
`EMAIL_VERIFICATION_TTL` seconds.

`ChangeEmail` (a signed-in user, with their password) mails a link to a new address, and a notice to the
current one (which says a password reset cancels the request); the account keeps its old address until that
link is confirmed. Each row records its `purpose` ("register" or "change") and the user's session generation
when it was written.

`ConfirmEmail` takes the token. It never signs its holder in (a forwarded mail must not become a session).
A "register" link, while the account still has its address, marks it verified, signs the account out
everywhere, and mails the owner a notice that tells them to reset the password if they did not create the
account (someone may have registered their address first, with a password of their own). A "change" link,
while the account does not have the address yet and has not been signed out everywhere since the request (a
password reset, reuse detection, a confirmed link), voids the account's unused password reset tokens (they
went to the old address), signs it out everywhere, sets the new address, verified, and mails a notice to the
old one. Any other link is refused as invalid.

Lock order, as everywhere: the token row (`locked_by_hash`), then (a change) the user's password reset rows,
then the user's refresh tokens and the user row (`_sign_out_everywhere`, `locked_user`). `ResetPassword` takes
its own reset row first, then the user's other reset rows, the refresh tokens and the user. With one unused
reset link the two serialize. With several, no order on the reset rows avoids a cycle (the reset holds the row
it was given while the change waits on it, and the change may hold another the reset updates next), so a
confirmed change and a reset can deadlock: the database detects it, one request fails, and the data stays
consistent (as with two links of one account confirmed at once).
"""

import logging
from datetime import datetime, timedelta
from typing import Annotated, Any, Final, Literal, cast

from pydantic import Field
from sqlalchemy import CursorResult, Select, Table, select, update
from sqlalchemy.exc import IntegrityError

from bast._context import Context, current_context
from bast.actions import Action
from bast.auth.actions import (
    EMAIL_TAKEN,
    REVOKE_BATCH,
    Email,
    Password,
    Token,
    _normalise_email,  # pyright: ignore[reportPrivateUsage]
    email_holder,
    generation_of,
    locked_by_hash,
    locked_user,
    refused_address,
    user_by_email,
    user_id_of,
    utcnow,
)
from bast.auth.actions import _sign_out_everywhere  # pyright: ignore[reportPrivateUsage]  # the one sign-out
from bast.auth.actions import check_password
from bast.auth.email_policy import check_async_rules
from bast.auth.models import EmailVerification, PasswordReset, User, account_live, email_verified
from bast.auth.results import OkResult
from bast.auth.tokens import hash_token, new_opaque_token
from bast.errors import DatabaseRefusal, FieldError, InvalidInput, PolicyDenied, logged
from bast.settings import get_settings

logger = logging.getLogger("bast.auth")

BAD_VERIFICATION: Final = "Invalid or expired verification token"

type Purpose = Literal["register", "change"]


def _refused() -> InvalidInput:
    return InvalidInput(BAD_VERIFICATION, details={"token": FieldError(code="invalid_or_expired", message="Invalid or expired")})


def _taken() -> InvalidInput:
    """The answer when another account holds the address: Register's, word for word."""
    return InvalidInput(EMAIL_TAKEN, details={"email": FieldError(code="already_registered", message="Already registered")})


def _lifetime(seconds: int) -> str:
    """`seconds` in words: "24 hours", "30 minutes", "90 seconds"."""
    for unit, size in (("hour", 3600), ("minute", 60)):
        if seconds % size == 0:
            count = seconds // size
            return f"{count} {unit}{'' if count == 1 else 's'}"
    return f"{seconds} seconds"


def verification_mail_body(token: str, *, change: bool = False) -> str:
    """The text of a verification mail: the `EMAIL_VERIFICATION_URL` link with `token` in it, or (unset)
    the bare token on a `token: ...` line. With `change`, the mail for a new address (`ChangeEmail`)."""
    settings = get_settings()
    template = settings.email_verification_url
    if template is None:
        proof = f"Use this verification\ntoken: {token}"
    else:
        proof = f"Open this link to confirm it:\n{template.replace('{token}', token)}"
    expires = f"It expires in {_lifetime(settings.email_verification_ttl)}. "
    if change:
        return (
            f"Someone asked to use this email address for their account. To confirm it: {proof}\n\n"
            f"{expires}If it was not you, ignore this email."
        )
    return (
        f"Please confirm this email address for your account. {proof}\n\n"
        f"{expires}If you did not create an account, ignore this email."
    )


async def _spend_unused(ctx: Context, user_id: int, now: datetime, *, purpose: Purpose | None = None) -> None:
    """Mark the user's unused verification rows (of `purpose` only, when given) used at `now`.

    The ids are read first and the update goes by primary key, as `_revoke_refresh_tokens` does: an UPDATE
    through the `user_id` index makes InnoDB (MySQL, MariaDB) lock every row it scans and, when it matches
    nothing (a new account), the gap at the end of the index. Two registrations holding that gap then
    deadlock (1213) on each other's insert of their new row. With no ids there is no UPDATE at all."""
    table = EmailVerification.__table__
    unused = select(table.c.id).where(table.c.user_id == user_id, table.c.used_at.is_(None))
    if purpose is not None:
        unused = unused.where(table.c.purpose == purpose)
    await _spend_by_id(ctx, table, unused, now)


async def spend_unused_links(ctx: Context, user_id: int, now: datetime) -> None:
    """Mark every unused verification link of the user (either purpose) used at `now`: the account was soft-deleted
    (`bast.auth.actions.revoke_deleted_account`)."""
    await _spend_unused(ctx, user_id, now)


async def _spend_by_id(ctx: Context, table: Table, unused: Select[Any], now: datetime) -> None:
    """Set `used_at` to `now` on the rows of `table` whose ids `unused` selects: the ids read first, in order,
    then updated by primary key, at most REVOKE_BATCH a statement (see `_spend_unused`)."""
    ids = (await ctx.session.execute(unused.order_by(table.c.id))).scalars().all()
    for start in range(0, len(ids), REVOKE_BATCH):
        batch = ids[start : start + REVOKE_BATCH]
        await ctx.session.execute(
            update(table).where(table.c.id.in_(batch), table.c.used_at.is_(None)).values(used_at=now)
        )


async def _void_password_resets(ctx: Context, user_id: int, now: datetime) -> None:
    """Mark the user's unused password reset rows used at `now`: they were mailed to an address the account no
    longer has. By id, as `_spend_unused` (no gap locks on MySQL and MariaDB). A reset whose row `ResetPassword`
    holds makes this wait for it to finish; the row is then read as used and left alone. With several unused
    reset rows a concurrent `ResetPassword` can deadlock with this (see the module docstring): the database
    detects it, one request fails, and the data stays consistent."""
    table = PasswordReset.__table__
    await _spend_by_id(ctx, table, select(table.c.id).where(table.c.user_id == user_id, table.c.used_at.is_(None)), now)


async def start_verification(user: User, email: str) -> None:
    """Mail `email` a new verification link for `user`, in the current action.

    The user's own address (a registration, a resend) gets a "register" link; another address (`ChangeEmail`)
    a "change" link. The mail is queued first, then the user's earlier unused links of that purpose are marked
    used (only the newest works) and a new row is written, stamped with the user's session generation. A mail
    that cannot be queued raises before any write. `email` is an address stored in the database, or (a change)
    the new address, stored on the row the link proves."""
    ctx = current_context()
    now = utcnow()
    plaintext, token_hash = new_opaque_token()
    from bast.mail import send  # only apps with the `mail` feature turn verification on (checked at start-up)

    # The mail goes first. Inside an action `send` only queues the message, which is delivered when the action
    # commits, so a rollback after it sends nothing. A mail that cannot be queued then raises before anything is
    # written: the user's earlier link still works, and no row is left for a link nobody received.
    change = email != user.email
    purpose: Purpose = "change" if change else "register"
    subject = "Confirm your new email address" if change else "Confirm your email address"
    await send(email, subject, verification_mail_body(plaintext, change=change))
    await _spend_unused(ctx, user.id, now, purpose=purpose)
    expires_at = now + timedelta(seconds=get_settings().email_verification_ttl)
    row = EmailVerification(
        user_id=user.id,
        email=email,
        purpose=purpose,
        generation=generation_of(user),
        token_hash=token_hash,
        expires_at=expires_at,
    )
    await row.save()


_CHANGED_SUBJECT: Final = "Your email address was changed"
_CHANGED_BODY: Final = (
    "The email address of your account was changed to a new one, and every session of the account was signed "
    "out. This address no longer signs in to it.\n\n"
    "If you did not change it, contact the app's support straight away: a password reset would now go to the "
    "new address, not this one."
)

_CHANGE_REQUESTED_SUBJECT: Final = "Someone asked to change your email address"
_CHANGE_REQUESTED_BODY: Final = (
    "Someone signed in to your account asked to change its email address to a new one. The address changes "
    "only once the link mailed to the new address is opened.\n\n"
    "If it was not you, reset your password now: that cancels the request, and signs the account out "
    "everywhere."
)

_CONFIRMED_BODY: Final = (
    "The email address of your account is now verified, and every session of the account was signed out.\n\n"
    "If you did not create this account, someone else registered it with your address: reset the password "
    "to take it over."
)


class ConfirmEmail(Action):
    """Confirm an email address with the token from a verification mail. Never signs the caller in.

    A registration link (purpose "register") marks the account verified and signs it out of every session,
    then mails the owner a notice (which says to reset the password if they did not create the account); it is
    refused once the account's address is no longer the one it was sent to. A link from `ChangeEmail` (purpose
    "change") voids the account's password reset tokens, signs it out of every session, sets the new address,
    verified, and mails a notice to the old address; an address another account holds by then is refused ("An
    account with this email already exists") and nothing changes. A change link is refused once the account
    has the address already, or was signed out everywhere after the request (a password reset cancels it). An
    unknown, used or expired token, or an account that is gone or disabled, is refused. Served whatever
    `EMAIL_VERIFICATION` is: a link mailed before the app switched verification off still confirms.
    """

    __bast_switch__ = "confirm_email"

    policy = "public"
    requires = ("auth", "mail")
    path = "/auth/email-verification/confirm"

    async def handle(self, ctx: Context, token: Token) -> OkResult:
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
        # Each branch checks the account once its row is locked, and refuses (rolling everything back) if it is
        # gone, disabled, or no longer in the state the link was made for.
        if row.purpose == "register":
            await _confirm_registration(ctx, row, now)
        else:
            await _confirm_change(ctx, row, now)
        return {"ok": True}


async def _confirm_registration(ctx: Context, row: EmailVerification, now: datetime) -> None:
    """Mark the account verified, sign it out everywhere, and mail the owner a notice. `row` is locked and spent."""
    # Revokes the refresh tokens, then locks the user row and moves its session generation on. A refusal below
    # rolls all of it back.
    if not await _sign_out_everywhere(ctx, row.user_id):
        raise _refused()
    user = await locked_user(ctx, row.user_id)
    if user is None or not account_live(user) or row.email != user.email:
        raise _refused()  # gone, disabled, or its address changed meanwhile
    user.email_verified = True
    await user.save()
    await _spend_unused(ctx, user.id, now)
    from bast.mail import send  # only apps with the `mail` feature serve this action

    try:
        await send(user.email, "Your email address is verified", _CONFIRMED_BODY)
    except Exception as error:  # a notice: the address is verified either way
        logger.error("Could not queue the email verified mail: %s", type(error).__name__, extra=logged(error))


async def _confirm_change(ctx: Context, row: EmailVerification, now: datetime) -> None:
    """Move the account to `row.email`, verified: void its password reset tokens, sign it out everywhere, set the
    address, and mail a notice to the old one. `row` is locked and spent. Another account holding the address
    refuses it, with Register's answer, and nothing changes."""
    # Before any lock on the user: a plain read. An account registered with the address after it is refused by
    # the unique constraint on `users.email`, below, with the same answer.
    holder = await email_holder(row.email)  # a soft-deleted account's address is still taken
    if holder is not None and holder.id != row.user_id:
        raise _taken()
    # Before the user's refresh tokens and row: `ResetPassword` locks its reset rows, then the user's refresh
    # tokens and row, so voiding the resets after those locks would always risk a deadlock with it (with several
    # unused reset rows one remains possible; see the module docstring).
    await _void_password_resets(ctx, row.user_id, now)
    if not await _sign_out_everywhere(ctx, row.user_id):
        raise _refused()
    user = await locked_user(ctx, row.user_id)
    if user is None or not account_live(user) or row.email == user.email:
        raise _refused()  # gone, disabled, or already moved to this address
    # The sign-out above moved the generation on by one, under this lock. Any other difference is a sign-out
    # everywhere since the request (a password reset, reuse detection, a confirmed link): it cancelled it.
    if generation_of(user) != row.generation + 1:
        raise _refused()
    old_email = user.email
    user.email = row.email
    user.email_verified = True
    # Only `email` and `email_verified` are unsaved here (the generation was saved by the sign-out), and
    # `email_verified` has no constraint: an IntegrityError from this save is the unique `users.email`, or
    # `ck_users_email_lower` (`refused_address`), told apart where the driver names the constraint.
    taken: DatabaseRefusal | None = None
    try:
        await user.save()
    except InvalidInput as error:
        # `save` turns a unique violation into a generic answer, naming the refusal in `database`.
        if error.database is None or error.database.error != IntegrityError.__name__:
            raise
        taken = error.database
    if taken is not None:  # raised outside the `except`: Register's answers, chained to nothing
        not_an_address = refused_address(taken)
        if not_an_address is not None:
            raise not_an_address
        raise _taken()
    await _spend_unused(ctx, user.id, now)
    from bast.mail import send  # only apps with the `mail` feature serve this action

    try:
        await send(old_email, _CHANGED_SUBJECT, _CHANGED_BODY)
    except Exception as error:  # a notice: the address is changed either way
        logger.error("Could not queue the email changed mail: %s", type(error).__name__, extra=logged(error))


class RequestEmailVerification(Action):
    """Mail a new verification link to an account whose address is not yet verified. Always answers ok.

    The same answer for an address of any shape, an unknown or inactive account, a verified one, and a mail
    that cannot be sent: it must not say which accounts exist. Only an active account whose
    `email_verified` is False is mailed, at its stored address; its earlier unused links stop working. With
    `EMAIL_VERIFICATION` off it sends nothing. As with the password reset, a mailed answer takes longer than
    an unmailed one (documented).
    """

    __bast_switch__ = "request_email_verification"

    policy = "public"
    requires = ("auth", "mail")
    path = "/auth/email-verification/resend"

    async def handle(self, ctx: Context, email: Annotated[str, Field(max_length=320)]) -> OkResult:
        if get_settings().email_verification == "off":
            return {"ok": True}
        try:
            email = _normalise_email(email)
        except ValueError:
            return {"ok": True}
        user = await user_by_email(email)
        if user is None or not account_live(user) or email_verified(user):
            return {"ok": True}
        try:
            async with ctx.session.begin_nested():  # a refused statement undoes this alone, and the answer stays
                await start_verification(user, user.email)  # the stored address, never the typed one
        except Exception as error:  # never told to the caller: it would say the account exists
            # A failure at the statement level (spending the earlier links, or writing the new row) after the
            # mail was queued leaves a link that does not work; the earlier ones still do. Caught all the same, so
            # the answer stays identical; asking for another link recovers.
            logger.error("Could not queue the verification mail: %s", type(error).__name__, extra=logged(error))
        return {"ok": True}


class ChangeEmail(Action):
    """Change the signed-in user's email address: mails a confirmation link to the new address.

    Needs the account's current password. Also mails the current address a notice (never naming the new one)
    that says to reset the password if it was not them: a reset, like any sign-out everywhere, cancels the
    request. The account keeps its old address (and signs in with it) until the link is confirmed with
    `ConfirmEmail`, which sets the new address, verified, signs the account out of every session, and mails a
    notice to the old address. Only a signed-in user can change their address: an API key,
    an agent or a system actor is refused. An address registered to another account answers ok and sends
    nothing. Served whatever `EMAIL_VERIFICATION` is.
    """

    __bast_switch__ = "change_email"

    policy = "authenticated"
    requires = ("auth", "mail")
    path = "/auth/email/change"

    async def handle(self, ctx: Context, password: Password, new_email: Email) -> OkResult:
        user = await _signed_in_user(ctx)
        if not await check_password(ctx, user, password):
            raise InvalidInput("Incorrect password", details={"password": FieldError(code="wrong_password", message="Incorrect password")})
        await check_async_rules(new_email, field="new_email")  # an app's lookups, only for the account's owner
        if new_email == user.email:
            raise InvalidInput("This is already the account's email", details={"new_email": FieldError(code="unchanged", message="Unchanged")})
        if await email_holder(new_email) is not None:  # a soft-deleted account's too
            return {"ok": True}  # confirming would be refused; a signed-in caller learns nothing new from it
        # A mail that cannot be handed over fails the action: the caller asked for it and can try again.
        await start_verification(user, new_email)
        from bast.mail import send  # only apps with the `mail` feature serve this action

        try:
            await send(user.email, _CHANGE_REQUESTED_SUBJECT, _CHANGE_REQUESTED_BODY)
        except Exception as error:  # a notice: the request stands either way
            logger.error(
                "Could not queue the email change requested mail: %s", type(error).__name__, extra=logged(error),
            )  # fmt: skip
        return {"ok": True}


async def _signed_in_user(ctx: Context) -> User:
    """The active user the actor is; PolicyDenied for any other actor."""
    denied = PolicyDenied("Only a signed-in user can change their email")
    user_id = user_id_of(ctx.actor)
    if user_id is None:
        raise denied
    user = await User.find(user_id)
    if user is None or not account_live(user):
        raise denied
    return user


__all__ = [
    "BAD_VERIFICATION",
    "ChangeEmail",
    "ConfirmEmail",
    "RequestEmailVerification",
    "start_verification",
    "verification_mail_body",
]
