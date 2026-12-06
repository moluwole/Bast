"""`notify`: who is notified, what is written, sent and emitted, and that all of it waits for the commit."""

from dataclasses import dataclass
from typing import Any

import pytest

from bast import hooks
from bast._context import Context, context, system
from bast.actions import Action, spec_for
from bast.auth.models import User
from bast.database import Database
from bast.errors import ConfigurationError, InvalidInput
from bast.events import on
from bast.mail.mailers import Mailer, Mailers
from bast.mail.transports.memory import MemoryTransport
from bast.notifications import NOTIFICATION_CREATED, InAppContent, MailContent, Notification, notify
from bast.notifications.models import InAppNotification
from bast.organizations.models import Organization
from bast.pipeline import run_action

SYSTEM = system("test")


class InAppOnly(Notification):
    def to_in_app(self, user: User) -> InAppContent:  # pyright: ignore[reportIncompatibleMethodOverride]
        return InAppContent(title="Hi")


class AsyncInApp(Notification):
    def __init__(self) -> None:
        self.awaited = 0

    async def to_in_app(self, user: User) -> InAppContent:  # pyright: ignore[reportIncompatibleMethodOverride]
        self.awaited += 1
        return InAppContent(title="Async")


@dataclass
class Kinds:
    """Notification classes that list `mail`, defined per test."""

    Both: type[Notification]
    MailOnly: type[Notification]
    Exploding: type[Notification]


@pytest.fixture
def kinds() -> Kinds:
    class Both(Notification):
        channels = ("mail", "in_app")

        def to_mail(self, user: User) -> MailContent:  # pyright: ignore[reportIncompatibleMethodOverride]
            return MailContent(subject=f"Hello {user.name}", text="Body")

        def to_in_app(self, user: User) -> InAppContent:  # pyright: ignore[reportIncompatibleMethodOverride]
            return InAppContent(title=f"Hi {user.name}", body="B", data={"n": 1})

    class MailOnly(Notification):
        channels = ("mail",)

        def to_mail(self, user: User) -> MailContent:  # pyright: ignore[reportIncompatibleMethodOverride]
            return MailContent(subject="S", text="T")

    class Exploding(Notification):
        """Renders its mail fine and its in-app copy badly for one user."""

        channels = ("mail", "in_app")

        def to_mail(self, user: User) -> MailContent:  # pyright: ignore[reportIncompatibleMethodOverride]
            return MailContent(subject="S", text="T")

        def to_in_app(self, user: User) -> InAppContent:  # pyright: ignore[reportIncompatibleMethodOverride]
            if user.name == "bad":
                raise RuntimeError("cannot render")
            return InAppContent(title="Hi")

    return Kinds(Both, MailOnly, Exploding)


def install_memory_mail() -> MemoryTransport:
    transport = MemoryTransport()
    hooks.get_hooks().mail = Mailers({"memory": Mailer("memory", transport, None)}, default="memory")
    return transport


async def make_user(email: str, name: str = "u", *, active: bool = True) -> User:
    async with context(actor=SYSTEM, org=None):
        user = User(email=email, password_hash="x", name=name, is_active=active)
        await user.save()
    return user


async def rows() -> list[InAppNotification]:
    async with context(actor=SYSTEM, org=None):
        return list(await InAppNotification.query().order_by("id").get())


async def run(action: type[Action], org: int | None = None) -> Any:
    return await run_action(spec_for(action), {}, actor=SYSTEM, organization_id=org, via="internal")


async def test_notify_in_a_context_writes_rows_and_mails_after_commit(shop: Database, kinds: Kinds) -> None:
    transport = install_memory_mail()
    ada, bob = await make_user("ada@example.com", "ada"), await make_user("bob@example.com", "bob")
    during: list[tuple[int, int]] = []

    class Go(Action):
        """Notify two users."""

        policy = "public"

        async def handle(self, ctx: Context) -> None:
            await notify([ada, bob.id], kinds.Both())
            during.append((len(transport.sent), len(ctx.pending_events)))

    await run(Go)
    [(sent_inside, events_inside)] = during
    assert sent_inside == 0  # nothing sent inside the action
    assert events_inside > 0  # the events are waiting for the commit
    found = await rows()
    assert [(row.user_id, row.kind, row.title, row.body, row.data) for row in found] == [
        (ada.id, "both", "Hi ada", "B", {"n": 1}),
        (bob.id, "both", "Hi bob", "B", {"n": 1}),
    ]
    assert [(m.to, m.subject) for m, _ in transport.sent] == [
        (("ada@example.com",), "Hello ada"),
        (("bob@example.com",), "Hello bob"),
    ]


