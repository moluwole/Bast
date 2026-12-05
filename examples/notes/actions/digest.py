from pydantic import BaseModel

import bast
from bast import Action, Actor, Context, Job, NotFound
from bast.auth import User
from bast.mail import send

from models.notes import Note


# --8<-- [start:job]
class MailDigest(Job):
    """Mail the caller a list of the notes they have pinned."""

    policy = "notes.digest"
    timeout = 60  # seconds a run may take before it is cancelled and counted as failed
    retries = 2  # tried again twice after a failure, waiting 5 and then 10 seconds

    async def handle(self, ctx: Context) -> None:
        if ctx.actor.id is None:
            raise NotFound("No such user")
        user = await User.find(int(ctx.actor.id))
        if user is None:
            raise NotFound("No such user")
        pinned = await Note.where(pinned=True).order_by("-updated_at").get()  # the scope: only this user's notes
        await ctx.progress(0, len(pinned), "writing the digest")
        lines = [f"- {note.title}" for note in pinned] or ["You have no pinned notes."]
        await send(user.email, "Your pinned notes", f"Hello {user.name},\n\n" + "\n".join(lines))
        await ctx.progress(len(pinned), len(pinned), "digest sent")
# --8<-- [end:job]


class JobQueued(BaseModel):
    """The answer to queueing a job: its id, for `job_status`."""

    job_id: str


# --8<-- [start:action]
class RequestDigest(Action):
    """Queue a mail of the caller's pinned notes; a worker sends it."""

    policy = "notes.digest"
    path = "/notes/digest"

    async def handle(self, ctx: Context) -> JobQueued:
        return JobQueued(job_id=await MailDigest.dispatch())
# --8<-- [end:action]


# --8<-- [start:handler]
@bast.on("note.pinned")
async def queue_digest(note: Note) -> None:
    """A handler runs after the commit, with no context: open one as the author to queue a job for them."""
    if note.author_id is None:
        return
    async with bast.context(actor=Actor("user", note.author_id), org=note.organization_id, label="pin digest"):
        await MailDigest.dispatch()
# --8<-- [end:handler]
