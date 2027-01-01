"""The `organizations` feature's built-in actions: inviting, accepting invitations, listing, suspending, reinstating
and removing members.

Like the account flows of `bast.auth.actions` they are ordinary actions (validation, policy, audit
with secrets redacted, events). Invitation tokens appear only in mail; the database stores their
sha256 hashes.
"""

from dataclasses import dataclass, field
from datetime import datetime, timedelta
import math
from typing import TYPE_CHECKING, Any, ClassVar, Final, TypeGuard, cast

from pydantic import ValidationError
from sqlalchemy import ColumnElement, CursorResult, case, delete, false, func, or_, select, true, update

from bast._context import Actor, Context, child_context, system
from bast.actions import Action, ExtraInput, extra_of, override_of
from bast.auth.actions import (
    GRANT_POLICY,
    KeyId,
    REVOKE_BATCH,
    Email,
    Name,
    Password,
    Role,
    Token,
    UserId,
    check_grantable,
    email_holder,
    hash_new_password,
    locked_lookup,
    locked_user,
    require_organization,
    role_name,
    user_id_of,
    utcnow,
    verify_password_async,
)
from bast.auth import lockout
from bast.auth.models import User, account_live
from bast.auth.email_policy import check_async_rules
from bast.auth.password_policy import check_new_password
from bast.auth.results import OkResult
from bast.auth.tokens import hash_token, new_opaque_token
from bast.database.dialect import for_update
from bast.database.refusal import name_refusal
from bast.database.session import end_unwritten_transaction
from bast.errors import Busy, ConfigurationError, FieldError, InvalidInput, NotFound, PolicyDenied
from bast.hooks import get_hooks
from bast.policies import check as check_policy
from bast.policies import register_builtin as register_policy
from bast.models.base import Model
from bast.models.ids import key_of, model_ref, shown_column, shown_id, shown_key, shown_keys, shown_value
from bast.models.on_delete import delete_actions
from bast.mail.receipts import Receipt, register_receipt
from bast.organizations.delivery import (
    RECEIPT_KIND,
    Credentials,
    DeliveryRefused,
    InvitationMail,
    default_mail,
    deliver,
    lifetime,
    served_invite_member,
)
from bast.organizations.models import (
    ONE_OWNER_INDEX,
    DeliveryStatus,
    Invitation,
    Membership,
    MembershipStatus,
    Organization,
    check_owner_free,
    owner_taken_answer,
)
from bast.organizations.results import (
    AcceptInvitationResult,
    DeliverInvitationResult,
    EditInvitationResult,
    InvitationOut,
    InviteMemberResult,
    MemberOut,
    MemberStatusResult,
    RemoveMemberResult,
    ResendInvitationResult,
)
from bast.settings import get_settings

INVITATION_TTL: Final = timedelta(days=7)
"""Deprecated: the default of the `INVITATION_LIFETIME` setting, which is what Bast reads. Kept for imports."""


@dataclass(frozen=True)
class InvitationDraft:
    """The invitation `InviteMember` is about to save, as its `check` hook sees it: also one about to be resent, or
    edited (`role` is then the role it is to have)."""

    organization_id: int
    email: str
    role: str
    invited_by_id: int | None
    """The calling user's id; None for an API key, an agent or the system."""
    invitation_id: int | None = None
    """On a resend or an edit, the id of the invitation it is about (it already exists: a seat count leaves it out);
    None on a new invitation."""


class InviteMember(Action):
    """Invite someone by email to join the current organization with a role, and mail them a link.

    Refused for an address that is already a member here, or that has an open invitation here (unaccepted,
    uncancelled, and held or unexpired). The invitation lasts `INVITATION_LIFETIME` (seven days) from when its mail
    is handed over, or from when it is sent (`INVITATION_EXPIRY_STARTS=sent`; `expires_at` is null until then).
    Its mail's fate is recorded in `delivery_status` (`ListInvitations`).

    An app's override (`override=True`) adds its checks and rows (`check`, `created`), may hold the mail back
    until it calls `release_invitations` (`hold`), and shapes each delivery (`before_delivery`, `credentials`,
    `message`, `delivered`; these also run for `ResendInvitation` and a release)."""

    __bast_switch__ = "invite_member"
    __bast_hooks__: ClassVar[tuple[str, ...]] = (
        "check", "created", "hold", "before_delivery", "credentials", "message", "delivered",
    )  # fmt: skip
    policy = "members.invite"
    requires = ("auth", "organizations", "mail")
    path = "/auth/invitations"

    async def check(self, ctx: Context, draft: InvitationDraft, extra: ExtraInput) -> None:
        """Hook: after Bast's checks, before the invitation is saved, with the organization row locked. Raise a
        refusal (`InvalidInput`, `PolicyDenied`, `NotFound`, `Busy`) to refuse the invitation; nothing is saved.

        It runs on a resend and an edit too: `draft.invitation_id` is then the invitation, so leave it out of a count,
        and `extra` holds only defaults."""

    async def created(self, ctx: Context, invitation: Invitation, extra: ExtraInput) -> None:
        """Hook: after the invitation is saved, before its mail, in the same transaction (write the app's own rows
        for it here). A refusal rolls everything back, and no mail goes out."""

    async def hold(self, ctx: Context, invitation: Invitation) -> bool:
        """Hook: after `created`, with the organization locked. True keeps the mail back: the invitation stays
        `held`, with no expiry and no usable token, until `release_invitations` delivers it. Must return a bool.

        An edit that gives an invitation already mailed another role asks it too: True refuses the edit."""
        return False

    async def before_delivery(self, ctx: Context, invitation: Invitation) -> None:
        """Delivery hook: before a token is minted, with the organization and the invitation locked (in an
        invitation, a resend and a release). Raise `DeliveryRefused(reason)` to deliver nothing now (before writing
        anything), or another refusal to refuse the action."""

    async def credentials(self, ctx: Context, invitation: Invitation, credentials: Credentials) -> None:
        """Delivery hook: `credentials.add(name, value)` the app's own secrets for this mail, next to the token Bast
        minted. Never store, return or log a plaintext: a hash in a hidden field, at most."""

    async def message(
        self, ctx: Context, invitation: Invitation, organization: Organization, credentials: Credentials
    ) -> InvitationMail:
        """Delivery hook: the mail of this delivery (subject, text, optional HTML), from the organization and the
        credentials (`credentials.token` is what `AcceptInvitation` takes). Bast sends it to the invitation's
        address only. By default, Bast's text mail with the token."""
        return default_mail(invitation, organization, credentials)

    async def delivered(self, ctx: Context, invitation: Invitation) -> None:
        """Delivery hook: after the delivery is recorded (`queued`) and its mail handed over, in the same
        transaction. A refusal rolls everything back, the mail included."""

    async def handle(self, ctx: Context, email: Email, role: Role) -> InviteMemberResult:
        organization_id = require_organization(ctx)
        await check_grantable(ctx, role)
        if role == "owner":  # with ORGANIZATION_OWNERS=one, such an invitation could never be accepted
            await check_owner_free(organization_id)
        # The address policy's async rules (none by default) before the lock: an app's lookup never holds it.
        await check_async_rules(email)
        # The hooks run only for an app's override (`override=True`); the built-in itself runs none.
        hooked = override_of(type(self)) is not None
        extra = extra_of(self)
        # Organization first (then the invitation): two invitations to one address queue here, so only one is open;
        # an app's seat count, say, is read and written under it.
        organization = await _locked_organization(ctx, organization_id)
        await _check_invitable(ctx, organization_id, email)
        if hooked:
            draft = InvitationDraft(
                organization_id=organization_id, email=email, role=role, invited_by_id=user_id_of(ctx.actor)
            )
            await self.check(ctx, draft, extra)
        invitation = Invitation(
            organization_id=organization_id,
            email=email,
            role=role,
            # A token never sent: the column is unique and NOT NULL. Each delivery mints the one it mails.
            token_hash=new_opaque_token()[1],
            expires_at=None,
            delivery_status=DeliveryStatus.HELD,
            # None for an API key, agent or system caller: only the email match cancels it.
            invited_by_id=user_id_of(ctx.actor),
        )
        await invitation.save()
        if hooked:
            await self.created(ctx, invitation, extra)
        if not (hooked and _held(await self.hold(ctx, invitation))):
            await deliver(ctx, self, invitation, organization)
        return {
            "id": shown_id(invitation),
            "email": email,
            "role": role,
            "expires_at": None if invitation.expires_at is None else invitation.expires_at.isoformat(),
        }


async def _invitation_receipt(ctx: Context, receipt: Receipt, sent: bool) -> None:
    """The `invitation` mail receipt (`bast.organizations.delivery`): record the fate of the invitation's mail, only
    for the delivery the mail was (`deliveries`), and only while the invitation is open and still `queued`: a resend,
    a cancel or an accept since then wins. A "sent" receipt starts the expiry under `INVITATION_EXPIRY_STARTS=sent`."""
    table = Invitation.__table__
    values: dict[str, Any]
    if sent:
        at = utcnow()
        values = {"delivery_status": DeliveryStatus.SENT, "sent_at": at}
        if get_settings().invitation_expiry_starts == "sent":
            values["expires_at"] = at + lifetime()
    else:
        values = {"delivery_status": DeliveryStatus.FAILED, "delivery_failure": "mail"}
    await ctx.session.execute(
        update(table)
        .where(
            table.c.id == receipt.record_id,
            table.c.deliveries == receipt.attempt,
            table.c.accepted_at.is_(None),
            table.c.cancelled_at.is_(None),
            table.c.delivery_status == DeliveryStatus.QUEUED,
        )
        .values(**values)
    )