async def test_rows_carry_the_organization_of_the_context(shop: Database) -> None:
    install_memory_mail()
    user = await make_user("a@example.com")
    async with context(actor=SYSTEM, org=None):
        org = Organization(name="Acme", slug="acme")
        await org.save()
    async with context(actor=SYSTEM, org=org.id):
        await notify(user, InAppOnly())
    async with context(actor=SYSTEM, org=None):
        await notify(user, InAppOnly())
    assert [row.organization_id for row in await rows()] == [org.id, None]


async def test_a_rollback_writes_sends_and_emits_nothing(shop: Database, kinds: Kinds) -> None:
    transport = install_memory_mail()
    user = await make_user("a@example.com")
    seen: list[dict[str, Any]] = []

    @on(NOTIFICATION_CREATED)
    async def created(payload: dict[str, Any]) -> None:
        seen.append(payload)

    class Fail(Action):
        """Notify, then fail."""

        policy = "public"

        async def handle(self, ctx: Context) -> None:
            await notify(user, kinds.Both())
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        await run(Fail)
    assert await rows() == []
    assert transport.sent == []
    assert seen == []


async def test_the_event_payload_is_exact_and_fires_after_commit(shop: Database) -> None:
    install_memory_mail()
    user = await make_user("a@example.com")
    seen: list[dict[str, Any]] = []

    @on(NOTIFICATION_CREATED)
    async def created(payload: dict[str, Any]) -> None:
        seen.append(payload)

    async with context(actor=SYSTEM, org=None):
        await notify(user, InAppOnly())
        assert seen == []
    [row] = await rows()
    assert seen == [{"id": row.id, "user_id": user.id, "organization_id": None, "kind": "in_app_only"}]
    assert NOTIFICATION_CREATED == "bast.notifications.created"


async def test_outside_a_context_notify_commits_by_itself(shop: Database, kinds: Kinds) -> None:
    transport = install_memory_mail()
    user = await make_user("a@example.com")
    await notify(user, kinds.Both())
    assert len(await rows()) == 1
    assert len(transport.sent) == 1


async def test_a_mail_only_notification_writes_no_row(shop: Database, kinds: Kinds) -> None:
    transport = install_memory_mail()
    user = await make_user("a@example.com")
    await notify(user, kinds.MailOnly())
    assert await rows() == []
    assert len(transport.sent) == 1


async def test_an_unknown_id_is_invalid_input_and_nothing_is_written(shop: Database, kinds: Kinds) -> None:
    transport = install_memory_mail()
    user = await make_user("a@example.com")
    with pytest.raises(InvalidInput, match="999"):
        await notify([user.id, 999], kinds.Both())
    assert await rows() == []
    assert transport.sent == []


async def test_inactive_users_are_skipped(shop: Database, kinds: Kinds) -> None:
    transport = install_memory_mail()
    active = await make_user("a@example.com", "a")
    gone = await make_user("g@example.com", "g", active=False)
    await notify([gone, active, gone.id], kinds.Both())
    assert [row.user_id for row in await rows()] == [active.id]
    assert [m.to for m, _ in transport.sent] == [("a@example.com",)]


async def test_duplicates_collapse_in_order_and_empty_does_nothing(shop: Database, kinds: Kinds) -> None:
    transport = install_memory_mail()
    a, b = await make_user("a@example.com", "a"), await make_user("b@example.com", "b")
    await notify([b, a.id, b.id, a], kinds.Both())
    assert [row.user_id for row in await rows()] == [b.id, a.id]
    await notify([], kinds.Both())
    await notify((), kinds.Both())
    assert len(await rows()) == 2
    assert len(transport.sent) == 2


async def test_more_than_a_thousand_recipients_is_refused(shop: Database) -> None:
    install_memory_mail()
    with pytest.raises(InvalidInput, match="at most 1000 recipients"):
        await notify(range(1, 1002), InAppOnly())
    assert await rows() == []


async def test_exactly_a_thousand_recipients_is_not_refused_for_its_count(shop: Database) -> None:
    install_memory_mail()
    with pytest.raises(InvalidInput) as raised:
        await notify(range(1, 1001), InAppOnly())  # none of these ids exists: refused for that, not for the count
    assert "at most" not in str(raised.value)


async def test_a_read_only_context_cannot_notify_in_app(shop: Database) -> None:
    user = await make_user("a@example.com")
    box: list[Context] = []

    class Look(Action):
        """Try to notify from a read-only action."""

        policy = "public"
        mutates = False

        async def handle(self, ctx: Context) -> None:
            box.append(ctx)
            await notify(user, InAppOnly())

    with pytest.raises(ConfigurationError, match="read-only"):
        await run(Look)
    assert box[0].write_refused is True
    assert await rows() == []


