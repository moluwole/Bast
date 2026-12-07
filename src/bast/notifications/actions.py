"""The in-app notifications API (the `notifications` feature): the list, the unread count, mark one read and
mark all read, served over REST (`POST /api/notifications...`) and GraphQL (`notifications`,
`notificationsUnreadCount`, `markNotificationRead`, `markAllNotificationsRead`). Not MCP tools.

Only a user has notifications: the policy "notifications.own" refuses every other actor. A user sees their
own rows. With `organizations` on, a request also sees only the rows of the organization it acts in and the
personal ones (sent outside any organization); a request acting in no organization sees only the personal
ones. A row outside that set is `NotFound`, the same as a missing id. The model is global, so these filters
are ours (the tenancy checks do not apply), and they are written once, in `_visible`.
"""

from datetime import datetime
from typing import Annotated, Any, Final, cast

from pydantic import BaseModel, Field
from sqlalchemy import ColumnElement, CursorResult, Select, and_, func, or_, select, update

from bast._context import Actor, Context
from bast.actions import Action
from bast.auth.actions import utcnow
from bast.errors import NotFound
from bast.hooks import get_hooks
from bast.models.query import BIGINT_MAX
from bast.notifications.models import InAppNotification
from bast.policies import register_builtin

NOTIFICATIONS_READ: Final = "bast.notifications.read"
"""The event emitted, after commit, when marking read changed something. Its payload is
`{"user_id": int, "organization_id": int | None, "ids": [int]}` for one notification and
`{"user_id": int, "organization_id": int | None, "all": True}` for all of them: ids only, never content.
`organization_id` is the request's organization, the scope the marking was done in. The notifications marked
include the personal ones (no organization), which are visible in every organization, so a live-push consumer
should refresh all of the user's badges, not only that organization's."""


NotificationId = Annotated[int, Field(ge=1, le=BIGINT_MAX)]
"""A notification id (or a `before` cursor) as input: a positive 64-bit integer, like every id."""


def _own(actor: Actor, record: Any | None = None) -> bool:
    return actor.type == "user"


register_builtin("notifications.own", _own)


class NotificationOut(BaseModel):
    """One notification as its owner sees it."""

    id: int
    organization_id: int | None
    """The organization it was sent in; None for a personal notification, shown in every organization."""
    kind: str
    title: str
    body: str | None
    data: dict[str, Any]
    read: bool
    read_at: datetime | None
    created_at: datetime


class NotificationPage(BaseModel):
    """A page of notifications, newest first, and the cursor (`before`) of the next page (None at the end)."""

    items: list[NotificationOut]
    next_before: int | None


class UnreadCount(BaseModel):
    """How many unread notifications the caller has, and the id of the newest one they can see, read or not
    (None when there is none): a poll that sees either change fetches the list."""

    count: int
    latest_id: int | None


class MarkedRead(BaseModel):
    """How many notifications marking all read changed."""

    updated: int


def _user_id(ctx: Context) -> int:
    return int(cast(str, ctx.actor.id))


def _visible(ctx: Context) -> list[ColumnElement[bool]]:
    """The conditions selecting the rows the caller may see (all of the caller's own, narrowed by organization)."""
    table = InAppNotification.__table__
    conditions: list[ColumnElement[bool]] = [table.c.user_id == _user_id(ctx)]
    if "organizations" in get_hooks().features:
        personal = table.c.organization_id.is_(None)
        if ctx.organization_id is None:
            conditions.append(personal)
        else:
            conditions.append(or_(table.c.organization_id == ctx.organization_id, personal))
    return conditions


def _select(ctx: Context, *extra: ColumnElement[bool]) -> Select[Any]:
    table = InAppNotification.__table__
    return select(table).where(and_(*_visible(ctx), *extra))


def _present(row: Any) -> NotificationOut:
    return NotificationOut(
        id=row["id"],
        organization_id=row["organization_id"],
        kind=row["kind"],
        title=row["title"],
        body=row["body"],
        data=row["data"],
        read=row["read_at"] is not None,
        read_at=row["read_at"],
        created_at=row["created_at"],
    )


