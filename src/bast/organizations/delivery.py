"""Delivering an invitation (design 17tnw2buww3, 3.4): mint its token, build its mail through the served
`InviteMember`'s delivery hooks, hand the mail over, and record the delivery; and the receipt that records the mail's
fate.

`deliver` is sealed: a module function, so an override cannot shadow it. It runs in the caller's transaction
(`InviteMember`, `ResendInvitation`, the internal `deliver_invitation` of a release), with the organization and the
invitation already locked by the caller, in that order, and takes no savepoint: a refusal rolls back the whole
action. Each delivery mints a new token (the old link stops working) and counts it in `deliveries`; its mail's
receipt carries that count, so the receipt of an older delivery changes nothing.
"""

import re
from collections.abc import Iterator
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Final, cast

from sqlalchemy import CursorResult, update

from bast._context import Context
from bast.auth.tokens import new_opaque_token
from bast.errors import Busy, FieldError, InvalidInput
from bast.mail.receipts import Receipt
from bast.organizations.models import DeliveryStatus, Invitation, Organization
from bast.settings import get_settings

if TYPE_CHECKING:
    from bast.organizations.actions import InviteMember

RECEIPT_KIND: Final = "invitation"


class Credentials:
    """The secrets one delivery of an invitation hands its mail: Bast's `token` (minted for this delivery,
    read-only) and the app's own (`add` in the `credentials` hook, `get` in `message`). Never stored, returned,
    audited or logged by Bast: its `repr` and `str` show the names alone."""

    __slots__ = ("_secrets", "_token")

    def __init__(self, token: str) -> None:
        self._token = token
        self._secrets: dict[str, str] = {}

    @property
    def token(self) -> str:
        """The invitation's token for this delivery: the one `AcceptInvitation` takes."""
        return self._token

    def add(self, name: str, value: str) -> None:
        """Add the app's secret `name` (ValueError for an empty name, `token`, or a name already added)."""
        if not name or name == "token" or name in self._secrets:
            raise ValueError(f"Credentials: {name!r} cannot be added (empty, 'token', or added already)")
        self._secrets[name] = value

    def get(self, name: str) -> str:
        """The app's secret `name` (KeyError when none was added)."""
        return self._secrets[name]

    def names(self) -> Iterator[str]:
        """The names of the secrets held: `token`, then the app's, in the order added."""
        yield "token"
        yield from self._secrets

    def __repr__(self) -> str:
        return f"Credentials({', '.join(self.names())})"

    __str__ = __repr__


class InvitationMail:
    """The mail of one delivery, as the `message` hook builds it. Bast sends it to the invitation's address only."""

    __slots__ = ("html", "subject", "text")

    def __init__(self, subject: str, text: str, html: str | None = None) -> None:
        self.subject = subject
        self.text = text
        self.html = html

    def __repr__(self) -> str:  # the text holds the token
        return f"InvitationMail(subject={self.subject!r})"


_SNAKE_CASE: Final = re.compile(r"[a-z][a-z0-9_]*")


class DeliveryRefused(InvalidInput):
    """Raised by the `before_delivery` hook: this invitation is not delivered now, for `reason` (a short snake_case
    code of the app's, at most 64 characters: `daily_cap`, say; it is also the code of the refusal's `email` entry).
    In `InviteMember` and `ResendInvitation` it refuses the action (nothing is saved); in a release the invitation
    stays held with `delivery_failure` set to `reason`, and the next release tries again.
    Raise it before the hook writes anything: Bast takes no savepoint, so in a release what the hook wrote first
    is committed with the failure. Raised by a later delivery hook (`credentials`, `message`, `delivered`), it is an
    ordinary refusal: the delivery rolls back, in a release too, and the invitation stays as it was."""

    def __init__(self, reason: str, message: str = "The invitation could not be delivered now") -> None:
        if len(reason) > 64 or not _SNAKE_CASE.fullmatch(reason):
            raise ValueError("DeliveryRefused needs a snake_case reason of 1 to 64 characters, such as daily_cap")
        super().__init__(message, details={"email": FieldError(code=reason, message=message)})
        self.reason: str = reason


def now() -> datetime:
    from bast.auth.actions import utcnow

    return utcnow()


def lifetime() -> timedelta:
    return timedelta(seconds=get_settings().invitation_lifetime)


