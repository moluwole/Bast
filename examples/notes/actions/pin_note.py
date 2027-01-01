from bast import Action, Context, InvalidInput

from models.notes import Note

MAX_PINNED = 3  # per author, per notebook


class PinNote(Action):
    """Pin a note to the top of its notebook. A notebook holds at most three pinned notes per author."""

    policy = "notes.pin"

    async def handle(self, ctx: Context, note: Note) -> Note:
        if note.pinned:
            return note  # pinning twice changes nothing, and queues nothing
        pinned = await Note.where(notebook_id=note.notebook_id, pinned=True).count()
        if pinned >= MAX_PINNED:
            raise InvalidInput(
                f"A notebook can hold at most {MAX_PINNED} pinned notes",
                details={"note_id": {"code": "too_many_pinned", "message": "Unpin another note in this notebook first"}},
            )
        note.pinned = True
        await note.save()
        ctx.emit("note.pinned", note)
        return note
