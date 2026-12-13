"""`bast.mail.send` without the `jobs` feature: mail goes out after the action that sent it commits (never
for one that rolls back), at once outside any action, through the mailer asked for, from the resolved
sender, and never leaves a body in a log."""

import asyncio
import logging
from typing import Any

import pytest

from bast import hooks
from bast._context import Context, system
from bast.actions import Action, spec_for
from bast.database import Database
from bast.errors import ConfigurationError, InvalidInput
from bast.mail import Attachment, flush, send
from bast.mail import sending
from bast.mail.sending import pending_deliveries
from bast.mail.mailers import Mailer, Mailers
from bast.mail.message import Message
from bast.mail.transport import MailError, PermanentMailError, RetryableMailError, Sent
from bast.mail.transports.console import ConsoleTransport
from bast.mail.transports.memory import MemoryTransport
from bast.pipeline import run_action

SYSTEM = system("test")
TOKEN = "SECRET-BODY-TOKEN-1234"


def memory(name: str | None = None) -> MemoryTransport:
    """The memory transport of the installed mailer `name` (the default one without a name)."""
    mailers = hooks.get_hooks().mail
    assert mailers is not None
    transport = mailers.get(name).transport
    assert isinstance(transport, MemoryTransport)
    return transport


def install(**mailers: Mailer) -> None:
    """Replace the installed mailers: the first named is the default."""
    hooks.get_hooks().mail = Mailers(dict(mailers), default=next(iter(mailers)))


async def run(action: type[Action], payload: dict[str, Any] | None = None) -> Any:
    return await run_action(spec_for(action), payload or {}, actor=SYSTEM, organization_id=None, via="internal")


# --- after commit -------------------------------------------------------------------------------------


async def test_send_after_commit_only(database: Database) -> None:
    seen_during_handle: list[int] = []

    class Notify(Action):
        """Send a message, recording whether it had gone out before the commit."""

        policy = "public"

        async def handle(self, ctx: Context) -> None:
            await send("a@example.com", "Hi", "Body")
            seen_during_handle.append(len(memory().sent))

    await run(Notify)
    assert seen_during_handle == [0]
    [(message, _)] = memory().sent
    assert (message.to, message.subject, message.text) == (("a@example.com",), "Hi", "Body")


async def test_rolled_back_action_sends_nothing(database: Database) -> None:
    class Fails(Action):
        """Send a message, then fail."""

        policy = "public"

        async def handle(self, ctx: Context) -> None:
            await send("a@example.com", "Hi", "Body")
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        await run(Fails)
    assert memory().sent == []


async def test_after_commit_failure_is_logged_never_raised(database: Database, caplog: pytest.LogCaptureFixture) -> None:
    memory().fail_with = RetryableMailError("provider down")

    class Notify(Action):
        """Send a message to the failing provider."""

        policy = "public"

        async def handle(self, ctx: Context) -> str:
            await send(["a@example.com", "b@example.com"], "Welcome aboard", f"token {TOKEN}")
            return "done"

    with caplog.at_level(logging.DEBUG):
        assert await run(Notify) == "done"  # the action had already succeeded
    assert "Could not send mail 'Welcome aboard' to 2 recipient(s)" in caplog.text
    assert TOKEN not in caplog.text


# --- outside any action ----------------------------------------------------------------------------------


async def test_send_outside_context_delivers_now(database: Database) -> None:
    await send("a@example.com", "Hi", "Body")
    assert [m.subject for m, _ in memory().sent] == ["Hi"]


async def test_send_outside_context_raises_the_mail_error(database: Database) -> None:
    memory().fail_with = RetryableMailError("provider down")
    with pytest.raises(RetryableMailError):
        await send("a@example.com", "Hi", "Body")
    memory().fail_with = PermanentMailError("refused")
    with pytest.raises(MailError) as info:
        await send("a@example.com", "Hi", "Body")
    assert isinstance(info.value, PermanentMailError)


async def test_there_is_no_size_cap_on_direct_sends(database: Database) -> None:
    big = Attachment(filename="big.bin", content=bytes(10 * 1024 * 1024 + 1))
    await send("a@example.com", "Hi", "Body", attachments=[big])
    assert len(memory().sent) == 1


# --- what is accepted ---------------------------------------------------------------------------------------