register_receipt(RECEIPT_KIND, _invitation_receipt)


def _held(answer: object) -> bool:
    if answer is True or answer is False:
        return answer
    raise TypeError("InviteMember.hold must return True or False")


async def _check_invitable(ctx: Context, organization_id: int, email: str, *, besides: int | None = None) -> None:
    """InvalidInput on `email` when the address is already a member of the organization (a live membership of a
    live account, whatever its status), or has an open invitation there (unaccepted, uncancelled, and held, not
    yet given an expiry, or unexpired), other than the invitation `besides` (the one a resend revives). Read under
    the organization lock, so two invitations cannot both pass."""
    memberships, users, invitations = Membership.__table__, User.__table__, Invitation.__table__
    member = await ctx.session.execute(
        select(memberships.c.id)
        .join(users, users.c.id == memberships.c.user_id)
        .where(
            memberships.c.organization_id == organization_id,
            memberships.c.is_deleted == false(),
            users.c.email == email,
            users.c.is_deleted == false(),
        )
        .limit(1)
    )
    if member.first() is not None:
        raise InvalidInput(
            "This address is already a member of the organization",
            details={"email": FieldError(code="already_member", message="This address is already a member of the organization")},
        )
    open_invitation = await ctx.session.execute(
        select(invitations.c.id)
        .where(
            invitations.c.organization_id == organization_id,
            invitations.c.email == email,
            invitations.c.accepted_at.is_(None),
            invitations.c.cancelled_at.is_(None),
            or_(
                invitations.c.delivery_status == DeliveryStatus.HELD,
                invitations.c.expires_at.is_(None),
                invitations.c.expires_at > utcnow(),
            ),
            *(() if besides is None else (invitations.c.id != besides,)),
        )
        .limit(1)
    )
    if open_invitation.first() is not None:
        raise InvalidInput(
            "An invitation to this address is already open",
            details={"email": FieldError(code="invitation_open", message="An invitation to this address is already open")},
        )


def _invalid_invitation() -> InvalidInput:
    """The one refusal for a token that opens nothing, whatever the reason."""
    return InvalidInput("Invalid or expired invitation", details={"token": FieldError(code="invalid_or_expired", message="Invalid or expired")})


def _proof_required() -> InvalidInput:
    return InvalidInput(
        "This invitation is for an existing account: sign in as that account, or send its password",
        details={"password": FieldError(code="proof_required", message="Sign in as the invited account, or send its password")},
    )


def _wrong_password() -> InvalidInput:
    return InvalidInput("Incorrect password", details={"password": FieldError(code="wrong_password", message="Incorrect password")})


@dataclass(frozen=True)
class _Proof:
    """How the caller proved control of an account, before accept locked anything (`_proven`): plain values, for
    `_locked_account` to check again under the locks."""

    user_id: int
    password_hash: str | None = field(repr=False)
    """The hash the password was verified against; None when the proof is being signed in as the account."""
    lockout_keys: tuple[str, ...] = ()


async def _proven(ctx: Context, user: User, password: str | None) -> _Proof:
    """The caller's proof of control of `user`; InvalidInput on `password` without one. It locks nothing: verifying
    a password is slow, and nobody may wait for it.

    Signed in as the account is proof; only a user actor is a session (an API key, an agent or the system is
    no one's sign-in), and being signed in as another account is not. Otherwise the account's password is."""
    if user_id_of(ctx.actor) == user.id:
        return _Proof(user.id, password_hash=None)
    if password is None:
        raise _proof_required()
    user_id, verified_hash = user.id, user.password_hash
    keys = await lockout.counted(ctx, user.email)  # counted as a sign-in is (`LOGIN_LOCKOUT_ATTEMPTS`)
    if not await verify_password_async(password, verified_hash):
        raise _wrong_password()
    return _Proof(user_id, verified_hash, keys)


async def _locked_account(ctx: Context, proof: _Proof, email: str) -> User:
    """The account `proof` is for, locked until the action ends, if the proof still holds: the account is live and
    has the invited address, and for a password still the hash it was verified against (as in Login: a password
    reset committed during the slow verification means the password proves nothing). Refused as missing or wrong
    proof otherwise. The caller has locked the organization and the invitation: the user is locked after them."""
    user = await locked_user(ctx, proof.user_id)
    live = user is not None and account_live(user) and user.email == email
    if proof.password_hash is None:
        if user is None or not live:
            raise _proof_required()
        return user
    if user is None or not live or user.password_hash != proof.password_hash:
        raise _wrong_password()
    lockout.forget(ctx, proof.lockout_keys)
    return user


async def _spend(ctx: Context, invitation: Invitation, now: datetime) -> None:
    """Mark `invitation` accepted, only if it still is not: before anything else is written.

    The row lock makes a concurrent accept wait and then read the invitation as accepted; this guard covers
    databases without row locks (SQLite), where the loser is refused here and writes nothing (as ConfirmEmail
    spends its link). It re-asserts the token presented (a resend replaces it), the role (an edit replaces it), the
    cancel and the expiry as well, so a resend, an edit or a cancel that committed between accept's read and this write
    wins there too."""
    table = Invitation.__table__
    spent = await ctx.session.execute(
        update(table)
        .where(
            table.c.id == invitation.id,
            table.c.token_hash == invitation.token_hash,
            table.c.role == invitation.role,
            table.c.accepted_at.is_(None),
            table.c.cancelled_at.is_(None),
            table.c.expires_at > now,
        )
        .values(accepted_at=now)
    )
    if cast(CursorResult[Any], spent).rowcount != 1:
        raise _invalid_invitation()


def _acceptable(invitation: Invitation | None, now: datetime) -> TypeGuard[Invitation]:
    """Whether `invitation` may be accepted at `now`: found, not accepted, not cancelled, delivered (not held) and
    unexpired. An invitation with no expiry (held, or awaiting its "sent" receipt) is not."""
    return (
        invitation is not None
        and invitation.accepted_at is None
        and invitation.cancelled_at is None
        and invitation.delivery_status != DeliveryStatus.HELD
        and invitation.expires_at is not None
        and invitation.expires_at > now
    )


async def _open_invitation(ctx: Context, token_hash: str) -> Invitation:
    """The invitation this token opens, read without a lock; the one "Invalid or expired" refusal otherwise.

    The organization is read in the same statement (an invitation into a soft-deleted one is refused as an invalid
    one), so an unknown token and every kind of closed invitation cost the same single read and wait for no lock:
    neither the answer nor its timing tells a stranger that an invitation exists."""
    table, organizations = Invitation.__table__, Organization.__table__
    statement = (
        select(Invitation, organizations.c.is_deleted)
        .join(organizations, organizations.c.id == table.c.organization_id)
        .where(table.c.token_hash == token_hash)
    )
    found = (await ctx.session.execute(statement)).first()
    if found is None or found[1] or not _acceptable(found[0], utcnow()):
        raise _invalid_invitation()
    return found[0]


async def _locked_open_invitation(ctx: Context, organization_id: int, invitation_id: int, token_hash: str) -> Invitation:
    """The invitation again, current and locked until the action ends, its organization locked first: the order of
    every flow that locks both. Whatever closed it since `_open_invitation` (a resend, a cancel, another accept, its
    expiry, the organization deleted) is refused as it would have been there."""
    try:
        organization = await _locked_organization(ctx, organization_id)
    except NotFound:
        raise _invalid_invitation() from None
    found = await ctx.session.execute(locked_lookup(Invitation, invitation_id, token_hash))
    invitation = found.scalars().first()
    if organization.is_deleted or not _acceptable(invitation, utcnow()):
        raise _invalid_invitation()
    return invitation


async def add_member(user_id: int, organization_id: int, role: str) -> tuple[Membership, bool]:
    """Make the user a member of the organization with `role`: `(membership, added)`. The way to add a member from
    app code (accepting an invitation and `panther users:grant --organization` use it too); run it in a context.

    - No membership: a new one with `role`, `active`, and `added` True.
    - A removed one (soft-deleted, `remove_member` under `DELETE_MODE=soft`): the same row comes back, with its id
      and public id, set as a fresh add sets it: `role`, `active` (a suspension before the removal does not come
      back) and joined now (`created_at`, set by the restore itself, so a personal MCP token minted under the old
      membership stays cut off, `mcp.tokens`), and `added` True. The old role, status and join date are
      overwritten: the `member.removed` event carries the removed role; nothing else keeps them. One row per user
      and organization: the unique key refuses a second, and a plain new `Membership(...).save()` over any
      existing row is refused (`Membership.save`).
    - A live one, whatever its status: unchanged, and `added` is False (the caller decides what a live member's
      re-add does).

    It checks nothing: not the actor, not the role (any string, `owner` included), not whether the organization or
    the user is live; only, with `ORGANIZATION_OWNERS=one`, that an `owner` is not a second one (`owner_taken`). The calling action authorises and validates; a membership in a soft-deleted organization, or
    of a soft-deleted user, gives no access while it stays deleted."""
    existing = await Membership.with_deleted().where(user_id=user_id, organization_id=organization_id).first()
    if existing is None:
        membership = Membership(user_id=user_id, organization_id=organization_id, role=role)
        await membership.save()
        return membership, True
    if not existing.is_deleted:
        return existing, False
    if role == "owner":  # a restore does not go through `Membership.save`
        await check_owner_free(organization_id, besides=existing.id)
    existing.role = role
    existing.status = MembershipStatus.ACTIVE
    await existing.restore()  # sets `created_at` to now (`Membership._bast_restored`)
    return existing, True


