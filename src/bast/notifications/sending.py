"""`notify`: tell users that something happened, on each channel the notification lists.

Inside a context (an action, a job, `bast.context()`) everything is part of it: the in-app rows are written in
its transaction and the `NOTIFICATION_CREATED` events and the mail wait for the commit (mail goes through
`bast.mail.send`, so with the `jobs` feature it is queued as a job). A rollback leaves no row, no mail and no
event. Outside any context `notify` opens a context of its own as the system actor "notifications", in no
organization, and commits it.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from inspect import isawaitable
from typing import TYPE_CHECKING, Any, Final

from bast._context import Context, context, current_context, system
from bast.errors import ConfigurationError, InvalidInput, MissingContextError
from bast.notifications.models import InAppNotification
from bast.notifications.notification import InAppContent, MailContent, Notification

if TYPE_CHECKING:
    from bast.auth.models import User

NOTIFICATION_CREATED: Final = "bast.notifications.created"
"""The event emitted, after commit, for each in-app notification written. Its payload is
`{"id": int, "user_id": int, "organization_id": int | None, "kind": str}`: ids only, never content."""

MAX_RECIPIENTS: Final = 1000


@dataclass(frozen=True)
class _Rendered:
    user: "User"
    mail: MailContent | None
    in_app: InAppContent | None


async def notify(recipients: "User | int | Iterable[User | int]", notification: Notification) -> None:
    """Send `notification` to `recipients`: a user, a user id, or an iterable of them.

    Ids are looked up in one query: an unknown id is `InvalidInput` and nothing is sent. Inactive users are
    skipped, repeats collapse (the first one's place is kept), and more than 1000 recipients is
    `InvalidInput` (send a bigger fan-out in chunks, from a job). No recipients does nothing.

    Both channels are rendered for every recipient before anything is written or sent, so a notification that
    fails to render for one user writes and sends nothing. In-app rows record the context's organization.
    A read-only context cannot send an in-app notification: ConfigurationError, refused like a write.
    """
    wanted = _wanted(recipients)
    if not wanted:
        return
    ctx = _active_context()
    if ctx is not None:
        await _notify(ctx, wanted, notification)
        return
    async with context(actor=system("notifications"), org=None, label="notifications.notify") as opened:
        await _notify(opened, wanted, notification)


async def _notify(ctx: Context, wanted: list["User | int"], notification: Notification) -> None:
    in_app = "in_app" in notification.channels
    if in_app and ctx.read_only:
        ctx.write_refused = True  # audited "failed" like any refused write
        raise ConfigurationError(f"{ctx.label} is read-only: it cannot send an in-app notification, which writes")
    users = await _users(wanted)
    rendered = [await _render(user, notification) for user in users]
    from bast.mail.sending import check, send

    if "mail" in notification.channels:
        for item in rendered:  # every send below must be accepted: a refusal after a row was saved would leave it behind
            if item.mail is not None:
                check(item.user.email, item.mail.subject, item.mail.text, html=item.mail.html, mailer=item.mail.mailer)

    for item in rendered:
        if item.in_app is not None:
            content = item.in_app
            row = InAppNotification(
                organization_id=ctx.organization_id,
                user_id=item.user.id,
                kind=notification.kind,
                title=content.title,
                body=content.body,
                data=dict(content.data),
            )
            await row.save()
            payload: dict[str, Any] = {
                "id": row.id,
                "user_id": row.user_id,
                "organization_id": row.organization_id,
                "kind": row.kind,
            }
            ctx.emit(NOTIFICATION_CREATED, payload)
        if item.mail is not None:
            mail = item.mail
            await send(item.user.email, mail.subject, mail.text, html=mail.html, mailer=mail.mailer)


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
    """The active users `wanted` names, in order; an id that is no user is InvalidInput."""
    from bast.auth.models import User

    ids = [item if isinstance(item, int) else item.id for item in wanted]
    found = {user.id: user for user in await User.where(id__in=ids).get()}
    missing = [id for id in ids if id not in found]
    if missing:
        shown = ", ".join(str(id) for id in missing[:5])
        raise InvalidInput(f"No user with id {shown}{' and others' if len(missing) > 5 else ''}")
    return [found[id] for id in ids if found[id].is_active]


def _active_context() -> Context | None:
    try:
        return current_context()
    except MissingContextError:
        return None
