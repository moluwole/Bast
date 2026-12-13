"""`SessionProvider.commit`: a context commits its transaction mid-way, and keeps going in the next.

The base for a job's chunked commits: what is committed stays when the rest of the context rolls
back, on a context's own session and on a REST request's joined session alike.
"""

import pytest

from bast._context import context, current_context, open_context, system
from bast.audit import AuditEntry
from bast.database import Database
from bast.database import session as session_module
from bast.hooks import get_hooks
from bast.organizations import Organization
from tests.support.shop_models import Customer

SYSTEM = system("test")


async def commit_now() -> None:
    provider = get_hooks().session
    assert provider is not None
    await provider.commit(current_context())


async def make_org() -> int:
    async with context(actor=SYSTEM, org=None):
        org = Organization(name="Acme", slug="acme")
        await org.save()
        return org.id


async def test_committed_work_survives_a_later_rollback(database: Database) -> None:
    org = await make_org()
    with pytest.raises(RuntimeError):
        async with context(actor=SYSTEM, org=org):
            await Customer(name="Ada", email="ada@example.com").save()
            await commit_now()
            await Customer(name="Bob", email="bob@example.com").save()
            raise RuntimeError("boom")
    async with context(actor=SYSTEM, org=org):
        assert sorted(c.name for c in await Customer.query().get()) == ["Ada"]


async def test_a_clean_exit_commits_what_follows_the_commit(database: Database) -> None:
    org = await make_org()
    async with context(actor=SYSTEM, org=org) as ctx:
        first = Customer(name="Ada", email="ada@example.com")
        await first.save()
        await commit_now()
        assert first.name == "Ada"  # still usable after the commit (nothing expired)
        session = ctx.session
        await Customer(name="Bob", email="bob@example.com").save()
        assert ctx.session is session  # the same session runs the next transaction
    async with context(actor=SYSTEM, org=org):
        assert sorted(c.name for c in await Customer.query().get()) == ["Ada", "Bob"]


async def test_a_context_that_committed_then_failed_is_audited_failed(database: Database) -> None:
    org = await make_org()
    with pytest.raises(RuntimeError):
        async with context(actor=SYSTEM, org=org, label="import"):
            await Customer(name="Ada", email="ada@example.com").save()
            await commit_now()
            raise RuntimeError("boom")
    async with context(actor=SYSTEM, org=None):
        [entry] = await AuditEntry.where(action="import").get()
    assert (entry.outcome, entry.error) == ("failed", "RuntimeError")


async def test_commit_on_the_joined_request_session(database: Database) -> None:
    org = await make_org()
    provider = get_hooks().session
    assert provider is not None
    with pytest.raises(RuntimeError):
        async with provider.request():
            async with open_context(
                actor=SYSTEM,
                org=org,
                via="internal",
                label="import",
                defer_events=True,
                read_only=False,
                audit_writes=False,
                join_request="finish",
            ) as ctx:
                state = session_module._request.get()  # pyright: ignore[reportPrivateUsage]
                assert state is not None and ctx.session is state.session  # it joined
                await Customer(name="Ada", email="ada@example.com").save()
                await commit_now()
                await Customer(name="Bob", email="bob@example.com").save()
                raise RuntimeError("boom")
    async with context(actor=SYSTEM, org=org):
        assert sorted(c.name for c in await Customer.query().get()) == ["Ada"]


async def test_a_commit_that_fails_on_a_clean_exit_fails_the_context(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The commit on a clean exit is the last thing that can fail: its error is the context's, nothing
    it wrote is stored, and its audit entry (`audit_writes`) says "failed" with that error's class."""

    class CommitRefused(Exception):
        pass

    async def refuse() -> None:
        raise CommitRefused("the database went away")

    org = await make_org()
    with pytest.raises(CommitRefused):
        async with context(actor=SYSTEM, org=org, label="import") as ctx:
            await Customer(name="Ada", email="ada@example.com").save()
            monkeypatch.setattr(ctx.session, "commit", refuse)
    monkeypatch.undo()
    async with context(actor=SYSTEM, org=org):
        assert await Customer.query().get() == []
    async with context(actor=SYSTEM, org=None):
        [entry] = await AuditEntry.where(action="import").get()
    assert (entry.outcome, entry.error) == ("failed", "CommitRefused")
