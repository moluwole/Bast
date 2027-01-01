"""`notify`: who is notified, what is written, sent and emitted, and that all of it waits for the commit."""

from dataclasses import dataclass
from typing import Any

import pytest
from sqlalchemy import event as sa_event

from bast import hooks
from bast._context import Actor, Context, context, system
from bast.actions import Action, spec_for
from bast.auth.models import User
from bast.database import Database
from bast.errors import ConfigurationError, InvalidInput, PolicyDenied
from bast.events import on
from bast.mail.mailers import Mailer, Mailers
from bast.mail.transports.memory import MemoryTransport
from bast.notifications import NOTIFICATION_CREATED, InAppContent, MailContent, Notification, notify
from bast.notifications.models import InAppNotification
from bast.organizations.models import Membership, Organization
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
        await Membership(user_id=user.id, organization_id=org.id, role="member").save()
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


# --- the organization a notification is sent in --------------------------------------------------------------


async def make_org(slug: str) -> Organization:
    async with context(actor=SYSTEM, org=None):
        org = Organization(name=slug, slug=slug)
        await org.save()
    return org


async def join(user: User, org: Organization) -> None:
    async with context(actor=SYSTEM, org=None):
        await Membership(user_id=user.id, organization_id=org.id, role="member").save()


async def test_a_recipient_who_is_not_a_member_of_the_organization_is_refused_before_any_write(
    shop: Database, kinds: Kinds
) -> None:
    transport = install_memory_mail()
    org = await make_org("acme")
    ada, bob = await make_user("ada@example.com", "ada"), await make_user("bob@example.com", "bob")
    await join(ada, org)
    with pytest.raises(InvalidInput, match=rf"(?s){bob.id}.*not a member.*organization=None"):
        async with context(actor=SYSTEM, org=org.id):
            await notify([ada, bob], kinds.Both())
    assert await rows() == []
    assert transport.sent == []


async def test_organization_none_sends_a_personal_notification_from_inside_an_organization(shop: Database) -> None:
    org = await make_org("acme")
    bob = await make_user("bob@example.com", "bob")
    async with context(actor=SYSTEM, org=org.id):
        await notify(bob, InAppOnly(), organization=None)
    assert [(row.user_id, row.organization_id) for row in await rows()] == [(bob.id, None)]


async def test_a_member_is_notified_in_the_organization_of_the_context(shop: Database) -> None:
    org = await make_org("acme")
    ada = await make_user("ada@example.com", "ada")
    await join(ada, org)
    async with context(actor=SYSTEM, org=org.id):
        await notify(ada, InAppOnly())
    assert [row.organization_id for row in await rows()] == [org.id]


async def test_an_explicit_organization_from_outside_a_context_writes_the_row_in_it(shop: Database) -> None:
    org = await make_org("acme")
    ada = await make_user("ada@example.com", "ada")
    await join(ada, org)
    await notify(ada, InAppOnly(), organization=org.id)  # a scheduled job, no context
    assert [row.organization_id for row in await rows()] == [org.id]


async def test_an_explicit_organization_other_than_the_context_s_is_allowed(shop: Database) -> None:
    a, b = await make_org("a"), await make_org("b")
    ada = await make_user("ada@example.com", "ada")
    await join(ada, b)
    async with context(actor=SYSTEM, org=a.id):
        await notify(ada, InAppOnly(), organization=b.id)
    assert [row.organization_id for row in await rows()] == [b.id]


async def test_a_notification_in_a_soft_deleted_organization_writes_and_sends_nothing(
    shop: Database, kinds: Kinds
) -> None:
    """Sent in a soft-deleted organization, by `organization=` or as the context's, a notification is skipped on
    every channel, mail included, as one with no recipients is: no row, no mail, no error."""
    transport = install_memory_mail()
    org = await make_org("acme")
    ada = await make_user("ada@example.com", "ada")
    await join(ada, org)
    async with context(actor=SYSTEM, org=None):
        await (await Organization.find_or_fail(org.id)).soft_delete()
    await notify(ada, kinds.Both(), organization=org.id)  # a scheduled job, no context
    async with context(actor=SYSTEM, org=None):
        await notify(ada, kinds.MailOnly(), organization=org.id)
    async with context(actor=SYSTEM, org=org.id):
        await notify(ada, kinds.Both())
    assert await rows() == []
    assert transport.sent == []


