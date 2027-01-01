"""The app for tests/subscriptions/test_capture.py: built with `database`, `auth`, `organizations`, `audit` and (mostly) `realtime`.

- `Note`, an organization's row that opted into every change; `Plain`, one that opted into none; `Shared`, a
  global model that opted into `created`.
- The events `note.pinned` (a `Note` payload), `alert.raised` (JSON), `note.starred` (a `Note` payload that
  also has a queued handler) and `secret.leaked` (JSON, whose policy refuses everyone).
"""

from typing import Any

from bast import Model, field, on, policy
from bast._context import Actor
from bast.subscriptions import subscription


class Note(Model):
    text: str = field(max_length=80)

    class Meta:
        expose = ["list", "get"]
        subscriptions = True


class NoteHold(Model):
    """A row that points at a `Note` with no `on_delete`, so the note cannot be deleted (17tnw2buwg0)."""

    note: Note


class Plain(Model):
    text: str = field(max_length=80)


class Shared(Model):
    text: str = field(max_length=80)

    class Meta:
        global_model = True
        expose = ["list", "get"]
        subscriptions = ["created"]


@policy("notes.list")
@policy("notes.get")
@policy("shareds.list")
@policy("shareds.get")
@policy("alerts.read")
def _anyone(actor: Actor, record: Any | None) -> bool:
    return True


@policy("secrets.read")
def _nobody(actor: Actor, record: Any | None) -> bool:
    return False


subscription("note.pinned", model=Note)
subscription("note.starred", model=Note)
subscription("alert.raised", policy="alerts.read")
subscription("secret.leaked", policy="secrets.read")


@on("note.starred", queued=True)
async def _star(ctx: Any, payload: Any) -> None:
    return None
