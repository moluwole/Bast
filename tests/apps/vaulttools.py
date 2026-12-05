"""A small app (`database`, no table used) for the MCP tool door and hidden fields: tool actions taking an input model built
from a model with a hidden field (read-only by default) and from one with a write-only opt-in field.

`RAN` records every call that reached a handler, so a refused call can be shown not to have run."""

from typing import TYPE_CHECKING

from pydantic import BaseModel

from bast import Action, Context, Model, field

RAN: list[str] = []


class Keycard(Model):
    """A hidden field, read-only by default: the generated input has no property for it."""

    label: str
    digest: str | None = field(default=None, hidden=True)

    class Meta:
        global_model = True


class Locker(Model):
    """A write-only opt-in: clients send the pin, nothing returns it."""

    label: str
    pin_code: str = field(hidden=True, read_only=False)

    class Meta:
        global_model = True


if TYPE_CHECKING:  # generated at runtime: the type checker sees a plain pydantic model
    KeycardInput = BaseModel
    LockerInput = BaseModel
else:
    KeycardInput = Keycard.input_model()
    LockerInput = Locker.input_model()


class IssueKeycard(Action):
    """Issue a keycard."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context, card: KeycardInput) -> str:
        RAN.append("issue_keycard")
        return "issued"


class StashLocker(Action):
    """Stash a locker."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context, locker: LockerInput) -> str:
        RAN.append("stash_locker")
        return "stashed"