async def _live_member(user: User, invitation: Invitation) -> bool:
    """Whether `user` already has a live (not soft-deleted) membership in the invitation's organization."""
    if cast("int | None", user.id) is None:  # an account this accept creates (unsaved: no id yet)
        return False
    return await Membership.where(user_id=user.id, organization_id=invitation.organization_id).first() is not None


class AcceptInvitation(Action):
    """Accept an invitation: joins its organization, creating the account (password and name needed) if there is none.

    If an account already has the invited address, the caller must prove control of it: be signed in as that
    account, or send its password. The token proves only the mailbox, and whoever registered the address first
    (or owned the mailbox before) need not be the person invited. A refusal writes nothing and leaves the
    invitation unspent. An account it creates is stored with its email verified; an existing account's
    verification is unchanged."""

    __bast_switch__ = "accept_invitation"
    __bast_hooks__: ClassVar[tuple[str, ...]] = ("check", "new_account", "accepted")
    policy = "public"
    requires = ("auth", "organizations", "mail")
    path = "/auth/invitations/accept"

    async def check(self, ctx: Context, invitation: Invitation, user: User, extra: ExtraInput) -> None:
        """Hook: once Bast found the invitation live and the caller proved the account, before the invitation is
        spent. `user` is the existing account, or the one Bast is about to create (unsaved: `user.id` is None). It
        runs in no organization: read the invitation's own rows with `invitation_rows`. A refusal leaves the
        invitation unspent and writes nothing."""

    async def new_account(self, ctx: Context, invitation: Invitation, user: User, extra: ExtraInput) -> None:
        """Hook: only when Bast creates the account: `user` is unsaved, so set its extension fields here."""

    async def accepted(
        self, scoped: Context | None, invitation: Invitation, user: User, membership: Membership, extra: ExtraInput
    ) -> None:
        """Hook: after the invitation is spent and the account and the membership are written. `scoped` is a context
        in the invitation's organization, acting as `user` with the membership's role, sharing the action's
        transaction: write the app's tenant rows through it. None when the membership is not active (write no
        tenant rows then). A refusal rolls everything back."""

    async def handle(
        self, ctx: Context, token: Token, password: Password | None = None, name: Name | None = None
    ) -> AcceptInvitationResult:
        # `password` is the account's password: set for an account this creates (the password policy applies only
        # then), checked for an existing one (which may predate the minimum).
        #
        # First, with no lock held: the token, the account and all password work, which is slow by design.
        token_hash = hash_token(token)
        opened = await _open_invitation(ctx, token_hash)
        invitation_id, organization_id, email = opened.id, opened.organization_id, opened.email
        # A soft-deleted account's too: its address is still its own, and it is refused as an inactive one is.
        holder = await email_holder(email)
        if holder is not None and not account_live(holder):
            raise InvalidInput("This account is disabled", details={"token": FieldError(code="account_disabled", message="Account disabled")})
        proof: _Proof | None = None
        new_hash = ""
        if holder is not None:
            proof = await _proven(ctx, holder, password)
        else:
            if password is None or name is None:
                given = (("password", password), ("name", name))
                missing: dict[str, FieldError] = {field: FieldError(code="missing", message="Required to create the account") for field, value in given if value is None}
                raise InvalidInput("A password and a name are needed to create the account", details=missing)
            await check_new_password(password, User(email=email, name=name))
            new_hash = await hash_new_password(password)
        # Then the locks, the organization first, and under them everything read above checked again: in a new
        # transaction, or on MySQL and MariaDB the plain reads below would not see what the wait was for.
        await end_unwritten_transaction(ctx)
        invitation = await _locked_open_invitation(ctx, organization_id, invitation_id, token_hash)
        if proof is not None:
            user = await _locked_account(ctx, proof, invitation.email)
        elif await email_holder(invitation.email) is not None:
            raise _proof_required()  # registered meanwhile, by someone who need not be the person invited
        else:
            # The invitation was mailed to this address and its token presented: the address is proven, and the
            # account is made with it (saved once the invitation is spent).
            user = User(email=invitation.email, password_hash=new_hash, name=name, email_verified=True)
        created = proof is None
        # The hooks run only for an app's override (`override=True`); the built-in itself runs none.
        hooked = override_of(type(self)) is not None
        extra = extra_of(self)
        if hooked:
            await self.check(ctx, invitation, user, extra)
            if created:
                await self.new_account(ctx, invitation, user, extra)
        if invitation.role == "owner" and not await _live_member(user, invitation):
            # One made before ORGANIZATION_OWNERS=one: refused, and it stays open. A live member keeps their
            # membership as it is (`add_member`), so their accept can make no second owner.
            await check_owner_free(invitation.organization_id, field="token")
        # Spent before anything else is written: a concurrent accept that lost is refused here.
        await _spend(ctx, invitation, utcnow())
        if created:
            await user.save()
        membership, _ = await add_member(user.id, organization_id, invitation.role)
        if hooked:
            await _run_accepted(self, ctx, invitation, user, membership, extra)
        return {"ok": True, "organization_id": await shown_key(Organization, organization_id)}


if TYPE_CHECKING:
    InvitationId = Any
else:
    InvitationId = model_ref("Invitation", key=KeyId)
"""An invitation's id as a client sends it: its primary key, or its public id with public ids on."""

_NOT_FOUND: Final = "Invitation not found"


async def _locked_invitation(ctx: Context, organization_id: int, invitation_id: Any) -> Invitation:
    """The invitation `invitation_id` names in this organization, locked until the action ends; "Invitation not
    found" for an unknown id and another organization's alike.

    Read first without a lock, with the organization (another organization's row is never locked: on InnoDB a
    locking read filtered by organization would lock it anyway), then locked by primary key, the organization still
    in the statement. The caller has locked the organization first (the order of design 17tnw2buww3, 3.2)."""
    return await _locked_invitation_by_key(ctx, organization_id, await key_of(Invitation, invitation_id))


async def _locked_invitation_by_key(ctx: Context, organization_id: int, key: int | None) -> Invitation:
    """`_locked_invitation` for a primary key (None: none named)."""
    table = Invitation.__table__
    scope = (table.c.id == key, table.c.organization_id == organization_id)
    if key is None or (await ctx.session.execute(select(table.c.id).where(*scope))).first() is None:
        raise NotFound(_NOT_FOUND)
    statement = for_update(select(Invitation).where(*scope), table).execution_options(populate_existing=True)
    found = (await ctx.session.execute(statement)).scalars().first()
    if found is None:
        raise NotFound(_NOT_FOUND)
    return found


def _default_extra(inviter: InviteMember) -> ExtraInput:
    """The `extra` a resend or an edit gives the override's `check`: its `Extra` with every field at its default, or an
    empty `ExtraInput` when it declares none or one with a field that has no default (neither takes its input)."""
    declared: object = getattr(type(inviter), "Extra", None)
    if isinstance(declared, type) and issubclass(declared, ExtraInput):
        try:
            return declared()
        except ValidationError:
            pass
    return ExtraInput()


async def _check_as_invite(ctx: Context, inviter: InviteMember, invitation: Invitation, role: str) -> None:
    """The app's own rules on inviting (a role ceiling, a seat count: the served override's `check`), asked again about
    `invitation` with `role`, the caller as the inviter. The built-in has none."""
    if override_of(type(inviter)) is None:
        return
    draft = InvitationDraft(
        organization_id=invitation.organization_id, email=invitation.email, role=role,
        invited_by_id=user_id_of(ctx.actor), invitation_id=invitation.id,
    )  # fmt: skip
    await inviter.check(ctx, draft, _default_extra(inviter))


async def _still_held(inviter: InviteMember, ctx: Context, invitation: Invitation) -> bool:
    """Whether the served `InviteMember`'s `hold` still keeps `invitation` back: only an override has the hook."""
    return override_of(type(inviter)) is not None and _held(await inviter.hold(ctx, invitation))


async def _claim_delivery(ctx: Context, invitation: Invitation) -> None:
    """`Busy` unless `invitation` is still open with the role that was read and checked, just before it is delivered.
    The row lock keeps an edit, an accept and a cancel out; SQLite has none, and there this write takes its one lock."""
    table = Invitation.__table__
    unchanged = (table.c.role == invitation.role, table.c.accepted_at.is_(None), table.c.cancelled_at.is_(None))
    claimed = await ctx.session.execute(
        update(table).where(table.c.id == invitation.id, *unchanged).values(role=invitation.role)
    )
    if cast(CursorResult[Any], claimed).rowcount != 1:
        raise Busy("The invitation changed while being sent; try again")


def _refuse_closed(invitation: Invitation) -> None:
    if invitation.accepted_at is not None:
        raise InvalidInput("This invitation has been accepted", details={"invitation_id": FieldError(code="already_accepted", message="Already accepted")})
    if invitation.cancelled_at is not None:
        raise InvalidInput("This invitation has been cancelled", details={"invitation_id": FieldError(code="cancelled", message="Cancelled")})


