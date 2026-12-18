"""The `organizations` feature's built-in actions: inviting, accepting invitations, listing, suspending, reinstating
and removing members.

Like the account flows of `bast.auth.actions` they are ordinary actions (validation, policy, audit
with secrets redacted, events). Invitation tokens appear only in mail; the database stores their
sha256 hashes.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, ClassVar, Final, cast

from sqlalchemy import ColumnElement, CursorResult, delete, false, func, or_, select, true, update

from bast._context import Actor, Context, child_context
from bast.actions import Action, ExtraInput, extra_of, override_of
from bast.auth.actions import (
    MIN_PASSWORD_LENGTH,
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
    locked_by_hash,
    locked_user,
    require_organization,
    user_id_of,
    utcnow,
    verify_password_async,
)
from bast.auth.models import User, account_live
from bast.auth.tokens import hash_token, new_opaque_token
from bast.database.dialect import for_update
from bast.errors import Busy, ConfigurationError, InvalidInput, NotFound, PolicyDenied
from bast.hooks import get_hooks
from bast.models.base import Model
from bast.models.ids import key_of, shown_column, shown_id, shown_key, shown_value
from bast.models.on_delete import run_actions_before_delete
from bast.organizations.models import Invitation, Membership, MembershipStatus, Organization
from bast.settings import get_settings

INVITATION_TTL: Final = timedelta(days=7)


@dataclass(frozen=True)
class InvitationDraft:
    """The invitation `InviteMember` is about to save, as its `check` hook sees it."""

    organization_id: int
    email: str
    role: str
    invited_by_id: int | None
    """The inviting user's id; None for an API key, an agent or the system."""


class InviteMember(Action):
    """Invite someone by email to join the current organization with a role (the invitation lasts 7 days)."""

    __bast_switch__ = "invite_member"
    __bast_hooks__: ClassVar[tuple[str, ...]] = ("check", "created")
    policy = "members.invite"
    requires = ("auth", "organizations", "mail")
    path = "/auth/invitations"

    async def check(self, ctx: Context, draft: InvitationDraft, extra: ExtraInput) -> None:
        """Hook: after Bast's checks, before the invitation is saved, with the organization row locked. Raise a
        refusal (`InvalidInput`, `PolicyDenied`, `NotFound`, `Busy`) to refuse the invitation; nothing is saved."""

    async def created(self, ctx: Context, invitation: Invitation, extra: ExtraInput) -> None:
        """Hook: after the invitation is saved, before its mail, in the same transaction (write the app's own rows
        for it here). A refusal rolls everything back, and no mail goes out."""

    async def handle(self, ctx: Context, email: Email, role: Role) -> dict[str, Any]:
        organization_id = require_organization(ctx)
        check_grantable(ctx, role)
        # The hooks run only for an app's override (`override=True`); the built-in itself runs none.
        hooked = override_of(type(self)) is not None
        extra = extra_of(self)
        if hooked:
            # Locked for the hooks: an app's seat count, say, is read and written under it.
            organization = await _locked_organization(ctx, organization_id)
            draft = InvitationDraft(
                organization_id=organization_id, email=email, role=role, invited_by_id=user_id_of(ctx.actor)
            )
            await self.check(ctx, draft, extra)
        else:
            organization = await Organization.find_or_fail(organization_id)
        plaintext, token_hash = new_opaque_token()
        invitation = Invitation(
            organization_id=organization_id,
            email=email,
            role=role,
            token_hash=token_hash,
            expires_at=utcnow() + INVITATION_TTL,
            # None for an API key, agent or system caller: only the email match cancels it.
            invited_by_id=user_id_of(ctx.actor),
        )
        await invitation.save()
        if hooked:
            await self.created(ctx, invitation, extra)
        body = (
            f"You have been invited to join {organization.name} as {role}. To accept, use this invitation\n"
            f"token: {plaintext}\n\nIt expires in 7 days."
        )
        from bast.mail import send  # only apps with the `mail` feature serve this action

        await send(email, f"You are invited to join {organization.name}", body)
        return {
            "id": shown_id(invitation),
            "email": email,
            "role": role,
            "expires_at": invitation.expires_at.isoformat(),
        }