async def test_every_part_of_the_message_reaches_the_transport(database: Database) -> None:
    attachment = Attachment(filename="a.txt", content=b"x", content_type="text/plain")
    await send(
        "Zoe <zoe@example.com>",
        "Hi",
        "text",
        html="<p>html</p>",
        cc=["c@example.com"],
        bcc=["d@example.com"],
        reply_to=["r@example.com"],
        sender="Me <me@example.com>",
        attachments=[attachment],
        headers={"X-Trace": "1"},
        tags={"campaign": "welcome"},
    )
    [(message, sender)] = memory().sent
    assert message == Message(
        to=("Zoe <zoe@example.com>",),
        subject="Hi",
        text="text",
        html="<p>html</p>",
        cc=("c@example.com",),
        bcc=("d@example.com",),
        reply_to=("r@example.com",),
        sender="Me <me@example.com>",
        attachments=(attachment,),
        headers={"X-Trace": "1"},
        tags={"campaign": "welcome"},
    )
    assert sender == "Me <me@example.com>"


async def test_html_only_message_is_sent(database: Database) -> None:
    await send("a@example.com", "Hi", html="<p>Body</p>")
    assert memory().sent[0][0].text is None


@pytest.mark.parametrize(
    "arguments",
    [
        {"to": [], "subject": "Hi", "body": "Body"},
        {"to": "a@example.com", "subject": "Hi"},
        {"to": "not an address", "subject": "Hi", "body": "Body"},
        {"to": "a@example.com", "subject": "Hi\nBcc: x@example.com", "body": "Body"},
    ],
)
async def test_a_message_that_cannot_be_sent_is_invalid_input(database: Database, arguments: dict[str, Any]) -> None:
    with pytest.raises(InvalidInput):
        await send(**arguments)
    assert memory().sent == []


async def test_invalid_input_inside_an_action_stops_it_before_anything_is_emitted(database: Database) -> None:
    class Notify(Action):
        """Send an invalid message."""

        policy = "public"

        async def handle(self, ctx: Context) -> None:
            await send("a@example.com", "Hi")

    with pytest.raises(InvalidInput):
        await run(Notify)
    assert memory().sent == []


# --- mailers -------------------------------------------------------------------------------------------------


async def test_a_message_picks_a_mailer_by_name(database: Database) -> None:
    install(main=Mailer("main", MemoryTransport(), "main@example.com"), other=Mailer("other", MemoryTransport(), "other@example.com"))
    await send("a@example.com", "Hi", "Body", mailer="other")
    await send("a@example.com", "Hi again", "Body")
    assert memory("main").sent[0][0].subject == "Hi again"
    assert [(m.subject, sender) for m, sender in memory("other").sent] == [("Hi", "other@example.com")]


async def test_unknown_mailer_refused_at_send(database: Database) -> None:
    with pytest.raises(ConfigurationError, match="'nope'"):
        await send("a@example.com", "Hi", "Body", mailer="nope")

    class Notify(Action):
        """Send through an unknown mailer."""

        policy = "public"

        async def handle(self, ctx: Context) -> None:
            await send("a@example.com", "Hi", "Body", mailer="nope")

    with pytest.raises(ConfigurationError, match="'nope'"):  # inside an action too: at send, not after commit
        await run(Notify)
    assert memory().sent == []


async def test_send_without_the_mail_feature_is_a_configuration_error() -> None:
    with pytest.raises(ConfigurationError, match="mail"):
        await send("a@example.com", "Hi", "Body")


# --- the sender ----------------------------------------------------------------------------------------------


async def test_sender_resolution_order(database: Database) -> None:
    install(main=Mailer("main", MemoryTransport(), "Mailer <mailer@example.com>"))
    await send("a@example.com", "Own sender", "Body", sender="Message <message@example.com>")
    await send("a@example.com", "Mailer sender", "Body")
    assert [sender for _, sender in memory().sent] == ["Message <message@example.com>", "Mailer <mailer@example.com>"]


async def test_a_delivering_mailer_without_a_sender_is_refused_never_given_one(database: Database) -> None:
    class Delivering:
        sent: list[Message] = []

        async def send(self, message: Message, *, sender: str) -> Sent:
            self.sent.append(message)
            return Sent()

        async def close(self) -> None:
            return None

    transport = Delivering()
    install(main=Mailer("main", transport, None))
    with pytest.raises(ConfigurationError, match="'main'.*from"):
        await send("a@example.com", "Hi", "Body")
    assert transport.sent == []
    await send("a@example.com", "Hi", "Body", sender="own@example.com")  # the message's own sender is enough
    assert len(transport.sent) == 1