class ResendInvitation(Action):
    """Deliver an invitation of the current organization again: a new token (the old link stops working), a new
    expiry, and the delivery hooks of the served `InviteMember` (an app's override's). An expired one gets a new
    expiry. Refused, as `InviteMember` would refuse it now: for a role the caller may not grant (`PolicyDenied`), and
    for an address that has become a member or has another open invitation (an expired one revived next to a newer
    one), and by the override's `check` (its role ceiling or seat count), with the caller as the inviter. Refused for an accepted or cancelled invitation, for a held one while the override's `hold` still answers
    True (`release_invitations` delivers it), and within `INVITATION_RESEND_COOLDOWN` (60 s) of its last delivery
    (`Busy`, with the seconds left)."""

    __bast_switch__ = "resend_invitation"
    policy = "members.invite"
    requires = ("auth", "organizations", "mail")
    path = "/auth/invitations/resend"

    async def handle(self, ctx: Context, invitation_id: InvitationId) -> ResendInvitationResult:
        organization_id = require_organization(ctx)
        organization = await _locked_organization(ctx, organization_id)
        invitation = await _locked_invitation(ctx, organization_id, invitation_id)
        _refuse_closed(invitation)
        await check_grantable(ctx, invitation.role)
        if invitation.role == "owner":  # with ORGANIZATION_OWNERS=one, it could not be accepted
            await check_owner_free(organization_id)
        await _check_invitable(ctx, organization_id, invitation.email, besides=invitation.id)
        inviter = served_invite_member()()
        await _check_as_invite(ctx, inviter, invitation, invitation.role)
        if invitation.delivery_status == DeliveryStatus.HELD and await _still_held(inviter, ctx, invitation):
            raise InvalidInput(
                "This invitation is held until the app releases it", details={"invitation_id": FieldError(code="held", message="Held")}
            )
        cooldown = get_settings().invitation_resend_cooldown
        if invitation.last_delivered_at is not None:
            waited = (utcnow() - invitation.last_delivered_at).total_seconds()
            if waited < cooldown:
                busy = Busy("This invitation was just sent; try again shortly")
                busy.retry_after = max(1, math.ceil(cooldown - waited))
                raise busy
        await _claim_delivery(ctx, invitation)
        await deliver(ctx, inviter, invitation, organization)
        return {"ok": True, "expires_at": None if invitation.expires_at is None else invitation.expires_at.isoformat()}


class CancelInvitation(Action):
    """Cancel an invitation of the current organization: its link stops working, and the address may be invited
    again. Cancelling a cancelled invitation succeeds and changes nothing; an accepted one is refused.

    An app's override (`override=True`) adds its own rule (`check`)."""

    __bast_switch__ = "cancel_invitation"
    __bast_hooks__: ClassVar[tuple[str, ...]] = ("check",)
    policy = "members.invite"
    requires = ("auth", "organizations")
    path = "/auth/invitations/cancel"

    async def check(self, ctx: Context, invitation: Invitation, extra: ExtraInput) -> None:
        """Hook: after Bast's checks, before the invitation is cancelled, with the organization and the invitation
        locked. Raise a refusal (`InvalidInput`, `PolicyDenied`, `NotFound`, `Busy`) to refuse the cancel; nothing is
        saved. It runs for an invitation already cancelled too (`invitation.cancelled_at` is set), never for an
        accepted one."""

    async def handle(self, ctx: Context, invitation_id: InvitationId) -> OkResult:
        organization_id = require_organization(ctx)
        await _locked_organization(ctx, organization_id)
        invitation = await _locked_invitation(ctx, organization_id, invitation_id)
        if invitation.accepted_at is not None:
            raise InvalidInput("This invitation has been accepted", details={"invitation_id": FieldError(code="already_accepted", message="Already accepted")})
        # The role as in a resend, but not Bast's owner rule: an admin may take an owner's invitation back.
        await check_policy(GRANT_POLICY, ctx.actor, invitation.role)
        # The hook runs only for an app's override (`override=True`); the built-in itself runs none.
        if override_of(type(self)) is not None:
            await self.check(ctx, invitation, extra_of(self))
        if invitation.cancelled_at is None:
            invitation.cancelled_at = utcnow()
            await invitation.save()
        return {"ok": True}


async def _editable(ctx: Context, organization_id: int, key: int | None, role: str | None) -> tuple[Invitation, str]:
    """The invitation with this primary key, locked (its organization is locked already), and the role it is to have
    (`role`, or its own for None), once the caller may make that change: only what cancelling it and inviting the
    address again would let them.

    So the old role is asked of `roles.grant` as a cancel asks it, and the new one of every rule an invite has:
    `check_grantable`, one owner per organization, and the app's own `InviteMember.check`."""
    invitation = await _locked_invitation_by_key(ctx, organization_id, key)
    _refuse_closed(invitation)
    wanted = invitation.role if role is None else role
    if wanted != invitation.role:
        await check_policy(GRANT_POLICY, ctx.actor, invitation.role)
    await check_grantable(ctx, wanted)
    if wanted == "owner":  # with ORGANIZATION_OWNERS=one, it could not be accepted
        await check_owner_free(organization_id)
    await _check_as_invite(ctx, served_invite_member()(), invitation, wanted)
    return invitation, wanted


async def _write_role(ctx: Context, invitation: Invitation, role: str) -> str:
    """Give `invitation` the role `role`, and the caller as its sender; the role it had. Emits
    "invitation.role_changed" when the two roles differ.

    The caller becomes the sender (`invited_by_id`, None for an API key, an agent or the system) even when the role
    stays, for the app may widen the invitation in its own rows: suspending or removing whoever last decided what it
    gives must end it.

    Written with a guard: the row lock keeps an accept, a cancel, a delivery and another edit out, but SQLite has none, and there
    the one that committed first wins (`Busy`)."""
    previous = invitation.role
    inviter = served_invite_member()()
    if role != previous and invitation.delivery_status != DeliveryStatus.HELD and override_of(type(inviter)) is not None:
        # `hold` reads the role from the row, and an app may catch its refusal: the savepoint takes the write back.
        try:
            async with ctx.session.begin_nested():
                await _store_edit(ctx, invitation, role)
                if _held(await inviter.hold(ctx, invitation)):  # its link is out: the role would be given at once
                    message = "An invitation with this role is held until the app releases it: cancel this one and invite again"
                    raise InvalidInput(message, details={"role": FieldError(code="held", message="Held")})
        except (InvalidInput, PolicyDenied, NotFound, Busy):
            await ctx.session.refresh(invitation)  # taking the write back expired it, and the app may still read it
            raise
    else:
        await _store_edit(ctx, invitation, role)
    if role != previous:
        ctx.emit(
            "invitation.role_changed",
            {
                "organization_id": invitation.organization_id,
                "invitation_id": invitation.id,
                "role": role,
                "previous_role": previous,
            },
        )
    return previous


async def _store_edit(ctx: Context, invitation: Invitation, role: str) -> None:
    table, editor = Invitation.__table__, user_id_of(ctx.actor)
    written = await ctx.session.execute(
        update(table)
        .where(
            table.c.id == invitation.id,
            table.c.role == invitation.role,
            table.c.deliveries == invitation.deliveries,  # read as held, and released since: `hold` was not asked
            table.c.accepted_at.is_(None),
            table.c.cancelled_at.is_(None),
        )
        .values(role=role, invited_by_id=editor)
    )
    if cast(CursorResult[Any], written).rowcount != 1:
        raise Busy("The invitation changed while being edited; try again")
    invitation.role, invitation.invited_by_id = role, editor
    await invitation.save()


class EditInvitation(Action):
    """Change the role of an invitation of the current organization that nobody has accepted: held, sent or expired.

    The link already mailed keeps working, and whoever accepts it gets the new role. The expiry does not change, and
    nobody is told: the mail already sent still names the old role (`ResendInvitation` mails the new one). An accepted
    or cancelled invitation is refused. The caller must be one who could cancel the invitation and invite the address
    with the new role: `roles.grant` is asked about both roles, and an app's own `InviteMember.check` about the new
    one. A role its `hold` keeps back is refused for an invitation already mailed. Without `role`, the role stays.

    The caller becomes the sender (`invited_by`), as if they had cancelled it and invited again: suspending or removing
    them cancels it.

    Emits "invitation.role_changed" (`organization_id`, `invitation_id`, `role`, `previous_role`) when the role
    changed: the audit entry, holding only the input, does not have the old one.

    An app's override (`override=True`) adds its own rule (`check`) and edits its own data with the invitation
    (`edited`), from the fields of its `Extra`."""

    __bast_switch__ = "edit_invitation"
    __bast_hooks__: ClassVar[tuple[str, ...]] = ("check", "edited")
    policy = "members.invite"
    requires = ("auth", "organizations")
    path = "/auth/invitations/edit"

    async def check(self, ctx: Context, invitation: Invitation, role: str, extra: ExtraInput) -> None:
        """Hook: after Bast's checks, before the invitation is changed, with the organization and the invitation
        locked. `invitation.role` is the role it has, `role` the one it is to have (the same when the caller named
        none). Raise a refusal (`InvalidInput`, `PolicyDenied`, `NotFound`, `Busy`) to refuse the edit; nothing is
        saved."""

    async def edited(self, ctx: Context, invitation: Invitation, previous_role: str, extra: ExtraInput) -> None:
        """Hook: after the role is written, in the same transaction, whether or not it changed: `invitation.role` is
        the role it has now, `previous_role` the one it had. Change the app's own rows for the invitation here. A
        refusal rolls everything back."""

    async def handle(self, ctx: Context, invitation_id: InvitationId, role: Role | None = None) -> EditInvitationResult:
        organization_id = require_organization(ctx)
        await _locked_organization(ctx, organization_id)  # before `key_of`, a read with public ids
        invitation, wanted = await _editable(ctx, organization_id, await key_of(Invitation, invitation_id), role)
        # The hooks run only for an app's override (`override=True`); the built-in itself runs none.
        hooked = override_of(type(self)) is not None
        extra = extra_of(self)
        if hooked:
            await self.check(ctx, invitation, wanted, extra)
        previous = await _write_role(ctx, invitation, wanted)
        if hooked:
            await self.edited(ctx, invitation, previous, extra)
        return {"ok": True, "role": wanted}


