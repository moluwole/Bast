"""Global models whose rows each belong to an organization, taken as record parameters, for
tests/organizations/test_owned_records.py (17tnw2bvq8r).

- `Depot` belongs to one through a relation of its own name (`home`), is served by the generated get, update and
  delete, and opted into realtime; `Allowance` has a plain `organization_id` that may be NULL; `Permit` is named by a
  public id.
- `read_<name>` and `touch_<name>` take each of them, and Bast's own `Membership`, `Invitation` and `ApiKey`; `reach_<name>`
  opts out with `across_organizations`. `pair_up` takes two, and opts out of one; `public_reach` is a public one;
  `heir_reach` is a subclass of one that opts out, and does not itself.
- `SeeMember` is a job taking a membership, `ReachMember` one that opts out. `RAN` keeps what their `handle` was given;
  `PublicSeeMember` and `PublicInside` are a public job and a public `internal` action, which start with no opt-out.

It declares its models itself, so it is built with the `fresh_process` fixture."""

from typing import Any
from uuid import UUID, uuid4

from bast import Action, Context, Job, Model, field, policy
from bast._context import Actor
from bast.actions import registry
from bast.auth.models import ApiKey
from bast.organizations.models import Invitation, Membership, Organization

OPERATIONS = ["list", "get", "update", "delete"]
RAN: list[tuple[str, int]] = []


class Depot(Model):
    title: str = field(max_length=40)
    home: Organization
    home_id: int

    class Meta:
        global_model = True
        expose = OPERATIONS
        tools = OPERATIONS
        subscriptions = True


class Allowance(Model):
    title: str = field(max_length=40)
    organization_id: int | None

    class Meta:
        global_model = True


class Permit(Model):
    uid: UUID = field(unique=True, default=uuid4, read_only=True)
    title: str = field(max_length=40)
    organization_id: int

    class Meta:
        global_model = True
        public_id = "uid"
        expose = ["list", "get"]
        subscriptions = True


@policy("owned_records.anyone")
def _anyone(actor: Actor, record: Any | None) -> bool:
    return True


for _operation in OPERATIONS:
    policy(f"depots.{_operation}")(_anyone)
for _operation in ("list", "get"):
    policy(f"permits.{_operation}")(_anyone)

TAKEN: dict[str, type[Model]] = {
    "depot": Depot, "allowance": Allowance, "permit": Permit,
    "membership": Membership, "invitation": Invitation, "api_key": ApiKey,
}  # fmt: skip


def _declare(verb: str, key: str, model: type[Model], *, mutates: bool, across: bool) -> None:
    async def handle(self: Any, ctx: Context, target: Any) -> dict[str, Any]:
        RAN.append((f"{verb}_{key}", target.id))
        return {"id": target.id}

    handle.__annotations__["target"] = model
    body = {
        "__module__": __name__, "__doc__": f"{verb} one {key}.", "name": f"{verb}_{key}", "path": f"/{verb}/{key}",
        "policy": "owned_records.anyone", "mutates": mutates, "tool": True, "handle": handle,
        "across_organizations": ("target",) if across else (),
    }  # fmt: skip
    type(f"{verb}_{key}".title().replace("_", ""), (Action,), body)


for _key, _model in TAKEN.items():
    _declare("read", _key, _model, mutates=False, across=False)
    _declare("touch", _key, _model, mutates=True, across=False)
    _declare("reach", _key, _model, mutates=False, across=True)


class PairUp(Action):
    """Take a depot of the caller's organization, and any organization's allowance."""

    policy = "owned_records.anyone"
    tool = True
    path = "/pair-up"
    across_organizations = ("allowance",)

    async def handle(self, ctx: Context, depot: Depot | None = None, allowance: Allowance | None = None) -> dict[str, Any]:
        return {"depot": depot and depot.id, "allowance": allowance and allowance.id}


class PublicReach(Action):
    """A public action, which runs in no organization, that takes any organization's depot."""

    policy = "public"
    across_organizations = ("depot",)

    async def handle(self, ctx: Context, depot: Depot) -> dict[str, Any]:
        return {"id": depot.id, "organization": ctx.organization_id}


class HeirReach(registry["reach_depot"].action_cls):
    """A subclass of an action that opts out: it does not inherit that."""

    path = "/heir-reach"
    tool = True


class PublicInside(Action):
    """A public action only the app's own code calls."""

    policy = "public"
    internal = True

    async def handle(self, ctx: Context, member: Membership) -> dict[str, Any]:
        RAN.append(("public_inside", member.id))
        return {"id": member.id}


class PublicSeeMember(Job):
    """A public job."""

    policy = "public"

    async def handle(self, ctx: Context, member: Membership) -> None:
        RAN.append(("public_see_member", member.id))


class SeeMember(Job):
    """Take a membership of the organization it runs in."""

    policy = "owned_records.anyone"

    async def handle(self, ctx: Context, member: Membership) -> None:
        RAN.append(("see_member", member.id))


class ReachMember(Job):
    """Take any organization's membership."""

    policy = "owned_records.anyone"
    across_organizations = ("member",)

    async def handle(self, ctx: Context, member: Membership) -> None:
        RAN.append(("reach_member", member.id))