async def test_a_non_delivering_mailer_needs_no_sender(database: Database) -> None:
    install(main=Mailer("main", MemoryTransport(), None), shown=Mailer("shown", ConsoleTransport(), None))
    await send("a@example.com", "Hi", "Body")
    await send("a@example.com", "Hi", "Body", mailer="shown")
    assert len(memory().sent) == 1
    shown = hooks.get_hooks().mail
    assert shown is not None
    console = shown.get("shown").transport
    assert isinstance(console, ConsoleTransport) and len(console.outbox) == 1


# --- logs -----------------------------------------------------------------------------------------------------


async def test_logs_never_contain_body(database: Database, caplog: pytest.LogCaptureFixture) -> None:
    install(shown=Mailer("shown", ConsoleTransport(), None), broken=Mailer("broken", MemoryTransport(fail_with=RetryableMailError("down")), "s@example.com"))

    class Notify(Action):
        """Send two messages, one to a mailer that fails."""

        policy = "public"

        async def handle(self, ctx: Context) -> None:
            attachment = Attachment(filename="a.txt", content=TOKEN.encode())
            await send("a@example.com", "Shown", f"token {TOKEN}", html=f"<p>{TOKEN}</p>", attachments=[attachment])
            await send("a@example.com", "Broken", f"token {TOKEN}", mailer="broken", attachments=[attachment])

    with caplog.at_level(logging.DEBUG):
        await run(Notify)
        await send("a@example.com", "Direct", f"token {TOKEN}")
    assert "Shown" in caplog.text and "Broken" in caplog.text  # subjects are logged, bodies never
    assert TOKEN not in caplog.text
    assert TOKEN.encode().hex() not in caplog.text


@pytest.mark.parametrize(
    "arguments",
    [
        {"to": "bad SECRETADDR", "subject": "Hi", "body": "Body"},
        {"to": "a@example.com", "subject": "SECRETSUBJECT\nBcc: x@example.com", "body": "Body"},
        {"to": "a@example.com", "subject": "Hi", "body": "Body", "cc": ["SECRETADDR@@x"]},
        {"to": "a@example.com", "subject": "Hi", "body": "Body", "sender": "SECRETADDR"},
        {"to": "a@example.com", "subject": "Hi", "body": "Body", "headers": {"X-SECRETHEADER\n": "v"}},
    ],
)
async def test_invalid_input_names_the_field_never_the_value(database: Database, arguments: dict[str, Any]) -> None:
    with pytest.raises(InvalidInput) as info:
        await send(**arguments)
    text = f"{info.value} {info.value.details}"
    assert "SECRET" not in text
    assert text.strip() != "None"  # but it does say what is wrong


@pytest.mark.parametrize(
    "attachment",
    [
        {"filename": "a\r\nb.txt", "content": b"x"},
        {"filename": "../../etc/passwd", "content": b"x"},
        {"filename": "a.txt", "content": b"x", "content_type": "text/plain\r\nX-Evil: 1"},
    ],
)
async def test_an_unsafe_attachment_is_invalid_input_at_send(database: Database, attachment: dict[str, Any]) -> None:
    with pytest.raises(InvalidInput):
        await send("a@example.com", "Hi", "Body", attachments=[Attachment(**attachment)])
    assert memory().sent == []


# --- failover: each member sends from its own address ---------------------------------------------------


def install_built(config: dict[str, dict[str, Any]], **settings: Any) -> Mailers:
    from bast.mail.mailers import build_mailers
    from bast.settings import Settings

    mailers = build_mailers(Settings(**settings), config)
    hooks.get_hooks().mail = mailers
    return mailers


def transport_of(mailers: Mailers, name: str) -> MemoryTransport:
    transport = mailers.get(name).transport
    assert isinstance(transport, MemoryTransport)
    return transport


QUINN_D1 = {
    "a": {"transport": "memory", "from": "a@example.com"},
    "b": {"transport": "memory", "from": "b@example.com"},
    "main": {"transport": "failover", "mailers": ["a", "b"]},
}


async def test_the_failover_member_that_delivers_sends_from_its_own_address(database: Database) -> None:
    mailers = install_built(QUINN_D1, mail_mailer="main", mail_from_address="default@example.com")
    transport_of(mailers, "a").fail_with = RetryableMailError("down")
    await send("x@example.com", "Hi", "Body")
    assert [sender for _, sender in transport_of(mailers, "b").sent] == ["b@example.com"]


