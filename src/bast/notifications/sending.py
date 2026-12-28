"""`notify`: tell users that something happened, on each channel the notification lists.

Inside a context (an action, a job, `bast.context()`) everything is part of it: the in-app rows are written in
its transaction and the `NOTIFICATION_CREATED` events and the mail wait for the commit (mail goes through
`bast.mail.send`, so with the `jobs` feature it is queued as a job). A rollback leaves no row, no mail and no
event. Outside any context `notify` opens a context of its own as the system actor "notifications", in the
organization it sends in (none by default), and commits it.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from enum import Enum
from inspect import isawaitable
from typing import TYPE_CHECKING, Any, Final

from sqlalchemy import Dialect, false, insert, select
from sqlalchemy.exc import IntegrityError

from bast._context import Context, context, current_context, system
from bast.database.refusal import refused_input, refusal_of
from bast.errors import BastError, ConfigurationError, InvalidInput, MissingContextError, PolicyDenied
from bast.hooks import get_hooks
from bast.models.query import BIGINT_MAX
from bast.models.values import check_row
from bast.notifications.models import InAppNotification
from bast.notifications.notification import InAppContent, MailContent, Notification

if TYPE_CHECKING:
    from bast.auth.models import User

NOTIFICATION_CREATED: Final = "bast.notifications.created"
"""The event emitted, after commit, for each in-app notification written. Its payload is
`{"id": int, "user_id": int, "organization_id": int | None, "kind": str}`: ids only, never content."""

MAX_RECIPIENTS: Final = 1000


class _Organization(Enum):
    """`notify`'s default organization: the context's (none outside a context)."""

    OF_THE_CONTEXT = "the context's organization"

    def __repr__(self) -> str:  # how the default reads in `notify`'s signature (hover help, the reference page)
        return f"<{self.value}>"


@dataclass(frozen=True)
class _Rendered:
    user: "User"
    mail: MailContent | None
    in_app: InAppContent | None


async def notify(
    recipients: "User | int | Iterable[User | int]",
    notification: Notification,
    *,
    organization: int | None | _Organization = _Organization.OF_THE_CONTEXT,
) -> None:
    """Send `notification` to `recipients`: a user, a user id, or an iterable of them.

    Ids are looked up in one query: an unknown id is `InvalidInput` and nothing is sent. Inactive and soft-deleted
    users are skipped (a soft-deleted user's id is no unknown id), repeats collapse (the first one's place is kept),
    and more than 1000 recipients is `InvalidInput` (send a bigger fan-out in chunks, from a job). No recipients
    does nothing.

    `organization` is the one the in-app rows are sent in: by default the context's, None for personal rows
    (shown in every organization), or an organization's id, which may differ from the context's (a system job
    sending in one organization). Only a system actor (or a call outside any context) may name an organization
    other than the context's: anyone else gets PolicyDenied, before anything is rendered or written. An id is a
    positive 64-bit integer (InvalidInput otherwise) and needs the `organizations` feature (ConfigurationError
    otherwise). With an organization, every in-app recipient must be a member of it, or nothing is sent:
    `InvalidInput` naming the users who are not (mail-only notifications are not checked). In a soft-deleted
    organization nothing is written or sent, on any channel, mail included, and nothing is raised: it is skipped
    as a notification with no recipients is.

    Both channels are rendered for every recipient before anything is written or sent, so a notification that
    fails to render for one user writes and sends nothing. A read-only context cannot send an in-app
    notification: ConfigurationError, refused like a write.
    """
    if organization is not _Organization.OF_THE_CONTEXT and organization is not None and not _is_id(organization):
        raise InvalidInput("organization must be an organization id (a positive 64-bit integer) or None")
    if isinstance(organization, int) and "organizations" not in get_hooks().features:
        raise ConfigurationError(
            f"organizations are not enabled in this app: cannot notify in organization {organization} "
            "(add 'organizations' to features in config/app.py, or leave organization out)"
        )
    wanted = _wanted(recipients)
    if not wanted:
        return
    ctx = _active_context()
    if ctx is not None:
        target = ctx.organization_id if organization is _Organization.OF_THE_CONTEXT else organization
        if target is not None and target != ctx.organization_id and ctx.actor.type != "system":
            raise PolicyDenied(
                f"Only a system actor may notify in another organization: this context acts in "
                f"{ctx.organization_id if ctx.organization_id is not None else 'no organization'}, not {target}"
            )
        await _notify(ctx, wanted, notification, target)
        return
    target = None if organization is _Organization.OF_THE_CONTEXT else organization
    async with context(actor=system("notifications"), org=target, label="notifications.notify") as opened:
        await _notify(opened, wanted, notification, target)


async def _notify(ctx: Context, wanted: list["User | int"], notification: Notification, organization: int | None) -> None:
    if organization is not None and await _organization_deleted(ctx, organization):
        return  # skipped on every channel, as a notification with no recipients is
    in_app = "in_app" in notification.channels
    if in_app and ctx.read_only:
        ctx.write_refused = True  # audited "failed" like any refused write
        raise ConfigurationError(f"{ctx.label} is read-only: it cannot send an in-app notification, which writes")
    users = await _users(wanted)
    if in_app and organization is not None:
        await _check_members(ctx, users, organization)
    rendered = [await _render(user, notification) for user in users]
    from bast.mail.sending import check, send

    if "mail" in notification.channels:
        for item in rendered:  # every send below must be accepted: a refusal after a row was saved would leave it behind
            if item.mail is not None:
                check(item.user.email, item.mail.subject, item.mail.text, html=item.mail.html, mailer=item.mail.mailer)

    values = [
        {
            "organization_id": organization,
            "user_id": item.user.id,
            "kind": notification.kind,
            "title": item.in_app.title,
            "body": item.in_app.body,
            "data": dict(item.in_app.data),
        }
        for item in rendered
        if item.in_app is not None
    ]
    ids = await _insert(ctx, values) if values else []
    for id, row in zip(ids, values, strict=True):
        payload: dict[str, Any] = {
            "id": id,
            "user_id": row["user_id"],
            "organization_id": organization,
            "kind": notification.kind,
        }
        ctx.emit(NOTIFICATION_CREATED, payload)
    for item in rendered:
        if item.mail is not None:
            mail = item.mail
            await send(item.user.email, mail.subject, mail.text, html=mail.html, mailer=mail.mailer)


async def _insert(ctx: Context, values: list[dict[str, Any]]) -> list[int]:
    """Insert one row per item of `values` (each for a different user) and return their ids, in order.

    Where the database returns rows from a many-row INSERT (SQLite, PostgreSQL, MariaDB, SQL Server) it is one
    statement, `INSERT ... RETURNING user_id, id` (the ORM cannot batch on SQLite: it would need the returned
    rows in insert order, which SQLite does not promise, so the user id matches each id to its row). The model
    is global and refers only to global models, so the flush-time organization rules have nothing to check; the
    session's statement hook still refuses it in a read-only context and records the write for the audit.
    Elsewhere (MySQL) the rows are added and flushed together, one INSERT each. The rows are checked against the
    model first, as `save()` does, so a wrong value has the same answer on every database. A row the database refuses
    is `InvalidInput` too, chained to nothing (the database's error holds every row's values)."""
    for row in values:
        check_row(InAppNotification, row)
    session = ctx.session
    table = InAppNotification.__table__
    try:
        if _returns_many((await session.connection()).dialect):
            result = await session.execute(insert(table).returning(table.c.user_id, table.c.id), values)
            found: dict[int, int] = {user_id: id for user_id, id in result.all()}
            return [found[row["user_id"]] for row in values]
        rows = [InAppNotification(**row) for row in values]
        session.add_all(rows)
        try:
            await session.flush()
        except BastError:
            for row in rows:
                if row in session:
                    session.expunge(row)
            raise
        return [row.id for row in rows]
    except IntegrityError as exc:  # the transaction is rolled back; the context fails as a whole
        refused = refusal_of(exc)
    # Raised outside the `except`: no __cause__ or __context__ (the IntegrityError holds every row's title, body, data).
    raise refused_input("This InAppNotification conflicts with existing data or is missing a required value", refused)


def _returns_many(dialect: Dialect) -> bool:
    """Whether `dialect` returns rows from a many-row INSERT."""
    return bool(dialect.insert_executemany_returning)


async def _organization_deleted(ctx: Context, organization: int) -> bool:
    """Whether `organization` is soft-deleted (one query by id). A notification sent in it writes and sends nothing,
    on any channel: nobody can reach its in-app rows, and mail about it would reach members of a deleted one. An
    organization that does not exist is left to the member check, as before. The same check as
    `bast.organizations.actions._open_invitation` and `_locked_open_invitation` (a missing one: deleted) and
    `bast.organizations.request._check_organization_live` (a missing one: not refused), on purpose each its own way."""
    from bast.organizations.models import Organization

    table = Organization.__table__
    statement = select(table.c.is_deleted).where(table.c.id == organization)
    return bool((await ctx.session.execute(statement)).scalar())


async def _check_members(ctx: Context, users: list["User"], organization: int) -> None:
    """Every one of `users` must be a member of `organization` (one query), or InvalidInput naming those who are not.

    A soft-deleted membership is no membership. `users` are live accounts already (`_users` leaves out soft-deleted
    users, whose memberships stay), so the users table is not read again."""
    from bast.organizations.models import Membership

    table = Membership.__table__
    ids = [user.id for user in users]
    statement = select(table.c.user_id).where(
        table.c.organization_id == organization, table.c.user_id.in_(ids), table.c.is_deleted == false()
    )
    members = set((await ctx.session.execute(statement)).scalars().all())
    outsiders = [user for user in users if user.id not in members]
    if outsiders:
        from bast.models.ids import shown_id, shown_key
        from bast.organizations.models import Organization

        # The ids a client sees: with public ids, the users' and the organization's, never a primary key.
        shown = ", ".join(str(shown_id(user)) for user in outsiders[:5])
        more = " and others" if len(outsiders) > 5 else ""
        named = await shown_key(Organization, organization)
        raise InvalidInput(
            f"User {shown}{more} is not a member of organization {named}: an in-app notification sent in "
            "an organization goes only to its members (pass organization=None to send a personal notification)"
        )


async def _render(user: "User", notification: Notification) -> _Rendered:
    mail: MailContent | None = None
    in_app: InAppContent | None = None
    if "mail" in notification.channels:
        mail = await _awaited(notification.to_mail(user), MailContent, "to_mail")
    if "in_app" in notification.channels:
        in_app = await _awaited(notification.to_in_app(user), InAppContent, "to_in_app")
    return _Rendered(user, mail, in_app)


async def _awaited[T](value: Any, kind: type[T], method: str) -> T:
    if isawaitable(value):
        value = await value
    if not isinstance(value, kind):
        raise ConfigurationError(f"{method} must return a {kind.__name__}, not {type(value).__name__}")
    return value


def _wanted(recipients: "User | int | Iterable[User | int]") -> list["User | int"]:
    """The recipients as users and ids, repeats removed (first place kept), at most `MAX_RECIPIENTS`."""
    from bast.auth.models import User

    items: Iterable[Any] = [recipients] if isinstance(recipients, User | int) else recipients
    seen: set[int] = set()
    wanted: list[User | int] = []
    for item in items:
        if isinstance(item, bool) or not isinstance(item, User | int):
            raise InvalidInput("Recipients must be users or user ids")
        key = item if isinstance(item, int) else item.id
        if key is None:  # pyright: ignore[reportUnnecessaryComparison]
            raise InvalidInput("A recipient user must be saved first (it has no id)")
        if key in seen:
            continue
        if len(wanted) == MAX_RECIPIENTS:  # the 1,001st distinct recipient: stop reading the rest
            raise InvalidInput(f"A notification goes to at most {MAX_RECIPIENTS} recipients at a time")
        seen.add(key)
        wanted.append(item)
    return wanted


async def _users(wanted: list["User | int"]) -> list["User"]:
    """The users `wanted` names that may be notified, in order; an id that is no user is InvalidInput. An
    inactive or soft-deleted user is skipped, the two alike (`account_live`): a soft-deleted user's id is still a
    user's, so it is read with the deleted rows."""
    from bast.auth.models import User, account_live

    ids = [item if isinstance(item, int) else item.id for item in wanted]
    found = {user.id: user for user in await User.with_deleted().where(id__in=ids).get()}
    missing = [id for id in ids if id not in found]
    if missing:
        shown = ", ".join(str(id) for id in missing[:5])
        raise InvalidInput(f"No user with id {shown}{' and others' if len(missing) > 5 else ''}")
    return [found[id] for id in ids if account_live(found[id])]


def _is_id(value: object) -> bool:
    """Whether `value` is an id a row can have: an int (not a bool) from 1 to the largest signed 64-bit one."""
    return isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= BIGINT_MAX


def _active_context() -> Context | None:
    try:
        return current_context()
    except MissingContextError:
        return None
