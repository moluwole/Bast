"""A small app (`database`, `audit`, `mcp`, `realtime`) for tests/test_change_log_doors.py: `Note`, a soft-delete model
whose changes are logged (`ChangeLogged`), served with every CRUD operation on every door, plus `restore_note` and
`purge_note` (a restore and a force delete) and `write_then_fail`, which saves a note and then fails. `Fragile` is a
logged soft-delete model whose soft-delete hook refuses. Every policy lets anyone in.

It declares its models itself, so it is built with the `fresh_process` fixture.
"""

from typing import Any

from bast import Action, ChangeLogged, Context, SoftDelete, field, policy
from bast._context import Actor
from bast.errors import InvalidInput

OPERATIONS = ["list", "get", "create", "update", "delete"]


class Note(SoftDelete, ChangeLogged):
    name: str = field(max_length=40)
    code: str | None = field(max_length=40, unique=True, default=None)

    class Meta:
        global_model = True
        expose = OPERATIONS
        tools = OPERATIONS


class Fragile(SoftDelete, ChangeLogged):
    name: str = field(max_length=40)

    class Meta:
        global_model = True

    async def _bast_soft_deleted(self, ctx: Context) -> None:
        await Note(name="written by the hook").save()
        raise InvalidInput("Fragile refuses to be deleted")


class RestoreNote(Action):
    """Restore a soft-deleted note."""

    policy = "public"
    tool = True
    path = "/notes/restore"

    async def handle(self, ctx: Context, note_id: int) -> dict[str, Any]:
        note = await Note.with_deleted().where(id=note_id).first()
        assert note is not None
        await note.restore()
        return {"id": note.id}


class PurgeNote(Action):
    """Force-delete a note, deleted or not."""

    policy = "public"
    tool = True
    path = "/notes/purge"

    async def handle(self, ctx: Context, note_id: int) -> dict[str, Any]:
        note = await Note.with_deleted().where(id=note_id).first()
        assert note is not None
        await note.force_delete()
        return {"id": note_id}


class WriteThenFail(Action):
    """Save a note, then fail: the action's transaction rolls back."""

    policy = "public"
    tool = True
    path = "/notes/write-then-fail"

    async def handle(self, ctx: Context) -> None:
        await Note(name="rolled back").save()
        raise InvalidInput("refused after writing")


def _anyone(actor: Actor, record: Any | None) -> bool:
    return True


for _op in OPERATIONS:
    policy(f"notes.{_op}")(_anyone)