def user_actor(user: User) -> Actor:
    return Actor(type="user", id=str(user.id))


async def test_a_user_actor_cannot_send_in_another_organization(shop: Database, kinds: Kinds) -> None:
    transport = install_memory_mail()
    a, b = await make_org("a"), await make_org("b")
    ada = await make_user("ada@example.com", "ada")
    await join(ada, a)
    await join(ada, b)
    rendered: list[str] = []

    class Watched(Notification):
        def to_in_app(self, user: User) -> InAppContent:  # pyright: ignore[reportIncompatibleMethodOverride]
            rendered.append(user.name)
            return InAppContent(title="Hi")

    with pytest.raises(PolicyDenied):
        async with context(actor=user_actor(ada), org=a.id):
            await notify(ada, Watched(), organization=b.id)
    with pytest.raises(PolicyDenied):
        async with context(actor=user_actor(ada), org=a.id):
            await notify(ada, kinds.Both(), organization=b.id)
    with pytest.raises(PolicyDenied):  # a user acting in no organization cannot pick one either
        async with context(actor=user_actor(ada), org=None):
            await notify(ada, Watched(), organization=b.id)
    assert rendered == []
    assert await rows() == []
    assert transport.sent == []


async def test_a_user_actor_may_name_its_own_organization_or_none(shop: Database) -> None:
    a = await make_org("a")
    ada = await make_user("ada@example.com", "ada")
    await join(ada, a)
    async with context(actor=user_actor(ada), org=a.id):
        await notify(ada, InAppOnly(), organization=a.id)
        await notify(ada, InAppOnly(), organization=None)
        await notify(ada, InAppOnly())
    assert [row.organization_id for row in await rows()] == [a.id, None, a.id]


async def test_a_system_actor_may_send_in_any_organization(shop: Database) -> None:
    a, b = await make_org("a"), await make_org("b")
    ada = await make_user("ada@example.com", "ada")
    await join(ada, b)
    async with context(actor=system("job"), org=a.id):
        await notify(ada, InAppOnly(), organization=b.id)
    assert [row.organization_id for row in await rows()] == [b.id]


@pytest.mark.parametrize("organization", ["1", 1.0, 0, -1, 2**63, True, [1]])
async def test_an_organization_that_is_not_an_id_is_invalid_input(shop: Database, organization: Any) -> None:
    ada = await make_user("ada@example.com", "ada")
    with pytest.raises(InvalidInput, match="organization"):
        await notify(ada, InAppOnly(), organization=organization)
    assert await rows() == []


async def test_an_explicit_organization_without_the_organizations_feature_is_a_configuration_error(shop: Database) -> None:
    ada = await make_user("ada@example.com", "ada")
    hooks.get_hooks().features = frozenset(("database", "auth", "notifications"))
    with pytest.raises(ConfigurationError, match="organizations"):
        await notify(ada, InAppOnly(), organization=1)
    assert await rows() == []


async def test_a_mail_only_notification_skips_the_membership_check(shop: Database, kinds: Kinds) -> None:
    transport = install_memory_mail()
    org = await make_org("acme")
    bob = await make_user("bob@example.com", "bob")
    async with context(actor=SYSTEM, org=org.id):
        await notify(bob, kinds.MailOnly())
    assert len(transport.sent) == 1