class ListNotifications(Action):
    """List the caller's notifications, newest first: `unread_only` hides the read ones, `limit` is the page
    size (1 to 100) and `before` is the `next_before` of the previous page."""

    name = "notifications"
    policy = "notifications.own"
    mutates = False
    requires = ("notifications",)
    path = "/notifications"

    async def handle(
        self,
        ctx: Context,
        unread_only: bool = False,
        limit: Annotated[int, Field(ge=1, le=100)] = 20,
        before: NotificationId | None = None,
    ) -> NotificationPage:
        table = InAppNotification.__table__
        extra: list[ColumnElement[bool]] = []
        if unread_only:
            extra.append(table.c.read_at.is_(None))
        if before is not None:
            extra.append(table.c.id < before)
        statement = _select(ctx, *extra).order_by(table.c.id.desc()).limit(limit + 1)
        rows = list((await ctx.session.execute(statement)).mappings().all())
        page = rows[:limit]
        return NotificationPage(
            items=[_present(row) for row in page], next_before=page[-1]["id"] if len(rows) > limit else None
        )


class UnreadNotificationCount(Action):
    """Count the caller's unread notifications and give the id of their newest one (the cheap call to poll)."""

    name = "notifications_unread_count"
    policy = "notifications.own"
    mutates = False
    requires = ("notifications",)
    path = "/notifications/unread-count"

    async def handle(self, ctx: Context) -> UnreadCount:
        table = InAppNotification.__table__
        unread = select(func.count()).select_from(table).where(and_(*_visible(ctx), table.c.read_at.is_(None)))
        # Newest first, one row: a backward scan of the (user_id, id, organization_id) index, read from the index
        # alone, that stops at the first row the organization filter lets through.
        latest = select(table.c.id).where(and_(*_visible(ctx))).order_by(table.c.id.desc()).limit(1)
        row = (await ctx.session.execute(select(unread.scalar_subquery(), latest.scalar_subquery()))).one()
        return UnreadCount(count=int(row[0]), latest_id=row[1])


class MarkNotificationRead(Action):
    """Mark one of the caller's notifications read; one already read keeps the time it was first read."""

    name = "mark_notification_read"
    policy = "notifications.own"
    requires = ("notifications",)
    path = "/notifications/read"

    async def handle(self, ctx: Context, notification_id: NotificationId) -> NotificationOut:
        table = InAppNotification.__table__
        found = (await ctx.session.execute(_select(ctx, table.c.id == notification_id))).mappings().first()
        if found is None:
            raise NotFound()
        if found["read_at"] is not None:
            return _present(found)
        now = utcnow()
        marked = await ctx.session.execute(
            update(table)
            .where(and_(*_visible(ctx), table.c.id == notification_id, table.c.read_at.is_(None)))
            .values(read_at=now)
        )
        if not cast(CursorResult[Any], marked).rowcount:  # marked read by another request in between: show its time
            return _present((await ctx.session.execute(_select(ctx, table.c.id == notification_id))).mappings().one())
        ctx.emit(
            NOTIFICATIONS_READ,
            {"user_id": _user_id(ctx), "organization_id": ctx.organization_id, "ids": [notification_id]},
        )
        return _present({**found, "read_at": now})


class MarkAllNotificationsRead(Action):
    """Mark all of the caller's unread notifications read, and say how many that was."""

    name = "mark_all_notifications_read"
    policy = "notifications.own"
    requires = ("notifications",)
    path = "/notifications/read-all"

    async def handle(self, ctx: Context) -> MarkedRead:
        table = InAppNotification.__table__
        marked = await ctx.session.execute(
            update(table).where(and_(*_visible(ctx), table.c.read_at.is_(None))).values(read_at=utcnow())
        )
        updated = cast(CursorResult[Any], marked).rowcount
        if updated:
            ctx.emit(NOTIFICATIONS_READ, {"user_id": _user_id(ctx), "organization_id": ctx.organization_id, "all": True})
        return MarkedRead(updated=updated)
