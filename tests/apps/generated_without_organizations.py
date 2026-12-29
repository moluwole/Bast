"""A global model with a plain `organization_id` in an app without `organizations`, for
tests/organizations/test_generated_organization.py (17tnw2bwxpk): the column is only a number there, as any other. Its
early input classes are built while this module is imported, before Bast knows that the app has no organizations.

It declares its models itself, so it is built with the `fresh_process` fixture."""

from typing import Any

from bast import Model, field, policy
from bast._context import Actor


class Parcel(Model):
    title: str = field(max_length=40)
    organization_id: int

    class Meta:
        global_model = True
        expose = ["create", "update"]
        tools = ["create", "update"]


EarlyInput = Parcel.input_model()
EarlyPatch = Parcel.input_model(partial=True)


@policy("parcels.create")
@policy("parcels.update")
def _anyone(actor: Actor, record: Any | None) -> bool:
    return True
