"""The `organizations` feature's models: organizations, memberships and invitations.

All are global models (no automatic `organization_id`): they are read before an organization is
known, while resolving a request. `Membership` and `Invitation` belong to an organization through
an explicit `organization` belongs-to (ruling R3); code reading them filters by it itself. None of
them is exposed through CRUD; an invitation's token hash is `hidden`.
"""

from datetime import datetime
from typing import TYPE_CHECKING, ClassVar, Final, cast

from bast.auth.models import User
from bast.errors import FieldError, InvalidInput
from bast.models.base import Model
from bast.models.fields import field
from bast.models.soft_delete import SoftDelete
from bast.models.table_schema import Index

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


ONE_OWNER_INDEX: Final = "uq_memberships_one_owner"
"""The unique index that allows one live owner per organization, with `ORGANIZATION_OWNERS=one`: over
`organization_id`, on the rows with role `owner` that are not soft-deleted, whatever their status."""

_LIVE_OWNER: Final = {
    "postgresql": "role = 'owner' AND is_deleted = false",
    "sqlite": "role = 'owner' AND is_deleted = 0",
    "mysql": "role = 'owner' AND is_deleted = 0",
    "mariadb": "role = 'owner' AND is_deleted = 0",
    "mssql": "role = 'owner' AND is_deleted = 0",
}


OWNER_TAKEN: Final = "This organization already has an owner"


async def check_owner_free(organization_id: int, *, besides: int | None = None, field: str = "role") -> None:
    """With `ORGANIZATION_OWNERS=one`, refuse (`InvalidInput`, detail `owner_taken` on `field`) when the organization
    already has a live owner membership other than the one with id `besides`: as `uq_memberships_one_owner` counts
    them, any row with role `owner` that is not soft-deleted, whatever its status or its user's. Nothing with "many".
    One read. The way Bast's writes refuse a second owner before the database does."""
    from bast._context import current_context
    from bast.models import registry

    if registry.configured_organization_owners() != "one":
        return
    # Not flushed first: a row whose role was just set to owner would otherwise meet the index before the check.
    with current_context().session.no_autoflush:
        owners = await (
            Membership.with_deleted().where(organization_id=organization_id, role="owner", is_deleted=False).get()
        )
    if any(owner.id != besides for owner in owners):
        raise InvalidInput(OWNER_TAKEN, details={field: FieldError(code="owner_taken", message=OWNER_TAKEN)})