async def test_notify_from_an_event_handler_opens_its_own_context(shop: Database) -> None:
    org = await make_org("acme")
    ada = await make_user("ada@example.com", "ada")
    await join(ada, org)
    handled: list[str] = []

    @on("test.invoice_paid")
    async def tell(payload: dict[str, Any]) -> None:
        await notify(ada, InAppOnly(), organization=payload["organization_id"])
        await notify(ada, InAppOnly())
        handled.append("done")

    async with context(actor=SYSTEM, org=org.id) as ctx:
        ctx.emit("test.invoice_paid", {"organization_id": org.id})
    assert handled == ["done"]
    assert [row.organization_id for row in await rows()] == [org.id, None]


# --- what the content may hold ---------------------------------------------------------------------------------


@pytest.mark.parametrize("number", [2**63, -(2**63) - 1, {"deep": [2**64]}])
def test_data_integers_outside_64_bits_are_refused(number: Any) -> None:
    with pytest.raises(InvalidInput, match="64-bit"):
        InAppContent(title="t", data={"n": number})


@pytest.mark.parametrize("number", [2**63 - 1, -(2**63)])
def test_data_integers_at_the_64_bit_bounds_are_kept(number: int) -> None:
    assert InAppContent(title="t", data={"n": number}).data == {"n": number}


@pytest.mark.parametrize("number", [float("nan"), float("inf"), float("-inf")])
def test_data_non_finite_floats_are_refused(number: float) -> None:
    with pytest.raises(InvalidInput):
        InAppContent(title="t", data={"n": number})


@pytest.mark.parametrize(
    "build",
    [
        lambda: InAppContent(title="a\x00b"),
        lambda: InAppContent(title="t", body="a\x00b"),
        lambda: InAppContent(title="t", data={"k": "a\x00b"}),
        lambda: InAppContent(title="t", data={"a\x00b": 1}),
        lambda: InAppContent(title="t", data={"k": [{"x": "\x00"}]}),
        lambda: MailContent(subject="a\x00b", text="t"),
        lambda: MailContent(subject="s", text="a\x00b"),
        lambda: MailContent(subject="s", html="a\x00b"),
        lambda: MailContent(subject="s", text="t", mailer="a\x00b"),
    ],
)
def test_a_nul_character_is_refused_anywhere_in_the_content(build: Any) -> None:
    with pytest.raises(InvalidInput, match="NUL"):
        build()


# --- how the rows are written ----------------------------------------------------------------------------------


