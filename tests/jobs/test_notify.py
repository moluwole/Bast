"""`notify` with the `jobs` feature: the mail channel queues one sealed `mail.send` job per recipient on the
`mail` queue, after commit, and a rollback queues none."""

import pytest

from bast import hooks
from bast._context import Context, context
from bast.actions import Action, spec_for
from bast.auth.models import User
from bast.jobs import run_pending
from bast.mail.job import SendMail
from bast.mail.message import Message
from bast.mail.sealed import unseal
from bast.mail.transports.memory import MemoryTransport
from bast.notifications import MailContent, Notification, notify
from bast.pipeline import run_action
from tests.jobs.conftest import SYSTEM, Build, make_user, queued

FEATURES = ("database", "auth", "audit", "jobs", "mail", "notifications")


def memory() -> MemoryTransport:
    mailers = hooks.get_hooks().mail
    assert mailers is not None
    transport = mailers.get().transport
    assert isinstance(transport, MemoryTransport)
    return transport


async def users() -> list[User]:
    await make_user("ada@example.com")
    await make_user("bob@example.com")
    async with context(actor=SYSTEM, org=None):
        return list(await User.query().order_by("id").get())


def hello() -> Notification:
    """A mail notification, its class defined here so that no other test's app sees it at startup."""

    class Hello(Notification):
        channels = ("mail",)

        def to_mail(self, user: User) -> MailContent:  # pyright: ignore[reportIncompatibleMethodOverride]
            return MailContent(subject=f"Hello {user.email}", text="Body")

    return Hello()


async def test_mail_is_queued_as_jobs_on_the_mail_queue_after_commit(build: Build) -> None:
    await build(FEATURES, mail_mailer="memory")
    ada, bob = await users()

    class Go(Action):
        """Notify two users."""

        policy = "public"

        async def handle(self, ctx: Context) -> None:
            await notify([ada, bob], hello())
            assert await queued() == []  # nothing queued before the commit

    await run_action(spec_for(Go), {}, actor=SYSTEM, organization_id=None, via="internal")
    envelopes = await queued()
    assert [(e.name, e.queue) for e in envelopes] == [("mail.send", "mail")] * 2
    subjects = sorted(Message.from_json(unseal(e.inputs["message"])).subject for e in envelopes)
    assert subjects == ["Hello ada@example.com", "Hello bob@example.com"]
    assert memory().sent == []  # queued, not delivered
    assert await run_pending(queues=("mail",)) == 2
    assert len(memory().sent) == 2
    assert SendMail.queue == "mail"


async def test_a_rollback_queues_no_mail(build: Build) -> None:
    await build(FEATURES, mail_mailer="memory")
    ada, _ = await users()

    class Fail(Action):
        """Notify, then fail."""

        policy = "public"

        async def handle(self, ctx: Context) -> None:
            await notify(ada, hello())
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        await run_action(spec_for(Fail), {}, actor=SYSTEM, organization_id=None, via="internal")
    assert await queued() == []