async def _proven(ctx: Context, user: User, password: str | None) -> User:
    """`user` (current) once the caller has proven control of it; InvalidInput on `password` otherwise.

    Signed in as the account is proof; only a user actor is a session (an API key, an agent or the system is
    no one's sign-in), and being signed in as another account is not. Otherwise the account's password is.
    As in Login, the user row is then locked and the password counts only if the locked row still has the
    hash just verified and is still active: a password reset (or a deactivation) committed during the slow
    verification means the password no longer proves anything. A session is re-checked the same way: the
    account deactivated meanwhile is refused (as missing proof). The invitation row is already locked, so the
    user row is locked last, as on every other path."""
    missing = InvalidInput(
        "This invitation is for an existing account: sign in as that account, or send its password",
        details={"password": "Sign in as the invited account, or send its password"},
    )
    if user_id_of(ctx.actor) == user.id:
        signed_in = await locked_user(ctx, user.id)
        if signed_in is None or not account_live(signed_in):
            raise missing
        return signed_in
    if password is None:
        raise missing
    verified_hash = user.password_hash
    incorrect = InvalidInput("Incorrect password", details={"password": "Incorrect password"})
    if not await verify_password_async(password, verified_hash):
        raise incorrect
    locked = await locked_user(ctx, user.id)
    if locked is None or locked.password_hash != verified_hash or not account_live(locked):
        raise incorrect
    return locked


async def _spend(ctx: Context, invitation: Invitation, now: datetime) -> None:
    """Mark `invitation` accepted, only if it still is not: before anything else is written.

    The row lock makes a concurrent accept wait and then read the invitation as accepted; this guard covers
    databases without row locks (SQLite), where the loser is refused here and writes nothing (as ConfirmEmail
    spends its link)."""
    table = Invitation.__table__
    spent = await ctx.session.execute(
        update(table).where(table.c.id == invitation.id, table.c.accepted_at.is_(None)).values(accepted_at=now)
    )
    if cast(CursorResult[Any], spent).rowcount != 1:
        raise InvalidInput("Invalid or expired invitation", details={"token": "Invalid or expired"})


async def _organization_deleted(ctx: Context, organization_id: int) -> bool:
    """Whether the organization is soft-deleted (or gone): an invitation into it is refused as an invalid one, so
    nothing tells a deleted organization apart. One unlocked read, after the invitation's own lock: joined into the
    locking statement, InnoDB would lock the organization row too. The same read as
    `bast.notifications.sending._organization_deleted` and `bast.organizations.request._check_organization_live`,
    which leave a missing organization to later checks instead."""
    table = Organization.__table__
    found = await ctx.session.execute(select(table.c.is_deleted).where(table.c.id == organization_id))
    deleted = found.scalar_one_or_none()
    return deleted is None or bool(deleted)


