"""A model with a hidden field whose name matches no sensitive-key pattern, for the audit
redaction tests (tests/test_audit_hidden.py): its CRUD actions, an action taking its input model
(flat, in a list and in a dict) and a job taking it as an argument and as a model input.

It declares its model itself, so it is built with the `fresh_process` fixture: importing it again
registers the model, its policies, actions and job inside that test's registry snapshot.
"""

from typing import TYPE_CHECKING, Any

from pydantic import BaseModel

from bast import Action, Context, Job, Model, field, policy
from bast._context import Actor


class Locker(Model):
    label: str
    pin_code: str = field(hidden=True, read_only=False)

    class Meta:
        global_model = True
        expose = ["get", "create", "update"]


class Keycard(Model):
    """A hidden field with a default: read-only by default, so the generated inputs refuse it."""

    label: str
    digest: str | None = field(default=None, hidden=True)

    class Meta:
        global_model = True
        expose = ["get", "create", "update"]


if TYPE_CHECKING:  # generated at runtime: the type checker sees a plain pydantic model
    LockerInput = BaseModel
    LockerPatch = BaseModel
else:
    LockerInput = Locker.input_model()
    LockerPatch = Locker.input_model(partial=True)


@policy("lockers.get")
@policy("lockers.create")
@policy("lockers.update")
@policy("lockers.stash")
@policy("lockers.seal")
@policy("keycards.get")
@policy("keycards.create")
@policy("keycards.update")
def _users(actor: Actor, record: Any | None) -> bool:
    return actor.type == "user"


class StashLockers(Action):
    """Stash lockers given as model inputs: one flat, a list of them, and patches by label."""

    policy = "lockers.stash"

    async def handle(
        self,
        ctx: Context,
        locker: LockerInput,
        more: list[LockerInput],
        patches: dict[str, LockerPatch],
    ) -> int:
        stashed: list[BaseModel] = [locker, *more, *patches.values()]
        return len(stashed)


class SealLocker(Job):
    """Seal a locker with a new pin (an argument) and a replacement (a model input)."""

    policy = "lockers.seal"
    resource = Locker

    async def handle(self, ctx: Context, pin_code: str, replacement: LockerInput) -> None:
        return None


class RotateKey(Job):
    """Rotate a credential: the argument is named like a secret, the note is not."""

    policy = "lockers.seal"

    async def handle(self, ctx: Context, api_token: str, note: str) -> None:
        return None