def _primary_key(value: object, function: str, name: str, record: str) -> int:
    """`value`, given by app code as the primary key of a `record`; `TypeError` for anything but an int."""
    if not isinstance(value, int) or isinstance(value, bool):
        raise TypeError(f"{function} takes the {name}'s primary key, an int ({record}.id), not {type(value).__name__}")
    return value


async def change_invitation_role(ctx: Context, invitation_id: int, role: str) -> tuple[Invitation, str]:
    """Change the role of an open invitation in `ctx`'s organization: `(invitation, previous_role)`. For an action of
    yours that changes several things at once; `EditInvitation` runs the same code.

    It checks the caller in `ctx` as `EditInvitation` does: `roles.grant` for the role the invitation has and for the
    new one, only an owner for `owner`, and your own `InviteMember.check` and `hold` with the new role. The caller
    becomes the invitation's sender. It refuses what is no role
    name, an accepted or cancelled invitation, and one that is not in this organization ("Invitation not found"). The
    link already mailed keeps working, and nobody is told. It emits "invitation.role_changed" when the role changed.

    It does not ask `members.invite`: your action's own policy says who may call it. Nor does it run the hooks of an
    `EditInvitation` override (`check`, `edited`), which take that action's `Extra`: apply the same rule yourself.

    `invitation_id` is the primary key (`invitation.id`), never the public id a client sends: anything but an int is a
    `TypeError`. It runs in `ctx`'s transaction and locks the organization row, then the invitation. Lock order:
    organization, invitation, user, membership. So call it before you lock or write a user or a membership. On MySQL and
    MariaDB, a count in your `InviteMember.check` misses what was saved after your action's first read of the database,
    if that came before this call."""
    key = _primary_key(invitation_id, "change_invitation_role", "invitation", "invitation")
    organization_id = require_organization(ctx)
    await _locked_organization(ctx, organization_id)
    invitation, wanted = await _editable(ctx, organization_id, key, role_name(role))
    return invitation, await _write_role(ctx, invitation, wanted)


RELEASE_EVENT: Final = "bast.invitations.release"
RELEASE_INLINE_LIMIT: Final = 100
"""Without `jobs`, the most held invitations one release delivers in the caller's request (about 25 ms each, plus
the app's hooks): the rest stay held for the next `release_invitations`."""
DELIVERY_ACTOR: Final = system("invitations")
"""Who delivers a released invitation: the system actor "invitations", in the invitation's organization."""


def _system_only(actor: Actor, record: Any | None = None) -> bool:
    return actor.type == "system"


register_policy("invitations.deliver", _system_only)
"""Only Bast's release delivers a held invitation this way (an Owner resends)."""


def release_invitations(ctx: Context) -> None:
    """Deliver the held invitations of `ctx`'s organization once `ctx` commits: the app's own step (Complete Setup,
    say) calls it in the same transaction that makes its `hold` hook answer False, so each delivery sees that change.

    After the commit each invitation still held there (unaccepted, uncancelled) is delivered by the internal action
    `deliver_invitation`, in a transaction of its own, as the system actor "invitations" in that organization, and
    audited: with the `jobs` feature as one job each (`invitations.deliver`, retried by the job engine), without it
    one after another before the caller's request ends, at most RELEASE_INLINE_LIMIT (100) a release: the rest
    stay held for the next call (a warning says how many), so a large backlog wants `jobs`. One failure does not stop the rest; a delivery its
    `before_delivery` refuses (`DeliveryRefused`) stays held with the reason. A rollback releases nothing. Calling it
    again delivers whatever is still held, so it is also the recovery after a crash; an invitation is delivered once
    however many releases (or resends) race for it. ConfigurationError outside an organization."""
    if ctx.organization_id is None:
        raise ConfigurationError("release_invitations needs a context acting in an organization")
    ctx.emit(RELEASE_EVENT, {"organization_id": ctx.organization_id})


async def held_invitation_ids(organization_id: int, limit: int | None = None) -> list[int]:
    """The ids of the organization's invitations still held (at most `limit`), read in a context of its own: those
    no delivery has refused first, oldest first, then the refused ones."""
    from bast._context import context

    table = Invitation.__table__
    async with context(actor=DELIVERY_ACTOR, org=None, label="invitations.release") as ctx:
        found = await ctx.session.execute(
            select(table.c.id)
            .where(
                table.c.organization_id == organization_id,
                table.c.delivery_status == DeliveryStatus.HELD,
                table.c.accepted_at.is_(None),
                table.c.cancelled_at.is_(None),
            )
            # Never tried first: one a delivery refused (`delivery_failure` set) stays held, and must not fill the
            # window of an inline release ahead of the invitations behind it.
            .order_by(case((table.c.delivery_failure.is_(None), 0), else_=1), table.c.id)
            .limit(limit)
        )
        return list(found.scalars().all())


async def deliver_held(ctx: Context, invitation_id: int) -> DeliverInvitationResult:
    """Deliver the held invitation `invitation_id` of the context's organization, if it is still held, unaccepted
    and uncancelled (a second release, or a resend, may have delivered it): organization, then invitation, locked.
    One the override's `hold` still keeps back stays held. A `DeliveryRefused` from `before_delivery` leaves it held
    with the reason as `delivery_failure`; from a later hook it fails the delivery like any refusal (rolled back)."""
    organization_id = require_organization(ctx)
    organization = await _locked_organization(ctx, organization_id)
    invitation = await _locked_invitation_by_key(ctx, organization_id, invitation_id)
    if invitation.delivery_status != DeliveryStatus.HELD or invitation.accepted_at is not None or invitation.cancelled_at is not None:
        return {"delivered": False}
    inviter = served_invite_member()()
    if await _still_held(inviter, ctx, invitation):  # released too early: it waits for the next release
        return {"delivered": False}
    if invitation.role == "owner":  # with ORGANIZATION_OWNERS=one and an owner already, it could not be accepted
        try:
            await check_owner_free(organization_id)
        except InvalidInput:
            invitation.delivery_failure = "owner_taken"
            await invitation.save()
            return {"delivered": False}
    await _claim_delivery(ctx, invitation)
    try:
        await deliver(ctx, inviter, invitation, organization)
    except DeliveryRefused as refused:  # raised by `before_delivery`, before Bast wrote anything
        invitation.delivery_failure = refused.reason
        await invitation.save()
        return {"delivered": False}
    return {"delivered": True}


class DeliverInvitation(Action):
    """Deliver one held invitation of the current organization (Bast's release, without the `jobs` feature)."""

    internal = True
    policy = "invitations.deliver"
    requires = ("auth", "organizations", "mail")

    async def handle(self, ctx: Context, invitation_id: KeyId) -> DeliverInvitationResult:
        return await deliver_held(ctx, invitation_id)


def _receipt_timeout() -> int:
    """`INVITATION_RECEIPT_TIMEOUT`, or its default: a queued mail may still be sent for `MAIL_JOB_MAX_AGE` with
    `jobs`, so ten minutes past that; an hour without."""
    settings = get_settings()
    if settings.invitation_receipt_timeout is not None:
        return settings.invitation_receipt_timeout
    return settings.mail_job_max_age + 600 if get_hooks().jobs is not None else 3600


class ListInvitations(Action):
    """List the invitations of the current organization, newest first: each one's id, email, role, delivery status
    and failure, when its mail was sent, when it expires, was accepted or cancelled, and who sent it (`invited_by`, a
    user id, or null for an API key or the system). An invitation whose mail receipt has not come back within
    `INVITATION_RECEIPT_TIMEOUT` reads as `failed` (`stale`): resend it. No token, hash or app field is shown.

    Audited although it only reads: it returns every invited address."""

    __bast_switch__ = "list_invitations"
    policy = "members.manage"
    requires = ("auth", "organizations")
    path = "/auth/invitations/list"
    mutates = False
    audit_reads = True

    async def handle(self, ctx: Context) -> list[InvitationOut]:
        organization_id = require_organization(ctx)
        table = Invitation.__table__
        found = await ctx.session.execute(
            select(
                shown_column(Invitation), table.c.email, table.c.role, table.c.delivery_status, table.c.delivery_failure,
                table.c.last_delivered_at, table.c.sent_at, table.c.expires_at, table.c.accepted_at,
                table.c.cancelled_at, table.c.invited_by_id,
            )  # fmt: skip
            .where(table.c.organization_id == organization_id)
            .order_by(table.c.id.desc())
        )
        stale_before = utcnow() - timedelta(seconds=_receipt_timeout())
        rows = found.all()
        senders = sorted({row.invited_by_id for row in rows if row.invited_by_id is not None})
        inviters: dict[int, Any] = {}
        for start in range(0, len(senders), REVOKE_BATCH):  # SQL Server takes at most 2100 parameters
            inviters |= await shown_keys(User, senders[start : start + REVOKE_BATCH])
        listed: list[InvitationOut] = []
        for row in rows:
            status, failure = row.delivery_status, row.delivery_failure
            open_row = row.accepted_at is None and row.cancelled_at is None
            if open_row and status == DeliveryStatus.QUEUED and row.last_delivered_at is not None and row.last_delivered_at < stale_before:
                status, failure = DeliveryStatus.FAILED, "stale"
            listed.append(
                {
                    "id": shown_value(Invitation, row[0]),
                    "email": row.email,
                    "role": row.role,
                    "delivery_status": status,
                    "delivery_failure": failure,
                    "sent_at": row.sent_at,
                    "expires_at": row.expires_at,
                    "accepted_at": row.accepted_at,
                    "cancelled_at": row.cancelled_at,
                    "invited_by": None if row.invited_by_id is None else inviters.get(row.invited_by_id),
                }
            )
        return listed