async def restore_membership(user_id: int, organization_id: int, role: str) -> tuple[Membership, bool]:
    """The user's membership in the organization, made if they have none: `(membership, changed)`.

    - None: a new membership with `role`, `active`.
    - A soft-deleted one (a member removed under `DELETE_MODE=soft`): that row, restored as a fresh add sets it,
      with `role`, `active` (a suspension before the removal does not come back) and joined now (`created_at`, set by
      the restore itself), so a personal MCP token minted under the old membership stays cut off (`mcp.tokens`).
      Restoring is needed: the (user, organization) unique key refuses a second row.
    - A live one: unchanged, and `changed` is False (the caller decides what a live member's re-add does)."""
    existing = await Membership.with_deleted().where(user_id=user_id, organization_id=organization_id).first()
    if existing is None:
        membership = Membership(user_id=user_id, organization_id=organization_id, role=role)
        await membership.save()
        return membership, True
    if not existing.is_deleted:
        return existing, False
    existing.role = role
    existing.status = MembershipStatus.ACTIVE
    await existing.restore()  # sets `created_at` to now (`Membership._bast_restored`)
    return existing, True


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
    ) -> dict[str, Any]:
        # `password` is the account's password: set for an account this creates (the minimum length applies only
        # then), checked for an existing one (which may predate the minimum).
        invitation = await locked_by_hash(ctx, Invitation, hash_token(token))
        now = utcnow()
        if (
            invitation is None
            or invitation.accepted_at is not None
            or invitation.expires_at <= now
            or await _organization_deleted(ctx, invitation.organization_id)
        ):
            raise InvalidInput("Invalid or expired invitation", details={"token": "Invalid or expired"})
        # A soft-deleted account's too: its address is still its own, and it is refused as an inactive one is.
        user = await email_holder(invitation.email)
        if user is not None and not account_live(user):
            raise InvalidInput("This account is disabled", details={"token": "Account disabled"})
        if user is not None:
            user = await _proven(ctx, user, password)
            created = False
        else:
            if password is None or name is None:
                given = (("password", password), ("name", name))
                missing = {field: "Required to create the account" for field, value in given if value is None}
                raise InvalidInput("A password and a name are needed to create the account", details=missing)
            if len(password) < MIN_PASSWORD_LENGTH:
                raise InvalidInput(
                    f"The password must be at least {MIN_PASSWORD_LENGTH} characters",
                    details={"password": f"Must be at least {MIN_PASSWORD_LENGTH} characters"},
                )
            # The invitation was mailed to this address and its token presented: the address is proven, and the
            # account is made with it (saved once the invitation is spent; hashed before, off the write lock).
            user = User(
                email=invitation.email, password_hash=await hash_new_password(password), name=name, email_verified=True
            )
            created = True
        # The hooks run only for an app's override (`override=True`); the built-in itself runs none.
        hooked = override_of(type(self)) is not None
        extra = extra_of(self)
        if hooked:
            await self.check(ctx, invitation, user, extra)
            if created:
                await self.new_account(ctx, invitation, user, extra)
        # Spent before anything else is written: a concurrent accept that lost is refused here.
        await _spend(ctx, invitation, now)
        if created:
            await user.save()
        organization_id = invitation.organization_id
        membership, _ = await restore_membership(user.id, organization_id, invitation.role)
        if hooked:
            await _run_accepted(self, ctx, invitation, user, membership, extra)
        return {"ok": True, "organization_id": await shown_key(Organization, organization_id)}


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

    async def handle(self, ctx: Context) -> list[dict[str, Any]]:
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
        "An organization must keep at least one owner", details={"user_id": "The last owner cannot be removed"}
    )


def _check_may_remove_owner(ctx: Context) -> None:
    if not ctx.actor.has_role("owner"):
        raise PolicyDenied("Only an owner can remove an owner")


async def _delete_membership(ctx: Context, membership: Membership) -> None:
    """Delete this membership; NotFound (rolling the action back) unless exactly this row went.

    The row lock of `_locked_membership` makes a concurrent removal wait and then find the membership gone
    on databases with row locks; this guard covers those without (SQLite), where every racer read the row
    and only the first delete removes it. The role is matched too: ids are never reused, so this covers a
    role changed in place on the same row (by `users:grant --organization`, or an owner demoted concurrently), which
    is never deleted on the strength of the role that was checked."""
    table = Membership.__table__
    await run_actions_before_delete(ctx.session, Membership, [membership.id])  # the row is locked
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


async def _delete_by_id(ctx: Context, table: Any, ids: list[int], *guards: ColumnElement[bool]) -> None:
    """Delete these rows of `table` by primary key, REVOKE_BATCH to a statement (SQL Server takes at most
    2100 parameters), and only those that still meet every guard: the ids were read without a lock, so a
    guard re-asserts what the read selected on (as `_revoke_refresh_tokens` re-asserts `revoked_at`).

    A table whose model has referrers (an app's tenant row linking to an invitation, say) first has the rows that
    still meet the guards read again, and its referrers' `on_delete` actions run for them where the database does
    not run them (`run_actions_before_delete`). Not locked: removing and suspending a member call this holding
    their locked membership row, and locking invitations after it would invert the invitation, then membership
    order `AcceptInvitation` takes; an account's soft delete or restore (`cancel_sent_invitations`) takes no lock
    either. An invitation accepted between the read and the delete stays, its links emptied (`set_null`) where
    Bast runs the action, which fails closed; the database's own action runs only with the DELETE."""
    model = next((each for each in (Invitation, Membership) if each.__table__ is table), None)
    for start in range(0, len(ids), REVOKE_BATCH):
        chunk = ids[start : start + REVOKE_BATCH]
        if model is not None and model.__bast__.referrers:
            still = await ctx.session.execute(select(table.c.id).where(table.c.id.in_(chunk), *guards))
            chunk = list(still.scalars().all())
            await run_actions_before_delete(ctx.session, model, chunk)
            if not chunk:
                continue
        await ctx.session.execute(delete(table).where(table.c.id.in_(chunk), *guards))


