"""A job runs as the actor that queued it, so its writes are stamped as that actor's would be (17tnw2bu95x): a job a
user queued stamps that user, and a job the system queued (the scheduler, `system("dispatch")`) leaves the stamps
NULL."""

import sys

from bast._context import Actor, context
from bast.auth import User, hash_password
from bast.jobs import run_pending
from tests.jobs.conftest import SYSTEM, Build

MODULE = "tests.apps.stamped_jobs"


def stamped() -> object:
    return sys.modules[MODULE]


async def a_user() -> int:
    async with context(actor=SYSTEM, org=None):
        user = User(email="ada@x.io", password_hash=hash_password("correct horse"), name="Ada")
        await user.save()
    return user.id


async def stamps() -> list[tuple[str, int | None, int | None]]:
    model = stamped().StampedNote  # pyright: ignore[reportAttributeAccessIssue]
    async with context(actor=SYSTEM, org=None):
        rows = await model.where().get()
    return [(row.text, row.created_by_id, row.updated_by_id) for row in rows]


async def test_a_job_a_user_queued_stamps_that_user(build: Build) -> None:
    await build(modules=[MODULE])
    user_id = await a_user()
    job = stamped().WriteNote  # pyright: ignore[reportAttributeAccessIssue]
    async with context(actor=Actor(type="user", id=str(user_id), roles=frozenset()), org=None):
        await job.dispatch(text="by ada")
    assert await run_pending() == 1
    assert await stamps() == [("by ada", user_id, user_id)]


async def test_a_job_the_system_queued_leaves_the_stamps_null(build: Build) -> None:
    await build(modules=[MODULE])
    user_id = await a_user()
    model = stamped().StampedNote  # pyright: ignore[reportAttributeAccessIssue]
    async with context(actor=Actor(type="user", id=str(user_id), roles=frozenset()), org=None):
        note = model(text="by ada")
        await note.save()
    job = stamped().WriteNote  # pyright: ignore[reportAttributeAccessIssue]
    async with context(actor=SYSTEM, org=None):
        await job.dispatch(text="new")
        await job.dispatch(text="changed", note_id=note.id)
    assert await run_pending() == 2
    assert sorted(await stamps()) == [("changed", user_id, None), ("new", None, None)]