async def _run_accepted(
    action: AcceptInvitation, ctx: Context, invitation: Invitation, user: User, membership: Membership, extra: ExtraInput
) -> None:
    """The `accepted` hook, in a child context of the invitation's organization acting as the new member, when the
    membership is active; with no context (None) otherwise. The action's audit entry then records that organization."""
    if membership.status != MembershipStatus.ACTIVE:
        await action.accepted(None, invitation, user, membership, extra)
        return
    member = Actor(type="user", id=str(user.id), roles=frozenset({membership.role}))
    ctx.audit_organization_id = invitation.organization_id
    async with child_context(ctx, actor=member, organization_id=invitation.organization_id) as scoped:
        await action.accepted(scoped, invitation, user, membership, extra)


async def _locked_organization(ctx: Context, organization_id: int) -> Organization:
    """The organization row, read current and locked until the action ends; NotFound if it is gone. On PostgreSQL
    FOR NO KEY UPDATE (`key_share`): two invites to the organization still queue (a seat count stays right), but a
    tenant row's insert, whose foreign key takes FOR KEY SHARE on this row, is not blocked as FOR UPDATE would."""
    table = Organization.__table__
    statement = for_update(select(Organization).where(table.c.id == organization_id), table, key_share=True)
    found = (await ctx.session.execute(statement.execution_options(populate_existing=True))).scalars().first()
    if found is None:
        raise NotFound("Organization not found")
    return found


async def invitation_rows[M: Model](invitation: Invitation, model: type[M]) -> list[M]:
    """The rows of `model` (a tenant model with a belongs-to `Invitation`) that belong to `invitation`, read in the
    current context whatever organization it acts in (an `AcceptInvitation` hook runs in none): filtered by the
    invitation's id and by its organization. Read only: write through `accepted`'s context."""
    from bast._context import current_context

    info = model.__bast__
    if not info.tenant:
        raise ConfigurationError(f"invitation_rows reads a tenant model's rows; {model.__name__} is a global one")
    columns = [
        relation.column
        for relation in info.relations.values()
        if relation.kind == "belongs_to" and relation.target is Invitation and relation.column
    ]
    if not columns:
        raise ConfigurationError(f"invitation_rows: {model.__name__} has no field that belongs to Invitation")
    table = model.__table__
    statement = select(model).where(
        table.c[columns[0]] == invitation.id, table.c["organization_id"] == invitation.organization_id
    )
    return list((await current_context().session.execute(statement)).scalars().all())


class ListMembers(Action):
    """List the members of the current organization, oldest membership first: each user's id, name, email,
    role, membership status (`active` or `suspended`, or an app's own) and when they joined. Nothing else of the
    account is returned. A soft-deleted membership is not listed, nor is a soft-deleted user's (their memberships
    stay, and count nowhere).

    Audited although it only reads: it returns every member's email, so a read by a leaked admin API key,
    say, leaves a trace."""

    __bast_switch__ = "list_members"
    policy = "members.manage"
    requires = ("auth", "organizations")
    path = "/auth/members/list"
    mutates = False
    audit_reads = True

    async def handle(self, ctx: Context) -> list[MemberOut]:
        organization_id = require_organization(ctx)
        memberships, users = Membership.__table__, User.__table__
        statement = (
            select(
                shown_column(User), users.c.name, users.c.email, memberships.c.role, memberships.c.status, memberships.c.created_at
            )
            .join(memberships, memberships.c.user_id == users.c.id)
            .where(
                memberships.c.organization_id == organization_id,
                memberships.c.is_deleted == false(),  # a removed member (DELETE_MODE=soft) is not listed
                users.c.is_deleted == false(),  # nor a soft-deleted user, whose membership stays
            )
            .order_by(memberships.c.id)
        )
        found = await ctx.session.execute(statement)
        return [
            {
                "user_id": shown_value(User, user_id),
                "name": name,
                "email": email,
                "role": role,
                "status": status,
                "joined_at": joined_at,
            }
            for user_id, name, email, role, status, joined_at in found.all()
        ]


async def _scoped_membership(ctx: Context, organization_id: int, user_id: int) -> tuple[int, str] | None:
    """The id and role of `user_id`'s live membership in this organization, read without a lock, or None (a
    soft-deleted one is a removed member's: "Member not found").

    Read with the organization: a user who is not a member here (another organization's member, or no
    user at all) is None and nothing is locked. A locking read filtered by organization would still lock
    another organization's row on InnoDB (or take a gap lock for a missing row), which would let one tenant
    queue behind another and show by timing that the user exists. The role only decides what to lock next
    (see `RemoveMember`); it is checked again on the locked row."""
    table = Membership.__table__
    found = await ctx.session.execute(
        select(table.c.id, table.c.role).where(
            table.c.organization_id == organization_id, table.c.user_id == user_id, table.c.is_deleted == false()
        )
    )
    row = found.one_or_none()
    return None if row is None else (row.id, row.role)


async def _locked_membership(ctx: Context, organization_id: int, user_id: int, membership_id: int) -> Membership | None:
    """The membership `membership_id` (found by `_scoped_membership`), locked for update until the action
    ends, or None if it has gone (or been soft-deleted) since.

    Locked by primary key, so MariaDB locks that row alone (see `locked_api_key`); the organization and
    user stay in the statement, and `populate_existing` replaces any older copy the session holds."""
    table = Membership.__table__
    scope = (
        table.c.id == membership_id,
        table.c.organization_id == organization_id,
        table.c.user_id == user_id,
        table.c.is_deleted == false(),
    )
    statement = for_update(select(Membership).where(*scope), table).execution_options(populate_existing=True)
    return (await ctx.session.execute(statement)).scalars().first()


def _owners_of(organization_id: int) -> tuple[ColumnElement[bool], ...]:
    """The conditions that select this organization's active, live owner memberships: a suspended owner (one the
    `users:grant --organization` command made by changing a suspended member's role in place) cannot act, nor can
    a soft-deleted membership, so neither is the owner an organization must keep. The membership's own columns
    only: the locking statement re-asserts them (`_lock_owners`); the owner's account is `_live_owner`'s."""
    table = Membership.__table__
    return (
        table.c.organization_id == organization_id,
        table.c.role == "owner",
        table.c.status == MembershipStatus.ACTIVE,
        table.c.is_deleted == false(),
    )


def _live_owner() -> ColumnElement[bool]:
    """The owner membership's user is an account that may act (`account_live`: active, not soft-deleted): a
    soft-deleted or inactive user's memberships stay, and count nowhere, so neither is the owner an organization must
    keep. In the unlocked reads only (`_lock_owners`'s id read, `_owners_left`), never in a locking statement: InnoDB
    would lock the users rows it reads too."""
    table, users = Membership.__table__, User.__table__
    live = select(users.c.id).where(users.c.is_active == true(), users.c.is_deleted == false())
    return table.c.user_id.in_(live)


async def _lock_owners(ctx: Context, organization_id: int) -> list[int]:
    """Lock every owner membership of this organization, in id order, until the action ends; their ids.

    The ids are read without a lock and then locked by primary key (REVOKE_BATCH to a statement, still in id
    order), as `locked_api_key` does, so InnoDB and MariaDB lock those rows alone and nothing outside this
    organization. Two removals that both lock the owners take them in the same order, so they queue rather
    than deadlock; the second sees the first's delete once it has the locks (a locking read reads the
    latest committed rows), and counts one owner fewer. `role` stays in the locking statement, so an owner
    demoted since the read is not counted."""
    table = Membership.__table__
    scope = _owners_of(organization_id)
    found = await ctx.session.execute(select(table.c.id).where(*scope, _live_owner()).order_by(table.c.id))
    ids = list(found.scalars().all())
    locked: list[int] = []
    for start in range(0, len(ids), REVOKE_BATCH):
        batch = ids[start : start + REVOKE_BATCH]
        statement = for_update(select(Membership).where(table.c.id.in_(batch), *scope).order_by(table.c.id), table)
        rows = await ctx.session.execute(statement.execution_options(populate_existing=True))
        locked.extend(membership.id for membership in rows.scalars().all())
    return locked


async def _owners_left(ctx: Context, organization_id: int) -> int:
    """How many owner memberships this organization has, as this transaction sees them.

    Read after the delete, for SQLite: it has no row locks, so two owners removing each other both count
    two owners in `_lock_owners`. Its write lock serialises the deletes, though: the second waits for the
    first to commit, and its count, read after its own delete, sees both and is zero. On the databases with
    row locks the count in `_lock_owners` has already refused the second removal."""
    found = await ctx.session.execute(
        select(func.count()).select_from(Membership.__table__).where(*_owners_of(organization_id), _live_owner())
    )
    return found.scalar_one()


