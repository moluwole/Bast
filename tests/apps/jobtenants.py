"""A tenant model and a queued handler of its event, for the tenancy test of queued event handlers
(tests/jobs/test_durable_events.py), built beside tests/apps/jobshop.py.

It declares its model itself, so it is built with the `fresh_process` fixture (the jobs `build`
fixture uses it): importing it again registers the model and the handler, with an empty `seen`.
"""

from bast import Context, Job, Model
from bast.events import on


class Parcel(Model):
    label: str
    organization_id: int  # typing-only declaration of the generated tenant column


seen: list[tuple[int | None, int]] = []
"""`(organization, parcel id)` of every run of `remember_parcel` that reached the handler."""


@on("parcel.sent", queued=True)
async def remember_parcel(ctx: Context, payload: Parcel) -> None:
    seen.append((ctx.organization_id, payload.id))


class ChunkedParcels(Job):
    """Save a parcel for each of rows 1..4, two rows a chunk; row 3's parcel names organization
    `other` (a write into another organization)."""

    policy = "jobs.anyone"

    async def handle(self, ctx: Context, other: int) -> None:
        async for batch in ctx.chunks([1, 2, 3, 4], size=2):
            for row in batch:
                parcel = Parcel(label=f"row {row}")
                if row == 3:
                    parcel.organization_id = other
                await parcel.save()