async def cancel_sent_invitations(ctx: Context, user_id: int) -> None:
    """Delete the unaccepted invitations `user_id` sent, in every organization (expired or not); accepted ones are
    history and stay. Run when the user is soft-deleted or restored (`bast.auth.actions.revoke_deleted_account`):
    an invitation they handed out, to another mailbox of theirs say, is a way back in, so it is revoked with their
    credentials and a restore does not bring it back. Read by id, then deleted by id, as `_cancel_invitations`."""
    table = Invitation.__table__
    found = await ctx.session.execute(
        select(table.c.id)
        .where(table.c.invited_by_id == user_id, table.c.accepted_at.is_(None))
        .order_by(table.c.id)
    )
    await _delete_by_id(ctx, table, list(found.scalars().all()), table.c.accepted_at.is_(None))


async def _cancel_member_invitations(ctx: Context, organization_id: int, user_id: int) -> None:
    """`_cancel_invitations` for a member, by id: their address is read first (one query). The membership hooks
    (`Membership._bast_soft_deleted`, `_bast_restored`) call it, so the models module needs no query of its own."""
    users = User.__table__
    email = (await ctx.session.execute(select(users.c.email).where(users.c.id == user_id))).scalar_one()
    await _cancel_invitations(ctx, organization_id, email, user_id)


async def _cancel_invitations(ctx: Context, organization_id: int, email: str, user_id: int) -> None:
    """Delete the unaccepted invitations in this organization (expired or not) that are to `email` or that
    `user_id` sent, to any address; accepted ones are history and stay. Removing someone so cancels both
    the ways back in they hold (an invitation to their mailbox) and the ones they handed out (to another
    mailbox of theirs, say). An invitation with no recorded inviter (an API key's, or one from before
    `invited_by_id`) is cancelled only if it is to `email`.

    The ids are read first and the delete goes by id, as `_revoke_refresh_tokens` does: a DELETE filtered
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
        )
        .order_by(table.c.id)
    )
    # Still unaccepted at the delete: one accepted since the ids were read is history, and stays.
    await _delete_by_id(ctx, table, list(found.scalars().all()), table.c.accepted_at.is_(None))


async def _cancel_sent_invitations(ctx: Context, organization_id: int, user_id: int) -> None:
    """Delete the unaccepted invitations in this organization that `user_id` sent (by id, as `_cancel_invitations`
    does): suspending someone takes away the ways back in they handed out, to another mailbox of theirs, say.
    Those to their own address stay: accepting one never changes an existing membership's status."""
    table = Invitation.__table__
    found = await ctx.session.execute(
        select(table.c.id)
        .where(table.c.organization_id == organization_id, table.c.invited_by_id == user_id, table.c.accepted_at.is_(None))
        .order_by(table.c.id)
    )
    await _delete_by_id(ctx, table, list(found.scalars().all()), table.c.accepted_at.is_(None))


async def _delete_mcp_tokens(ctx: Context, organization_id: int, user_id: int) -> None:
    """Delete the user's personal MCP tokens in this organization (by id, as `_cancel_invitations` does).

    They stopped working with the membership; deleting them stops them counting against
    MCP_TOKEN_MAX_PER_USER and frees their names if the person is invited back."""
    from bast.mcp.tokens import delete_user_tokens  # only apps with the `mcp` feature have the table

    await delete_user_tokens(ctx, user_id, organization_id)