async def test_async_to_in_app_is_awaited(shop: Database) -> None:
    user = await make_user("a@example.com")
    notification = AsyncInApp()
    await notify(user, notification)
    assert notification.awaited == 1
    assert [row.title for row in await rows()] == ["Async"]


async def test_a_render_failure_writes_and_sends_nothing(shop: Database, kinds: Kinds) -> None:
    transport = install_memory_mail()
    good, bad = await make_user("g@example.com", "good"), await make_user("b@example.com", "bad")
    with pytest.raises(RuntimeError, match="cannot render"):
        await notify([good, bad], kinds.Exploding())
    assert await rows() == []
    assert transport.sent == []


async def test_a_user_id_that_is_a_bool_is_refused(shop: Database) -> None:
    with pytest.raises(InvalidInput):
        await notify(True, InAppOnly())  # pyright: ignore[reportArgumentType]


async def test_mail_uses_the_mailer_the_content_names(shop: Database) -> None:
    default, other = MemoryTransport(), MemoryTransport()
    hooks.get_hooks().mail = Mailers(
        {"memory": Mailer("memory", default, None), "other": Mailer("other", other, None)}, default="memory"
    )

    class ViaOther(Notification):
        channels = ("mail",)

        def to_mail(self, user: User) -> MailContent:  # pyright: ignore[reportIncompatibleMethodOverride]
            return MailContent(subject="S", html="<p>x</p>", mailer="other")

    await notify(await make_user("a@example.com"), ViaOther())
    assert default.sent == []
    [(message, _)] = other.sent
    assert message.html == "<p>x</p>"


async def test_a_refused_mail_for_a_later_recipient_leaves_no_row_even_if_the_caller_commits(
    shop: Database,
) -> None:
    transport = install_memory_mail()
    ada, bob = await make_user("ada@example.com", "ada"), await make_user("bob@example.com", "bob")

    class Picky(Notification):
        channels = ("mail", "in_app")

        def to_mail(self, user: User) -> MailContent:  # pyright: ignore[reportIncompatibleMethodOverride]
            return MailContent(subject="S", text="T", mailer="nope" if user.name == "bob" else None)

        def to_in_app(self, user: User) -> InAppContent:  # pyright: ignore[reportIncompatibleMethodOverride]
            return InAppContent(title="Hi")

    class Swallow(Action):
        """Notify, catch the refusal and finish normally."""

        policy = "public"

        async def handle(self, ctx: Context) -> None:
            with pytest.raises(ConfigurationError):
                await notify([ada, bob], Picky())

    await run(Swallow)
    assert await rows() == []
    assert transport.sent == []


async def test_a_mail_that_cannot_be_built_leaves_no_row(shop: Database) -> None:
    install_memory_mail()
    ada = await make_user("ada@example.com", "ada")
    broken = await make_user("not an address", "broken")

    class Both2(Notification):
        channels = ("mail", "in_app")

        def to_mail(self, user: User) -> MailContent:  # pyright: ignore[reportIncompatibleMethodOverride]
            return MailContent(subject="S", text="T")

        def to_in_app(self, user: User) -> InAppContent:  # pyright: ignore[reportIncompatibleMethodOverride]
            return InAppContent(title="Hi")

    async with context(actor=SYSTEM, org=None):
        with pytest.raises(InvalidInput):
            await notify([ada, broken], Both2())
    assert await rows() == []


async def test_a_lazy_iterable_is_not_read_past_the_limit(shop: Database) -> None:
    install_memory_mail()
    read = 0

    def endless() -> Any:
        nonlocal read
        n = 0
        while True:
            n += 1
            read += 1
            yield n

    with pytest.raises(InvalidInput, match="at most 1000 recipients"):
        await notify(endless(), InAppOnly())
    assert read == 1001


async def test_without_organizations_the_row_has_no_organization(shop: Database) -> None:
    user = await make_user("a@example.com")
    hooks.get_hooks().features = frozenset(("database", "auth", "notifications"))
    async with context(actor=SYSTEM, org=None):
        await notify(user, InAppOnly())
    assert [row.organization_id for row in await rows()] == [None]


async def test_a_mail_only_notification_is_allowed_in_a_read_only_context(shop: Database, kinds: Kinds) -> None:
    transport = install_memory_mail()
    user = await make_user("a@example.com")

    class Look(Action):
        """Mail from a read-only action."""

        policy = "public"
        mutates = False

        async def handle(self, ctx: Context) -> None:
            await notify(user, kinds.MailOnly())

    await run(Look)
    assert len(transport.sent) == 1
    assert await rows() == []


async def test_an_unsaved_user_is_invalid_input(shop: Database) -> None:
    unsaved = User(email="u@example.com", password_hash="x", name="u")
    with pytest.raises(InvalidInput, match="saved"):
        await notify(unsaved, InAppOnly())