def owner_taken_answer() -> InvalidInput | None:
    """The answer to a write the one-owner index refused (a race past `check_owner_free`); None with "many"."""
    from bast.models import registry

    if registry.configured_organization_owners() != "one":
        return None
    return InvalidInput(OWNER_TAKEN, details={"role": FieldError(code="owner_taken", message=OWNER_TAKEN)})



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
    as a fresh add would set it (`bast.organizations.add_member`)."""

    user: User
    user_id: int
    organization: Organization
    organization_id: int
    role: str = field(max_length=64)
    status: str = field(default=MembershipStatus.ACTIVE, max_length=32, read_only=True)

    _bast_unique_together: ClassVar[tuple[tuple[str, ...], ...]] = (("user_id", "organization_id"),)
    _bast_server_defaults: ClassVar[dict[str, str]] = {"status": MembershipStatus.ACTIVE}
    _bast_one_owner_index: ClassVar[Index] = Index("organization_id", unique=True, where=_LIVE_OWNER, name=ONE_OWNER_INDEX)

    class Meta:
        global_model = True
        requires = ("organizations",)

    async def save(self) -> None:
        """Save as any model does, but a new membership for a user who already has a row in the organization, removed
        (soft-deleted) or live, is refused before anything is written: the unique key would refuse the insert and fail
        the whole context. Add members with `add_member`, which restores a removed row and leaves a live one as it
        is. The message reaches API clients, so it names no function, and it is one message either way, so a client
        cannot tell a removed member from a live one by it. One read, only for a new row. With
        `ORGANIZATION_OWNERS=one`, a live owner row beside another live owner is refused (`check_owner_free`): one
        more read, only for an owner row."""
        if self.role == "owner" and not self.is_deleted:
            await check_owner_free(self.organization_id, besides=cast("int | None", self.id))
        if cast("int | None", self.id) is None:  # unsaved: no id until the insert
            existing = await (
                Membership.with_deleted().where(user_id=self.user_id, organization_id=self.organization_id).first()
            )
            if existing is not None:
                refused = "This user already has a membership in this organization."
                raise InvalidInput(refused, details={"user_id": FieldError(code="already_member", message=refused)})
        await super().save()

    async def _bast_soft_deleted(self, ctx: "Context") -> None:
        """Run by `save()` when this membership is flagged soft-deleted, in the same transaction: delete the
        member's personal MCP tokens and OAuth connections in this organization (with `mcp`, `oauth`), cancel the
        unaccepted invitations here to
        the member's address and the ones the member sent (`bast.organizations.actions._cancel_invitations`, as
        `remove_member` does), and emit "member.removed" (`organization_id`, `user_id`, `role`), so realtime
        re-checks their connections there at once, as for a removal. A restore revives no token
        (`_bast_restored`) and no invitation (they are deleted)."""
        from bast.hooks import get_hooks
        from bast.organizations.actions import _cancel_member_invitations  # pyright: ignore[reportPrivateUsage]

        if "mcp" in get_hooks().features:
            from bast.mcp.tokens import delete_user_tokens  # only apps with the `mcp` feature have the table

            await delete_user_tokens(ctx, self.user_id, self.organization_id)
        if "oauth" in get_hooks().features:
            from bast.oauth.accounts import delete_user_connections  # only apps with the `oauth` feature have the tables

            await delete_user_connections(ctx, self.user_id, self.organization_id)
        await _cancel_member_invitations(ctx, self.organization_id, self.user_id)
        ctx.emit("member.removed", {"organization_id": self.organization_id, "user_id": self.user_id, "role": self.role})

    async def _bast_restored(self, ctx: "Context") -> None:
        """Run by `save()` when this membership is flagged live again, in the same transaction: delete the member's
        personal MCP tokens and OAuth connections in this organization (with `mcp`, `oauth`) and cancel the unaccepted
        invitations here to and from
        the member, as the soft delete does, and set the join date (`created_at`) to now, so a membership flagged
        deleted without the hook (by raw SQL) comes back with no old token or invitation working (a token minted
        before the join date is refused, `bast.mcp.tokens`)."""
        from datetime import UTC, datetime

        from bast.hooks import get_hooks
        from bast.organizations.actions import _cancel_member_invitations  # pyright: ignore[reportPrivateUsage]

        if "mcp" in get_hooks().features:
            from bast.mcp.tokens import delete_user_tokens  # only apps with the `mcp` feature have the table

            await delete_user_tokens(ctx, self.user_id, self.organization_id)
        if "oauth" in get_hooks().features:
            from bast.oauth.accounts import delete_user_connections  # only apps with the `oauth` feature have the tables

            await delete_user_connections(ctx, self.user_id, self.organization_id)
        await _cancel_member_invitations(ctx, self.organization_id, self.user_id)
        self.created_at = datetime.now(UTC)
        await self.save()


class DeliveryStatus:
    """Where an invitation's mail is (`Invitation.delivery_status`).

    - `HELD`: not delivered yet: the app's `hold` hook kept it back until `release_invitations`, or a delivery
      refused it (`delivery_failure` says why) and the next release tries again.
    - `QUEUED`: handed over to the mail; its receipt has not come back.
    - `SENT`: the provider accepted the mail (rows from before the column read `sent`).
    - `FAILED`: the mail failed for good (`delivery_failure` `mail`): an Owner can resend it."""

    HELD: Final = "held"
    QUEUED: Final = "queued"
    SENT: Final = "sent"
    FAILED: Final = "failed"


class Invitation(Model):
    """An invitation to join an organization with a role; only the sha256 hex of the token is stored.

    Its mail's state is `delivery_status` (`DeliveryStatus`), with `delivery_failure` (`mail`, `stale` as
    `ListInvitations` shows it, `owner_taken` for a held owner invitation a release found with
    `ORGANIZATION_OWNERS=one` and an owner already, or an app's `DeliveryRefused` reason). `deliveries` counts the tokens minted so far:
    each delivery mints a new one (the old link stops working) and its receipt carries the count, so a receipt for
    an older delivery changes nothing. `expires_at` is NULL until the mail is handed over (held), or until it is sent
    (`INVITATION_EXPIRY_STARTS=sent`); an invitation with no expiry cannot be accepted."""

    organization: Organization
    organization_id: int
    email: str
    role: str = field(max_length=64)
    token_hash: str = field(unique=True, hidden=True, max_length=64)
    expires_at: datetime | None = None
    accepted_at: datetime | None = None
    delivery_status: str = field(default=DeliveryStatus.SENT, max_length=16, read_only=True)
    delivery_failure: str | None = field(default=None, max_length=64, read_only=True)
    deliveries: int = field(default=0, hidden=True, read_only=True)
    last_delivered_at: datetime | None = field(default=None, read_only=True)
    sent_at: datetime | None = field(default=None, read_only=True)
    cancelled_at: datetime | None = field(default=None, read_only=True)
    invited_by_id: int | None = field(default=None, hidden=True, read_only=True)
    """The user who sent it or, once it was edited, who edited it last, so removing them from the organization cancels it (NULL: sent by an API key or
    another caller with no user id, or from before the column). A plain column, not a foreign key, as
    `AuditEntry.actor_id` is: a record of who acted, which never blocks deleting that user."""

    _bast_server_defaults: ClassVar[dict[str, str]] = {"delivery_status": DeliveryStatus.SENT, "deliveries": "0"}

    class Meta:
        global_model = True
        requires = ("organizations",)