async def test_the_rows_of_many_recipients_are_inserted_in_one_statement(shop: Database) -> None:
    users = [await make_user(f"u{i}@example.com", f"u{i}") for i in range(25)]
    inserts: list[str] = []

    def record(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        if statement.lstrip().upper().startswith("INSERT INTO IN_APP_NOTIFICATIONS"):
            inserts.append(statement)

    sa_event.listen(shop.engine.sync_engine, "before_cursor_execute", record)
    try:
        async with context(actor=SYSTEM, org=None):
            await notify(users, InAppOnly())
    finally:
        sa_event.remove(shop.engine.sync_engine, "before_cursor_execute", record)
    # One statement wherever a many-row INSERT returns rows (SQLite, PostgreSQL, ...); one per row on MySQL.
    assert len(inserts) == (1 if shop.engine.dialect.insert_executemany_returning else 25), inserts
    found = await rows()
    assert [row.user_id for row in found] == [user.id for user in users]
    assert len({row.id for row in found}) == 25


async def test_every_created_event_names_its_own_row(shop: Database) -> None:
    a, b, c = [await make_user(f"{n}@example.com", n) for n in "abc"]
    seen: list[dict[str, Any]] = []

    @on(NOTIFICATION_CREATED)
    async def created(payload: dict[str, Any]) -> None:
        seen.append(payload)

    await notify([c, a, b], InAppOnly())
    assert [(event["id"], event["user_id"]) for event in seen] == [(row.id, row.user_id) for row in await rows()]
    assert [event["user_id"] for event in seen] == [c.id, a.id, b.id]


@pytest.fixture(params=["one statement", "one each"])
def insert_path(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Both ways `notify` writes its rows: the database's own, and one INSERT each (as on MySQL)."""
    if request.param == "one each":
        from bast.notifications import sending

        def never(dialect: Any) -> bool:
            return False

        monkeypatch.setattr(sending, "_returns_many", never)


@pytest.mark.usefixtures("insert_path")
async def test_a_row_its_model_refuses_is_invalid_input(shop: Database) -> None:
    """Checked before the database sees it, as `save()` does, so every database gives the same answer."""

    class Broken(Notification):
        def to_in_app(self, user: User) -> InAppContent:  # pyright: ignore[reportIncompatibleMethodOverride]
            return InAppContent(title="Hi")

    Broken.kind = None  # pyright: ignore[reportAttributeAccessIssue]  (past the class check: the field refuses None)
    ada = await make_user("ada@example.com", "ada")
    async with context(actor=SYSTEM, org=None):
        with pytest.raises(InvalidInput) as raised:
            await notify(ada, Broken())
        await notify(ada, InAppOnly())  # the context is still usable
    assert raised.value.message == "This InAppNotification has an invalid value: kind"
    assert list(raised.value.details or {}) == ["kind"]
    assert raised.value.database is None
    assert [row.kind for row in await rows()] == ["in_app_only"]


@pytest.mark.usefixtures("insert_path")
async def test_a_row_the_database_refuses_is_invalid_input(shop: Database) -> None:
    """A row only the database can refuse: its id is taken."""
    from bast.notifications.sending import _insert  # pyright: ignore[reportPrivateUsage]

    ada = await make_user("ada@example.com", "ada")
    await notify(ada, InAppOnly())
    [first] = await rows()
    row: dict[str, Any] = {"id": first.id, "organization_id": None, "user_id": ada.id, "kind": "k"}
    row |= {"title": "Secret", "body": None, "data": {}}
    with pytest.raises(InvalidInput, match="conflicts with existing data") as raised:
        async with context(actor=SYSTEM, org=None) as ctx:
            await _insert(ctx, [row])
    assert [found.kind for found in await rows()] == ["in_app_only"]
    # The IntegrityError holds every bound value (title, body, data): neither chained nor in the message.
    assert [raised.value.__cause__, raised.value.__context__] == [None, None]
    assert "Secret" not in str(raised.value)
    assert raised.value.database is not None and raised.value.database.error == "IntegrityError"


async def test_the_insert_without_a_many_row_returning_writes_the_same_rows(
    shop: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bast.notifications import sending

    def never(dialect: Any) -> bool:
        return False

    monkeypatch.setattr(sending, "_returns_many", never)  # as on MySQL
    a, b = await make_user("a@example.com", "a"), await make_user("b@example.com", "b")
    seen: list[dict[str, Any]] = []

    @on(NOTIFICATION_CREATED)
    async def created(payload: dict[str, Any]) -> None:
        seen.append(payload)

    await notify([b, a], InAppOnly())
    assert [(event["id"], event["user_id"]) for event in seen] == [(row.id, row.user_id) for row in await rows()]
    assert [event["user_id"] for event in seen] == [b.id, a.id]


async def test_notify_counts_as_a_write_of_its_context(shop: Database) -> None:
    ada = await make_user("ada@example.com", "ada")
    async with context(actor=SYSTEM, org=None) as ctx:
        await notify(ada, InAppOnly())
        assert ctx.wrote is True


async def test_data_at_the_64_bit_bounds_reads_back_exactly(shop: Database) -> None:
    class Bounds(Notification):
        def to_in_app(self, user: User) -> InAppContent:  # pyright: ignore[reportIncompatibleMethodOverride]
            return InAppContent(title="t", data={"max": 2**63 - 1, "min": -(2**63), "text": "é ✓"})

    await notify(await make_user("a@example.com"), Bounds())
    [row] = await rows()
    assert row.data == {"max": 2**63 - 1, "min": -(2**63), "text": "é ✓"}