def _refuse_last_owner() -> InvalidInput:
    return InvalidInput(
        "An organization must keep at least one owner", details={"user_id": FieldError(code="last_owner", message="The last owner cannot be removed")}
    )


def _check_may_remove_owner(ctx: Context) -> None:
    if not ctx.actor.has_role("owner"):
        raise PolicyDenied("Only an owner can remove an owner")


async def _check_may_act_on(ctx: Context, membership: Membership) -> None:
    """The policy "members.act_on" for this member, whose row is locked: the role judged is the one acted on."""
    await check_policy("members.act_on", ctx.actor, membership)


async def _delete_membership(ctx: Context, membership: Membership) -> None:
    """Delete this membership; NotFound (rolling the action back) unless exactly this row went.

    The row lock of `_locked_membership` makes a concurrent removal wait and then find the membership gone
    on databases with row locks; this guard covers those without (SQLite), where every racer read the row
    and only the first delete removes it. The role is matched too: ids are never reused, so this covers a
    role changed in place on the same row (by `users:grant --organization`, or an owner demoted concurrently), which
    is never deleted on the strength of the role that was checked."""
    table = Membership.__table__
    async with delete_actions(ctx.session, Membership, [membership.id]):  # the row is locked
        removed = await ctx.session.execute(
            delete(table).where(
                table.c.id == membership.id,
                table.c.organization_id == membership.organization_id,
                table.c.user_id == membership.user_id,
                table.c.role == membership.role,
            )
        )
        if cast(CursorResult[Any], removed).rowcount != 1:
            raise NotFound("Member not found")


async def _soft_delete_membership(ctx: Context, membership: Membership) -> None:
    """Soft-delete this membership (`DELETE_MODE=soft`); NotFound (rolling the action back) unless exactly this
    live row was flagged.

    The guard is `_delete_membership`'s, as a guarded UPDATE of the flag first (and still live: a concurrent
    soft removal that won leaves nothing to flag). Then `soft_delete()` saves the flag through the model, so its
    hook (`Membership._bast_soft_deleted`: the member's MCP tokens here, "member.removed") and its change event run
    as for any soft delete; the flag is written twice, in one transaction, by the action that holds the row."""
    table = Membership.__table__
    flagged = await ctx.session.execute(
        update(table)
        .where(
            table.c.id == membership.id,
            table.c.organization_id == membership.organization_id,
            table.c.user_id == membership.user_id,
            table.c.role == membership.role,
            table.c.is_deleted == false(),
        )
        .values(is_deleted=True)
    )
    if cast(CursorResult[Any], flagged).rowcount != 1:
        raise NotFound("Member not found")
    await membership.soft_delete()


async def _cancel_by_id(ctx: Context, ids: list[int]) -> int:
    """Cancel these invitations (set `cancelled_at`) by primary key, REVOKE_BATCH to a statement, and only those still
    open (unaccepted, uncancelled): the ids were read without a lock. The rows stay, as history (`ListInvitations`).
    Returns how many it cancelled."""
    table = Invitation.__table__
    at = utcnow()
    cancelled = 0
    for start in range(0, len(ids), REVOKE_BATCH):
        done = await ctx.session.execute(
            update(table)
            .where(
                table.c.id.in_(ids[start : start + REVOKE_BATCH]),
                table.c.accepted_at.is_(None),
                table.c.cancelled_at.is_(None),
            )
            .values(cancelled_at=at)
        )
        cancelled += cast(CursorResult[Any], done).rowcount
    return cancelled


async def cancel_sent_invitations_everywhere(ctx: Context, user_id: int) -> None:
    """Cancel the unaccepted invitations `user_id` sent, in every organization (expired or not); accepted ones are
    history and stay. Run when the user is soft-deleted or restored (`bast.auth.actions.revoke_deleted_account`):
    an invitation they handed out, to another mailbox of theirs say, is a way back in, so it is revoked with their
    credentials and a restore does not bring it back. Read by id, then cancelled by id, as `_cancel_invitations`."""
    table = Invitation.__table__
    found = await ctx.session.execute(
        select(table.c.id)
        .where(table.c.invited_by_id == user_id, table.c.accepted_at.is_(None), table.c.cancelled_at.is_(None))
        .order_by(table.c.id)
    )
    await _cancel_by_id(ctx, list(found.scalars().all()))


async def _cancel_member_invitations(ctx: Context, organization_id: int, user_id: int) -> None:
    """`_cancel_invitations` for a member, by id: their address is read first (one query). The membership hooks
    (`Membership._bast_soft_deleted`, `_bast_restored`) call it, so the models module needs no query of its own."""
    users = User.__table__
    email = (await ctx.session.execute(select(users.c.email).where(users.c.id == user_id))).scalar_one()
    await _cancel_invitations(ctx, organization_id, email, user_id)


async def _cancel_invitations(ctx: Context, organization_id: int, email: str, user_id: int) -> None:
    """Cancel the unaccepted invitations in this organization (expired or not) that are to `email` or that
    `user_id` sent, to any address; accepted ones are history and stay. Removing someone so cancels both
    the ways back in they hold (an invitation to their mailbox) and the ones they handed out (to another
    mailbox of theirs, say). An invitation with no recorded inviter (an API key's, or one from before
    `invited_by_id`) is cancelled only if it is to `email`.

    The ids are read first and the cancel goes by id, as `_revoke_refresh_tokens` does: an UPDATE filtered
    by email makes InnoDB lock every row it scans. An invitation issued concurrently can be missed: this
    is cleanup, and whoever invites the address again meant to (one the removed person sends while being
    removed is the in-flight request `RemoveMember` describes)."""
    table = Invitation.__table__
    found = await ctx.session.execute(
        select(table.c.id)
        .where(
            table.c.organization_id == organization_id,
            or_(table.c.email == email, table.c.invited_by_id == user_id),
            table.c.accepted_at.is_(None),
            table.c.cancelled_at.is_(None),
        )
        .order_by(table.c.id)
    )
    # Still unaccepted at the cancel: one accepted since the ids were read is history, and stays.
    await _cancel_by_id(ctx, list(found.scalars().all()))


async def cancel_invitations_sent_by(ctx: Context, user_id: int) -> int:
    """Cancel the open invitations `user_id` sent in `ctx`'s organization, to any address; returns how many. For an
    action of yours that takes a member's access away, as `SuspendMember` does (it calls this): an invitation they
    handed out, to another mailbox of theirs say, is a way back in.

    Open is unaccepted and uncancelled, expired and held ones included. Accepted ones stay, and so do those other
    people sent (to the user's own address too), those an API key sent (it records no user) and every other
    organization's. The rows are kept, with `cancelled_at` set.

    `user_id` is the user's primary key (`user.id`), never the public id a client sends: anything but an int is a
    `TypeError`. A user with no open invitation here gives 0; they need not be a member any more. Without an
    organization in `ctx` it is refused, as `SuspendMember` is. It does not check who is calling: the action that
    calls it authorises.

    It runs in `ctx`'s transaction and locks the organization row first. Lock order: organization, invitation, user,
    membership. So call it before you lock or write a user or a membership; holding the organization already is fine.

    An invitation the user is sending at that moment can be missed. One still waiting for the lock is saved
    afterwards; and on MySQL and MariaDB one that got the lock first is not seen if `ctx` had already read anything
    (their snapshot starts at the first read, and a locking read of the ids can lock other organizations' rows). List
    the invitations once `ctx` has committed if that matters."""
    _primary_key(user_id, "cancel_invitations_sent_by", "user", "user")
    organization_id = require_organization(ctx)
    await _locked_organization(ctx, organization_id)
    table = Invitation.__table__
    found = await ctx.session.execute(
        select(table.c.id)
        .where(
            table.c.organization_id == organization_id,
            table.c.invited_by_id == user_id,
            table.c.accepted_at.is_(None),
            table.c.cancelled_at.is_(None),
        )
        .order_by(table.c.id)
    )
    return await _cancel_by_id(ctx, list(found.scalars().all()))


async def _delete_mcp_tokens(ctx: Context, organization_id: int, user_id: int) -> None:
    """Delete the user's personal MCP tokens in this organization (by id, as `_cancel_invitations` does).

    They stopped working with the membership; deleting them stops them counting against
    MCP_TOKEN_MAX_PER_USER and frees their names if the person is invited back."""
    from bast.mcp.tokens import delete_user_tokens  # only apps with the `mcp` feature have the table

    await delete_user_tokens(ctx, user_id, organization_id)


