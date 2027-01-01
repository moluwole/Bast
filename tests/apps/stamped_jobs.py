"""A stamped model and a job that writes it (tests/jobs/test_job_stamps.py): which user a job's writes are stamped
with depends on who queued it."""

from typing import Any

from bast import Context, Job, UserStamps, policy
from bast import field as model_field
from bast._context import Actor


class StampedNote(UserStamps):
    text: str = model_field(max_length=40)

    class Meta:
        global_model = True


@policy("stamped_jobs.anyone")
def _anyone(actor: Actor, record: Any | None) -> bool:
    return True


class WriteNote(Job):
    """Create a note, or change the one `note_id` names."""

    policy = "stamped_jobs.anyone"

    async def handle(self, ctx: Context, text: str, note_id: int | None = None) -> None:
        if note_id is None:
            await StampedNote(text=text).save()
            return
        note = await StampedNote.find_or_fail(note_id)
        note.text = text
        await note.save()
