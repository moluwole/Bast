"""A global model with a plain `organization_id` in an app without `organizations`, for
tests/organizations/test_owned_records.py (17tnw2bvq8r) and test_owned_lists.py (17tnw2bwgk3): the column is only a number there.

It declares its models itself, so it is built with the `fresh_process` fixture."""

from typing import Any

from bast import Action, Context, Model, field, policy
from bast._context import Actor


class Parcel(Model):
    title: str = field(max_length=40)
    organization_id: int | None

    class Meta:
        global_model = True
        expose = ["list"]


class OpenParcel(Action):
    """Open any parcel."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context, parcel: Parcel) -> dict[str, Any]:
        return {"id": parcel.id}


class OpenAnyParcel(Action):
    """Open any parcel, in an app that may have organizations on elsewhere."""

    policy = "public"
    tool = True
    across_organizations = ("parcel",)

    async def handle(self, ctx: Context, parcel: Parcel) -> dict[str, Any]:
        return {"id": parcel.id}


@policy("parcels.list")
def _anyone(actor: Actor, record: Any | None) -> bool:
    return True