async def test_the_first_failover_member_sends_from_its_own_address_too(database: Database) -> None:
    mailers = install_built(QUINN_D1, mail_mailer="main", mail_from_address="default@example.com")
    await send("x@example.com", "Hi", "Body")
    assert [sender for _, sender in transport_of(mailers, "a").sent] == ["a@example.com"]


async def test_a_messages_own_sender_wins_for_every_failover_member(database: Database) -> None:
    mailers = install_built(QUINN_D1, mail_mailer="main", mail_from_address="default@example.com")
    transport_of(mailers, "a").fail_with = RetryableMailError("down")
    await send("x@example.com", "Hi", "Body", sender="own@example.com")
    assert [sender for _, sender in transport_of(mailers, "a").sent] == []
    assert [sender for _, sender in transport_of(mailers, "b").sent] == ["own@example.com"]


async def test_the_failovers_from_is_a_fallback_only_for_members_without_one(database: Database) -> None:
    config = {
        "a": {"transport": "memory", "from": "a@example.com"},
        "bare": {"transport": "memory"},
        "main": {"transport": "failover", "mailers": ["a", "bare"], "from": "fallback@example.com"},
    }
    mailers = install_built(config, mail_mailer="main")
    transport_of(mailers, "a").fail_with = RetryableMailError("down")
    await send("x@example.com", "Hi", "Body")
    assert [sender for _, sender in transport_of(mailers, "bare").sent] == ["fallback@example.com"]


async def test_nested_failovers_keep_each_members_own_address(database: Database) -> None:
    config = {
        "a": {"transport": "memory", "from": "a@example.com"},
        "b": {"transport": "memory", "from": "b@example.com"},
        "c": {"transport": "memory", "from": "c@example.com"},
        "ab": {"transport": "failover", "mailers": ["a", "b"]},
        "main": {"transport": "failover", "mailers": ["ab", "c"]},
    }
    mailers = install_built(config, mail_mailer="main")
    transport_of(mailers, "a").fail_with = RetryableMailError("down")
    await send("x@example.com", "Hi", "Body")
    assert [sender for _, sender in transport_of(mailers, "b").sent] == ["b@example.com"]


def test_a_failover_whose_members_all_have_a_from_starts_without_mail_from_address() -> None:
    from bast.mail.mailers import build_mailers
    from bast.settings import Settings

    config = {
        "mailgun": {"transport": "smtp", "host": "mg.example.com", "from": "Shop <shop@example.com>"},
        "smtp": {"transport": "smtp", "host": "smtp.example.com", "from": "shop@example.com"},
        "main": {"transport": "failover", "mailers": ["mailgun", "smtp"]},
    }
    mailers = build_mailers(Settings(mail_mailer="main", mail_from_address=None), config)
    assert mailers.get().sender is None  # it needs none: every member has its own


# --- a provider is never waited on inside the request (password reset timing) ---------------------------


class GatedTransport:
    """A provider that answers only once `gate` is set: what a slow HTTP or SMTP provider looks like."""

    def __init__(self, fail_with: MailError | None = None) -> None:
        self.gate = asyncio.Event()
        self.sent: list[Message] = []
        self.fail_with = fail_with

    async def send(self, message: Message, *, sender: str) -> Sent:
        await self.gate.wait()
        if self.fail_with is not None:
            raise self.fail_with
        self.sent.append(message)
        return Sent("id")

    async def close(self) -> None:
        pass


class MailAfterCommit(Action):
    """Send one message after commit."""

    policy = "public"

    async def handle(self, ctx: Context) -> str:
        await send("a@example.com", "Hi", f"token {TOKEN}")
        return "done"


async def test_after_commit_the_action_returns_before_the_provider_answers(database: Database) -> None:
    provider = GatedTransport()
    install(slow=Mailer("slow", provider, "n@example.com"))
    assert await asyncio.wait_for(run(MailAfterCommit), timeout=5) == "done"  # never waits on the gate
    assert provider.sent == [] and pending_deliveries() == 1
    provider.gate.set()
    await flush()
    assert [m.subject for m in provider.sent] == ["Hi"]
    assert pending_deliveries() == 0


async def test_a_background_delivery_failure_is_logged_never_raised(database: Database, caplog: pytest.LogCaptureFixture) -> None:
    provider = GatedTransport(fail_with=RetryableMailError("provider down"))
    install(slow=Mailer("slow", provider, "n@example.com"))
    with caplog.at_level(logging.DEBUG):
        assert await run(MailAfterCommit) == "done"
        provider.gate.set()
        await flush()
    assert "Could not send mail 'Hi' to 1 recipient(s)" in caplog.text
    assert TOKEN not in caplog.text


