"""A job that catches a statement the database refused fails, stores nothing and is retried (17tnw2bwk0q)."""

import pytest

from bast._context import Context, context
from bast.auth import User
from bast.errors import InvalidInput
from bast.jobs import Job, run_pending
from bast.jobs.runtime import runtime
from tests.jobs.conftest import SYSTEM, Build, audit_entries, make_user


async def test_a_job_that_catches_a_refusal_fails_and_is_retried(build: Build) -> None:
    runs: list[int] = []

    class RefusedOnce(Job):
        """Save a user, then catch a refused `update()` on the first run only."""

        policy = "public"
        retries = 1
        backoff = 0

        async def handle(self, ctx: Context) -> None:
            runs.append(1)
            await User(email=f"run{len(runs)}@example.test", password_hash="x", name="Run").save()
            if len(runs) == 1:
                with pytest.raises(InvalidInput):
                    await User.where(email="a@example.test").update(email="b@example.test")

    await build()
    await make_user("a@example.test")
    await make_user("b@example.test")
    async with context(actor=SYSTEM, org=None):
        job_id = await RefusedOnce.dispatch()

    assert await run_pending() == 2
    status = await runtime().driver.get_status(job_id)
    assert status is not None and (status.state, status.attempts) == ("succeeded", 2)
    entries = await audit_entries(via="job")
    assert [(entry.outcome, entry.error) for entry in entries] == [("failed", "TransactionRolledBack"), ("succeeded", None)]
    async with context(actor=SYSTEM, org=None):
        emails = {user.email for user in await User.query().get()}
    assert emails == {"a@example.test", "b@example.test", "run2@example.test"}