def lifetime_words() -> str:
    """The lifetime as the default mail says it: "7 days", "1 hour", "36 hours"."""
    seconds = get_settings().invitation_lifetime
    days, hours = seconds // 86_400, seconds // 3600
    if seconds % 86_400 == 0:
        return f"{days} day{'s' if days != 1 else ''}"
    if seconds % 3600 == 0:
        return f"{hours} hour{'s' if hours != 1 else ''}"
    minutes = seconds // 60
    return f"{minutes} minutes"


def closed(invitation: Invitation) -> bool:
    """Accepted or cancelled: never delivered again."""
    return invitation.accepted_at is not None or invitation.cancelled_at is not None


def served_invite_member() -> "type[InviteMember]":
    """The `InviteMember` this process serves: an app's override when one is registered, else Bast's."""
    from bast.actions import registry
    from bast.organizations.actions import InviteMember

    spec = registry.get("invite_member")
    if spec is not None and issubclass(spec.action_cls, InviteMember):
        return spec.action_cls
    return InviteMember


async def deliver(ctx: Context, action: "InviteMember", invitation: Invitation, organization: Organization) -> None:
    """Deliver `invitation` now, in the caller's transaction: `before_delivery`; a new token; `credentials`;
    `message`; the mail handed over with its receipt; the delivery recorded (`queued`, `last_delivered_at`, the
    expiry when it starts at the hand-over); `delivered`. The caller has locked the organization, then the
    invitation, and checked it is open and its role is one to deliver. A refusal anywhere rolls the caller back."""
    if closed(invitation):
        raise InvalidInput("This invitation is accepted or cancelled", details={"invitation_id": FieldError(code="not_open", message="Accepted or cancelled")})
    await action.before_delivery(ctx, invitation)
    from bast.organizations.mail_cap import charge  # it imports `DeliveryRefused` from here

    await charge(invitation.organization_id, invitation.email)  # counted once the app let it go; never refunded
    try:
        await _deliver_after_check(ctx, action, invitation, organization)
    except DeliveryRefused as refused:  # only `before_delivery`'s keeps a release's invitation held
        raise InvalidInput(str(refused), details=refused.details) from None


async def _deliver_after_check(
    ctx: Context, action: "InviteMember", invitation: Invitation, organization: Organization
) -> None:
    # The row lock keeps an edit, a cancel and an accept out; SQLite has none, and this write is where they are seen.
    table = Invitation.__table__
    unchanged = (table.c.role == invitation.role, table.c.accepted_at.is_(None), table.c.cancelled_at.is_(None))
    found = await ctx.session.execute(update(table).where(table.c.id == invitation.id, *unchanged).values(role=invitation.role))
    if cast(CursorResult[Any], found).rowcount != 1:
        raise Busy("The invitation changed while being sent; try again")
    plaintext, token_hash = new_opaque_token()
    invitation.token_hash = token_hash
    invitation.deliveries = (invitation.deliveries or 0) + 1
    credentials = Credentials(plaintext)
    await action.credentials(ctx, invitation, credentials)
    mail = await action.message(ctx, invitation, organization, credentials)
    if not isinstance(mail, InvitationMail):  # pyright: ignore[reportUnnecessaryIsInstance]
        raise TypeError(f"{type(action).__name__}.message must return an InvitationMail")
    delivered_at = now()
    invitation.delivery_status = DeliveryStatus.QUEUED
    invitation.delivery_failure = None
    invitation.last_delivered_at = delivered_at
    invitation.sent_at = None
    invitation.expires_at = delivered_at + lifetime() if get_settings().invitation_expiry_starts == "queued" else None
    await invitation.save()
    from bast.mail import send  # only apps with the `mail` feature serve the invitation actions

    await send(
        invitation.email,
        mail.subject,
        mail.text,
        html=mail.html,
        receipt=Receipt(RECEIPT_KIND, invitation.id, invitation.deliveries),
    )
    await action.delivered(ctx, invitation)


def default_mail(invitation: Invitation, organization: Organization, credentials: Credentials) -> InvitationMail:
    """Bast's own invitation mail: text, with the token."""
    text = (
        f"You have been invited to join {organization.name} as {invitation.role}. To accept, use this invitation\n"
        f"token: {credentials.token}\n\nIt expires in {lifetime_words()}."
    )
    return InvitationMail(f"You are invited to join {organization.name}", text)
