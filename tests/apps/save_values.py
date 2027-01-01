"""A small app (`database`, `audit`, `mcp`, `realtime`; one global model) whose action's own code writes values its model
refuses (17tnw2bvkjp): a text that is too long in a field, and one in a hidden field."""

from typing import Any

from bast import Action, Context, Model, field, policy
from bast._context import Actor


class Parcel(Model):
    label: str = field(max_length=8)
    pin: str = field(max_length=4, hidden=True, default="0000")

    class Meta:
        global_model = True


@policy("parcels.send")
def _anyone(actor: Actor, record: Any | None) -> bool:
    return True


class SendParcel(Action):
    """Send a parcel."""

    policy = "parcels.send"
    tool = True

    async def handle(self, ctx: Context) -> str:
        await Parcel(label="label-that-is-too-long", pin="pin-that-is-too-long").save()
        return "sent"