class RemoveMember(Action):
    """Remove a member from the current organization. Owners can remove anyone and admins anyone but an
    owner; no user can remove themselves. An API key with the owner or admin role may too, by the same
    rules (it has no user id, so the rule about yourself does not apply to it).

    The membership is deleted (hard by default; soft-deleted under `DELETE_MODE=soft`, as `delete()` does, in which
    case re-adding the member restores the row, `restore_membership`), which is the whole cut-off: every request,
    queued job attempt and personal MCP token call re-reads it, and refuses a soft-deleted one as a missing one,
    so the person loses access to this organization from their next one, with no sign-out; one already running
    finishes with the old role. Their account, sessions and other
    memberships are untouched, and so are the organization's API keys. Their personal MCP tokens here are
    deleted, and so are the unaccepted invitations here to their current email address and those they sent
    themselves, to any address (`_cancel_invitations`); accepted ones stay, as history. An invitation with
    no recorded inviter (an API key's, or one sent before invitations recorded it) is cancelled only if it
    is to their address, so one they sent before the upgrade, or one an API key sent, stays valid until it
    expires (INVITATION_TTL). Someone who is not a member of this organization (or does not exist) is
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

    async def handle(self, ctx: Context, user_id: UserId) -> dict[str, Any]:
        organization_id = require_organization(ctx)
        found = await key_of(User, user_id)
        if found is None:  # no such user: the answer of a user who is not a member
            raise NotFound("Member not found")
        user_id = found
        if user_id_of(ctx.actor) == user_id:
            raise InvalidInput(
                "You cannot remove yourself from the organization",
                details={"user_id": "You cannot remove yourself"},
            )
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
        if not soft:  # a soft delete's hook (`Membership._bast_soft_deleted`) did all three
            await _cancel_member_invitations(ctx, organization_id, user_id)
            if "mcp" in get_hooks().features:
                await _delete_mcp_tokens(ctx, organization_id, user_id)
            # The membership is gone and the audit entry records only `user_id`: the event keeps the role removed.
            ctx.emit("member.removed", {"organization_id": organization_id, "user_id": user_id, "role": membership.role})
        return {"ok": True, "user_id": await shown_key(User, user_id)}


async def _change_status(ctx: Context, user_id: int, status: str, event: str, *, suspending: bool) -> dict[str, Any]:
    """Set `user_id`'s membership in this organization to `status`, emitting `event` if it changed.

    Found as `RemoveMember` finds it (`_scoped_membership`: someone who is not a member here is "Member not found"),
    then locked by primary key (`_locked_membership`), so the owner rule is checked on the row as it is now: an
    owner made one since the first read is still refused. Owners are never suspended, so the owner rows are
    never locked here and the last-owner rule of `RemoveMember` cannot be broken."""
    organization_id = require_organization(ctx)
    scoped = await _scoped_membership(ctx, organization_id, user_id)
    membership = None if scoped is None else await _locked_membership(ctx, organization_id, user_id, scoped[0])
    if membership is None:
        raise NotFound("Member not found")
    if suspending and membership.role == "owner":
        raise InvalidInput("An owner cannot be suspended", details={"user_id": "An owner cannot be suspended"})
    if suspending:  # every time, so a suspension made another way first is closed off too
        await _cancel_sent_invitations(ctx, organization_id, user_id)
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

    Owners and admins may suspend anyone but an owner (an owner cannot be suspended, by anyone: there is no
    demotion action, and it keeps an organization from losing its last active owner), and no user can suspend
    themselves. An API key with the owner or admin role may too. Someone who is not a member here is "Member not
    found". Suspending a suspended member succeeds and changes nothing.

    The unaccepted invitations they sent in this organization, to any address, are cancelled
    (`_cancel_sent_invitations`), so they cannot come back in as another account; reinstating them does not
    restore those. API keys stay: they record no creator (revoke any the person knew).

    Emits "member.suspended" (`organization_id`, `user_id`, `role`): with the `realtime` feature, every process
    re-checks that member's open connections in the organization at once, which closes them (4442). A request or
    job already running finishes as it started."""

    __bast_switch__ = "suspend_member"
    policy = "members.manage"
    requires = ("auth", "organizations")
    path = "/auth/members/suspend"

    async def handle(self, ctx: Context, user_id: UserId) -> dict[str, Any]:
        key = await _member_key(user_id)
        if user_id_of(ctx.actor) == key:
            raise InvalidInput("You cannot suspend yourself", details={"user_id": "You cannot suspend yourself"})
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

    async def handle(self, ctx: Context, user_id: UserId) -> dict[str, Any]:
        key = await _member_key(user_id)
        return await _change_status(ctx, key, MembershipStatus.ACTIVE, "member.reinstated", suspending=False)


__all__ = [
    "INVITATION_TTL",
    "AcceptInvitation",
    "InviteMember",
    "ListMembers",
    "ReinstateMember",
    "RemoveMember",
    "SuspendMember",
]
