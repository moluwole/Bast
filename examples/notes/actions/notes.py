import logging
from typing import Annotated

from pydantic import StringConstraints

import bast
from bast import Action, Context, InvalidInput

from models.notes import Note, Notebook

log = logging.getLogger("notes")

# Validation and errors: surrounding spaces are removed, then the title must be 1 to 200 characters
Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


class CreateNote(Action):
    """Write a new note in a notebook. The caller becomes its author."""

    policy = "notes.create"
    path = "/notes"

    async def handle(self, ctx: Context, notebook: Notebook, title: Title, body: str = "") -> Note:
        if await Note.where(notebook_id=notebook.id, title=title).count():
            raise InvalidInput(
                "This notebook already has a note with that title",
                details={"title": {"code": "title_taken", "message": "Already used in this notebook"}},
            )
        note = Note(notebook_id=notebook.id, title=title, body=body, author_id=ctx.actor.id)
        await note.save()
        return note


class CountNotes(Action):
    """How many notes the caller can see."""

    policy = "notes.count"
    mutates = False

    async def handle(self, ctx: Context) -> dict[str, int]:
        return {"notes": await Note.query().count()}


@bast.on("note.pinned")
async def log_pin(note: Note) -> None:
    log.warning("note %s was pinned", note.id)