class RemoveMember(Action):
    """Remove a member from the current organization. Owners can remove anyone and admins anyone but an
    owner (an app's own "members.manage" and "members.act_on" say who else may, and whom; never an owner); no user can remove themselves. An API key with the owner or admin role may too, by the same
    rules (it has no user id, so the rule about yourself does not apply to it).

    The membership is deleted (hard by default; soft-deleted under `DELETE_MODE=soft`, as `delete()` does, in which
    case re-adding the member restores the row, `add_member`), which is the whole cut-off: every request,
    queued job attempt and personal MCP token call re-reads it, and refuses a soft-deleted one as a missing one,
    so the person loses access to this organization from their next one, with no sign-out; one already running
    finishes with the old role. Their account, sessions and other
    memberships are untouched, and so are the organization's API keys. Their personal MCP tokens and OAuth
    connections here are deleted, and so are the unaccepted invitations here to their current email address and those they sent
    themselves, to any address (`_cancel_invitations`); accepted ones stay, as history. An invitation with
    no recorded inviter (an API key's, or one sent before invitations recorded it) is cancelled only if it
    is to their address, so one they sent before the upgrade, or one an API key sent, stays valid until it
    expires (INVITATION_LIFETIME). Someone who is not a member of this organization (or does not exist) is
    "Member not found", whichever of the two it is. The event
    "member.removed" (`organization_id`, `user_id`, `role`) records the role removed, which the audit
    entry, holding only the input, does not.

    The membership row is locked and the delete is guarded (see `_delete_membership`), so two concurrent
    removals of the same person cannot both succeed. The last owner cannot be removed, even by two owners
    removing each other at once: removing an owner first locks every owner membership of the organization
    (`_lock_owners`) and refuses if only one is left, and counts the owners again after the delete
    (`_owners_left`, for SQLite). Only active, live owner memberships of active, live users count: an inactive or
    soft-deleted user's owner membership is no owner an organization can rely on, so the last live owner cannot be
    removed.

    Lock order: the owner rows are locked in id order and the target is one of them, so the owners are
    locked before the target's own row is (its role is decided from the unlocked read, then re-checked on
    the locked row). Locking the target first would let owner A lock x and wait for y while owner B locks
    y and waits for x. A member made an owner between the two reads (no action does this, but the
    `users:grant --organization` command changes a role in place) would need the owners locked after
    their own row, out of that order, so the removal is refused with `Busy` instead: nothing is changed,
    and a retry reads them as an owner and takes the ordered path."""

    __bast_switch__ = "remove_member"
    policy = "members.manage"
    requires = ("auth", "organizations")
    path = "/auth/members/remove"

    async def handle(self, ctx: Context, user_id: UserId) -> RemoveMemberResult:
        organization_id = require_organization(ctx)
        found = await key_of(User, user_id)
        if found is None:  # no such user: the answer of a user who is not a member
            raise NotFound("Member not found")
        user_id = found
        if user_id_of(ctx.actor) == user_id:
            raise InvalidInput(
                "You cannot remove yourself from the organization",
                details={"user_id": FieldError(code="cannot_remove_self", message="You cannot remove yourself")},
            )
        await _locked_organization(ctx, organization_id)  # first: the order of every invitation and member flow
        scoped = await _scoped_membership(ctx, organization_id, user_id)
        if scoped is None:
            raise NotFound("Member not found")
        membership_id, role = scoped
        owners: list[int] | None = None
        if role == "owner":  # lock the owners before the target, the order every owner removal takes
            _check_may_remove_owner(ctx)
            owners = await _lock_owners(ctx, organization_id)
        membership = await _locked_membership(ctx, organization_id, user_id, membership_id)
        if membership is None:
            raise NotFound("Member not found")
        if membership.role == "owner":
            _check_may_remove_owner(ctx)
            if owners is None:  # made an owner since the first read; see "Lock order" above
                raise Busy("The member changed while being removed; try again")
        await _check_may_act_on(ctx, membership)
        # Only an owner the organization must keep (active, live, of a live user: `_lock_owners`) counts: removing
        # a suspended owner, or a soft-deleted user's owner membership, never leaves it without one.
        counted = owners is not None and membership.id in owners
        if counted and owners is not None and len(owners) <= 1:
            raise _refuse_last_owner()
        soft = get_settings().delete_mode == "soft"
        if soft:
            await _soft_delete_membership(ctx, membership)
        else:
            await _delete_membership(ctx, membership)
        if counted and await _owners_left(ctx, organization_id) < 1:
            raise _refuse_last_owner()
        if not soft:  # a soft delete's hook (`Membership._bast_soft_deleted`) did all of it
            await _cancel_member_invitations(ctx, organization_id, user_id)
            if "mcp" in get_hooks().features:
                await _delete_mcp_tokens(ctx, organization_id, user_id)
            if "oauth" in get_hooks().features:
                from bast.oauth.accounts import delete_user_connections  # only apps with `oauth` have the tables

                await delete_user_connections(ctx, user_id, organization_id)
            # The membership is gone and the audit entry records only `user_id`: the event keeps the role removed.
            ctx.emit("member.removed", {"organization_id": organization_id, "user_id": user_id, "role": membership.role})
        return {"ok": True, "user_id": await shown_key(User, user_id)}


async def _change_status(ctx: Context, user_id: int, status: str, event: str, *, suspending: bool) -> MemberStatusResult:
    """Set `user_id`'s membership in this organization to `status`, emitting `event` if it changed.

    Found as `RemoveMember` finds it (`_scoped_membership`: someone who is not a member here is "Member not found"),
    then locked by primary key (`_locked_membership`), so the owner rule is checked on the row as it is now: an
    owner made one since the first read is still refused. Owners are never suspended, so the owner rows are
    never locked here and the last-owner rule of `RemoveMember` cannot be broken."""
    organization_id = require_organization(ctx)
    await _locked_organization(ctx, organization_id)  # first: the order of every invitation and member flow
    scoped = await _scoped_membership(ctx, organization_id, user_id)
    if suspending and scoped is not None:
        # Every time, so a suspension made another way first is closed off too; before the membership is locked (the
        # lock order). A refusal below rolls it back.
        await cancel_invitations_sent_by(ctx, user_id)
    membership = None if scoped is None else await _locked_membership(ctx, organization_id, user_id, scoped[0])
    if membership is None:
        raise NotFound("Member not found")
    await _check_may_act_on(ctx, membership)
    if suspending and membership.role == "owner":
        raise InvalidInput("An owner cannot be suspended", details={"user_id": FieldError(code="owner_not_suspendable", message="An owner cannot be suspended")})
    if membership.status != status:
        membership.status = status
        await membership.save()
        ctx.emit(event, {"organization_id": organization_id, "user_id": user_id, "role": membership.role})
    return {"ok": True, "user_id": await shown_key(User, user_id), "status": status}


async def _member_key(user_id: Any) -> int:
    """The primary key of the user a client named (`UserId`: their public id with public ids on), or "Member
    not found", the answer of a user who is not a member here."""
    found = await key_of(User, user_id)
    if found is None:
        raise NotFound("Member not found")
    return found


class SuspendMember(Action):
    """Suspend a member of the current organization: they keep their membership, role, personal MCP tokens and
    account, but cannot act in this organization until reinstated. Every door refuses them exactly as it refuses
    someone who is not a member (see `bast.organizations.request`), so the suspension cannot be told apart from
    no membership.

    Owners and admins (or whoever an app's own "members.manage" and "members.act_on" say) may suspend anyone but an owner (an owner cannot be suspended, by anyone: there is no
    demotion action, and it keeps an organization from losing its last active owner), and no user can suspend
    themselves. An API key with the owner or admin role may too. Someone who is not a member here is "Member not
    found". Suspending a suspended member succeeds and changes nothing.

    The unaccepted invitations they sent in this organization, to any address, are cancelled
    (`cancel_invitations_sent_by`), so they cannot come back in as another account; reinstating them does not
    restore those. API keys stay: they record no creator (revoke any the person knew).

    Emits "member.suspended" (`organization_id`, `user_id`, `role`): with the `realtime` feature, every process
    re-checks that member's open connections in the organization at once, which closes them (4442). A request or
    job already running finishes as it started."""

    __bast_switch__ = "suspend_member"
    policy = "members.manage"
    requires = ("auth", "organizations")
    path = "/auth/members/suspend"

    async def handle(self, ctx: Context, user_id: UserId) -> MemberStatusResult:
        key = await _member_key(user_id)
        if user_id_of(ctx.actor) == key:
            raise InvalidInput("You cannot suspend yourself", details={"user_id": FieldError(code="cannot_suspend_self", message="You cannot suspend yourself")})
        return await _change_status(ctx, key, MembershipStatus.SUSPENDED, "member.suspended", suspending=True)


class ReinstateMember(Action):
    """Reinstate a member of the current organization (any status but active becomes `active`): they act there
    again from their next request, with their role. Owners and admins may, as for `SuspendMember`; someone who is
    not a member here is "Member not found". Reinstating an active member succeeds and changes nothing. Emits
    "member.reinstated" (`organization_id`, `user_id`, `role`)."""

    __bast_switch__ = "reinstate_member"
    policy = "members.manage"
    requires = ("auth", "organizations")
    path = "/auth/members/reinstate"

    async def handle(self, ctx: Context, user_id: UserId) -> MemberStatusResult:
        key = await _member_key(user_id)
        return await _change_status(ctx, key, MembershipStatus.ACTIVE, "member.reinstated", suspending=False)


__all__ = [
    "INVITATION_TTL",
    "AcceptInvitation",
    "CancelInvitation",
    "EditInvitation",
    "ListInvitations",
    "ResendInvitation",
    "InviteMember",
    "ListMembers",
    "ReinstateMember",
    "RemoveMember",
    "SuspendMember",
    "cancel_invitations_sent_by",
    "change_invitation_role",
    "release_invitations",
]


# How each database names the one-owner index in its refusal (`bast.database.refusal.refusal_of`): its own name
# (PostgreSQL, MariaDB, SQL Server), `table.name` (MySQL), the indexed column (SQLite: no other unique key is on it
# alone). Registered here, where the data layer may be imported (`tests/architecture/test_doors.py`); the package
# imports this module, so it is registered whenever the models are.
name_refusal(
    (ONE_OWNER_INDEX, f"memberships.{ONE_OWNER_INDEX}", "memberships.organization_id"), owner_taken_answer
)