async def test_memory_and_console_mailers_still_deliver_before_the_action_returns(database: Database) -> None:
    install(memory=Mailer("memory", MemoryTransport(), None), console=Mailer("console", ConsoleTransport(), None))
    await run(MailAfterCommit)
    assert len(memory().sent) == 1 and pending_deliveries() == 0


async def test_past_the_cap_a_delivery_waits_inside_the_request(database: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sending, "MAX_BACKGROUND_DELIVERIES", 1)
    provider = GatedTransport()
    install(slow=Mailer("slow", provider, "n@example.com"))
    await run(MailAfterCommit)  # in the background
    second = asyncio.ensure_future(run(MailAfterCommit))  # the cap is reached: this one waits on the provider
    await asyncio.sleep(0.05)
    assert not second.done()
    provider.gate.set()
    assert await asyncio.wait_for(second, timeout=5) == "done"
    await flush()
    assert len(provider.sent) == 2  # nothing is dropped


async def test_send_outside_any_action_still_waits_and_raises(database: Database) -> None:
    provider = GatedTransport(fail_with=PermanentMailError("refused"))
    install(slow=Mailer("slow", provider, "n@example.com"))
    provider.gate.set()
    with pytest.raises(PermanentMailError):
        await send("a@example.com", "Hi", "Body")
    assert pending_deliveries() == 0


async def test_flush_gives_up_after_its_timeout_and_says_how_many_are_left(
    database: Database, caplog: pytest.LogCaptureFixture
) -> None:
    provider = GatedTransport()
    install(slow=Mailer("slow", provider, "n@example.com"))
    await run(MailAfterCommit)
    with caplog.at_level(logging.WARNING):
        await flush(timeout=0.05)
    assert "1 mail delivery still running" in caplog.text
    provider.gate.set()
    await flush()


async def test_shutdown_waits_for_mail_still_being_delivered(database: Database) -> None:
    provider = GatedTransport()
    install(slow=Mailer("slow", provider, "n@example.com"))
    await run(MailAfterCommit)
    asyncio.get_running_loop().call_later(0.05, provider.gate.set)
    await sending.flush_on_shutdown()
    assert [m.subject for m in provider.sent] == ["Hi"]


async def test_a_failover_with_a_provider_delivers_in_the_background(database: Database) -> None:
    from bast.mail.transports.failover import FailoverTransport

    provider = GatedTransport()
    failover = FailoverTransport([("slow", provider), ("memory", MemoryTransport())])
    install(main=Mailer("main", failover, "n@example.com"))
    await run(MailAfterCommit)
    assert pending_deliveries() == 1
    provider.gate.set()
    await flush()
    assert len(provider.sent) == 1


async def test_a_failover_of_memory_and_console_only_delivers_before_the_action_returns(database: Database) -> None:
    from bast.mail.transports.failover import FailoverTransport

    kept = MemoryTransport()
    install(main=Mailer("main", FailoverTransport([("memory", kept), ("console", ConsoleTransport())]), None))
    await run(MailAfterCommit)
    assert len(kept.sent) == 1 and pending_deliveries() == 0


async def test_past_the_cap_a_warning_says_the_request_waited(
    database: Database, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(sending, "MAX_BACKGROUND_DELIVERIES", 0)
    provider = GatedTransport()
    provider.gate.set()
    install(slow=Mailer("slow", provider, "n@example.com"))
    with caplog.at_level(logging.WARNING):
        await run(MailAfterCommit)
    assert "delivered inside its request" in caplog.text and len(provider.sent) == 1


async def test_a_delivery_left_on_a_closed_loop_never_holds_a_place_under_the_cap(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = asyncio.new_event_loop()
    never_run = asyncio.Event().wait()
    stranded = other.create_task(never_run)  # never runs: its loop closes first
    other.close()
    never_run.close()  # nothing will await it
    sending._background.add(stranded)  # pyright: ignore[reportPrivateUsage]
    monkeypatch.setattr(sending, "MAX_BACKGROUND_DELIVERIES", 1)
    provider = GatedTransport()
    install(slow=Mailer("slow", provider, "n@example.com"))
    await asyncio.wait_for(run(MailAfterCommit), timeout=5)  # backgrounded: the stranded task was dropped
    assert stranded not in sending._background  # pyright: ignore[reportPrivateUsage]
    assert pending_deliveries() == 1
    provider.gate.set()
    await flush()
