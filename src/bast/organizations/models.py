"""The `organizations` feature's models: organizations, memberships and invitations.

All are global models (no automatic `organization_id`): they are read before an organization is
known, while resolving a request. `Membership` and `Invitation` belong to an organization through
an explicit `organization` belongs-to (ruling R3); code reading them filters by it itself. None of
them is exposed through CRUD; an invitation's token hash is `hidden`.
"""

from datetime import datetime
from typing import TYPE_CHECKING, ClassVar, Final

from bast.auth.models import User
from bast.models.base import Model
from bast.models.fields import field
from bast.models.soft_delete import SoftDelete

if TYPE_CHECKING:
    from bast._context import Context


class Organization(SoftDelete):
    """A tenant: every tenant model's rows belong to one organization. A `SoftDelete` model: a soft-deleted
    organization's slug stays taken until `force_delete()` removes the row.

    A soft-deleted organization is refused at once wherever one is acted in (`bast.organizations.request`): its
    members and API keys get the configured `ORGANIZATION_REFUSAL`, so its tenant rows are unreachable through
    every door; the scheduler queues no per-organization fire for it, and the job runner refuses its queued jobs.
    Its soft delete revokes nothing, so restoring it brings back its memberships and API keys as they were; it closes
    the realtime connections acting in it at once (`_bast_soft_deleted`)."""

    name: str
    slug: str = field(unique=True, max_length=100)

    class Meta:
        global_model = True
        requires = ("organizations",)

    async def _bast_soft_deleted(self, ctx: "Context") -> None:
        """Run by `save()` when this organization is flagged soft-deleted, in the same transaction: emit
        "organization.deleted" (`organization_id`), so that after the commit realtime re-checks every connection
        acting in it at once (one message for the organization, not one per member) and closes them (4442). It
        revokes nothing: a restore runs no hook, and its members and API keys act again."""
        ctx.emit("organization.deleted", {"organization_id": self.id})


class MembershipStatus:
    """The statuses Bast gives a membership (`Membership.status`). Only `ACTIVE` lets a member act: any other
    value, an app's own included, is refused as no membership is."""

    ACTIVE: Final = "active"
    SUSPENDED: Final = "suspended"


class Membership(SoftDelete):
    """A user's role in one organization (one membership per user and organization), and its status.

    Only an `active` membership lets the user act in the organization (`MembershipStatus`): a suspended one,
    or one with any other status, is refused exactly as no membership is, on every door. The column's
    database default is `'active'` too, so a migration adding it to a table with rows makes them active.
    A `SoftDelete` model: its `_bast_server_defaults` are merged with the mixin's (`is_deleted`). A soft-deleted
    membership is refused as no membership is, from the next request on (`bast.organizations.request`), and the
    reads that list or count members leave it out, as they leave out the memberships of a soft-deleted user.
    Soft-deleting one revokes the member's MCP tokens in the organization and closes their realtime connections
    there (`_bast_soft_deleted`); restoring it deletes them again and sets the join date to now (`_bast_restored`), so
    no token comes back however the delete was done. Re-adding a member restores their soft-deleted row
    as a fresh add would set it (`bast.organizations.actions.restore_membership`)."""

    user: User
    user_id: int
    organization: Organization
    organization_id: int
    role: str = field(max_length=64)
    status: str = field(default=MembershipStatus.ACTIVE, max_length=32, read_only=True)

    _bast_unique_together: ClassVar[tuple[tuple[str, ...], ...]] = (("user_id", "organization_id"),)
    _bast_server_defaults: ClassVar[dict[str, str]] = {"status": MembershipStatus.ACTIVE}

    class Meta:
        global_model = True
        requires = ("organizations",)

    async def _bast_soft_deleted(self, ctx: "Context") -> None:
        """Run by `save()` when this membership is flagged soft-deleted, in the same transaction: delete the
        member's personal MCP tokens in this organization (with `mcp`), cancel the unaccepted invitations here to
        the member's address and the ones the member sent (`bast.organizations.actions._cancel_invitations`, as
        `remove_member` does), and emit "member.removed" (`organization_id`, `user_id`, `role`), so realtime
        re-checks their connections there at once, as for a removal. A restore revives no token
        (`_bast_restored`) and no invitation (they are deleted)."""
        from sqlalchemy import select

        from bast.hooks import get_hooks
        from bast.organizations.actions import _cancel_invitations  # pyright: ignore[reportPrivateUsage]

        if "mcp" in get_hooks().features:
            from bast.mcp.tokens import delete_user_tokens  # only apps with the `mcp` feature have the table

            await delete_user_tokens(ctx, self.user_id, self.organization_id)
        users = User.__table__
        email = (await ctx.session.execute(select(users.c.email).where(users.c.id == self.user_id))).scalar_one()
        await _cancel_invitations(ctx, self.organization_id, email, self.user_id)
        ctx.emit("member.removed", {"organization_id": self.organization_id, "user_id": self.user_id, "role": self.role})

    async def _bast_restored(self, ctx: "Context") -> None:
        """Run by `save()` when this membership is flagged live again, in the same transaction: delete the member's
        personal MCP tokens in this organization (with `mcp`) and cancel the unaccepted invitations here to and from
        the member, as the soft delete does, and set the join date (`created_at`) to now, so a membership flagged
        deleted without the hook (by raw SQL) comes back with no old token or invitation working (a token minted
        before the join date is refused, `bast.mcp.tokens`)."""
        from datetime import UTC, datetime

        from sqlalchemy import select

        from bast.hooks import get_hooks
        from bast.organizations.actions import _cancel_invitations  # pyright: ignore[reportPrivateUsage]

        if "mcp" in get_hooks().features:
            from bast.mcp.tokens import delete_user_tokens  # only apps with the `mcp` feature have the table

            await delete_user_tokens(ctx, self.user_id, self.organization_id)
        users = User.__table__
        email = (await ctx.session.execute(select(users.c.email).where(users.c.id == self.user_id))).scalar_one()
        await _cancel_invitations(ctx, self.organization_id, email, self.user_id)
        self.created_at = datetime.now(UTC)
        await self.save()


class Invitation(Model):
    """An invitation to join an organization with a role; only the sha256 hex of the token is stored."""

    organization: Organization
    organization_id: int
    email: str
    role: str = field(max_length=64)
    token_hash: str = field(unique=True, hidden=True, max_length=64)
    expires_at: datetime
    accepted_at: datetime | None = None
    invited_by_id: int | None = field(default=None, hidden=True, read_only=True)
    """The user who sent it, so removing them from the organization cancels it (NULL: sent by an API key or
    another caller with no user id, or from before the column). A plain column, not a foreign key, as
    `AuditEntry.actor_id` is: a record of who acted, which never blocks deleting that user."""

    class Meta:
        global_model = True
        requires = ("organizations",)
