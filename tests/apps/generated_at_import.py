"""Global models whose rows each belong to an organization, for what is decided before the app's features are known, or
because one is off, in tests/organizations/test_generated_organization.py (17tnw2bwxpk).

- `Crate`'s input classes are built while this module is imported, and `StoreCrate` takes one;
- `Bay`, `Dock` and `Pier` have a belongs-to `Organization` (`home`) that needs a feature the tests leave off: `Bay` has no
  other, `Dock` a second one, and `Pier` annotates `home_id`, which then stays as a plain column;
- `Quay` and `Berth` have a second one too, after a `home` whose column is there in this app whatever is off;
- `Lease` has a belongs-to `Organization` and, declared after it, the `organization_id` that is its owner; `Referral` is a
  tenant model with a belongs-to `Organization`, which is an input like any other;
- `EARLY` holds the input classes of these, built while this module is imported;
- `Vault`'s policy refuses in its own words, as does that of `Chest`, a tenant model to compare with.

It declares its models itself, so it is built with the `fresh_process` fixture."""

from typing import Any

from bast import Action, Context, Model, field, policy
from bast._context import Actor
from bast.errors import PolicyDenied
from bast.organizations.models import Organization


class Crate(Model):
    title: str = field(max_length=40)
    organization_id: int

    class Meta:
        global_model = True


CrateInput: Any = Crate.input_model()


class StoreCrate(Action):
    """Store a crate."""

    policy = "crates.store"
    tool = True

    async def handle(self, ctx: Context, crate: CrateInput) -> Crate:  # pyright: ignore[reportInvalidTypeForm, reportUnknownParameterType]
        stored = Crate(organization_id=ctx.organization_id, **crate.model_dump())  # pyright: ignore[reportUnknownMemberType]
        await stored.save()
        return stored


class Bay(Model):
    title: str = field(max_length=40)
    home: Organization = field(requires="jobs")

    class Meta:
        global_model = True
        expose = ["get", "create"]


class Dock(Model):
    title: str = field(max_length=40)
    home: Organization = field(requires="jobs")
    operator: Organization
    operator_id: int

    class Meta:
        global_model = True
        expose = ["create"]


class Pier(Model):
    title: str = field(max_length=40)
    home: Organization = field(requires="jobs")
    home_id: int

    class Meta:
        global_model = True
        expose = ["create"]


class Quay(Model):
    title: str = field(max_length=40)
    home: Organization = field(requires="jobs")
    home_id: int
    operator: Organization
    operator_id: int

    class Meta:
        global_model = True


class Berth(Model):
    title: str = field(max_length=40)
    home: Organization = field(requires="organizations")
    operator: Organization
    operator_id: int

    class Meta:
        global_model = True


class Lease(Model):
    title: str = field(max_length=40)
    broker: Organization
    broker_id: int
    organization_id: int

    class Meta:
        global_model = True
        expose = ["create"]


class Referral(Model):
    title: str = field(max_length=40)
    partner: Organization
    partner_id: int


EARLY: Any = {
    (each.__name__, partial): each.input_model(partial=partial)
    for each in (Crate, Dock, Quay, Berth, Lease, Referral)
    for partial in (False, True)
}


class Vault(Model):
    title: str = field(max_length=40)
    organization_id: int

    class Meta:
        global_model = True
        expose = ["create"]
        tools = ["create"]


class Chest(Model):
    title: str = field(max_length=40)

    class Meta:
        expose = ["create"]
        tools = ["create"]


@policy("crates.store")
@policy("bays.get")
@policy("bays.create")
@policy("docks.create")
@policy("piers.create")
@policy("leases.create")
def _anyone(actor: Actor, record: Any | None) -> bool:
    return True


@policy("vaults.create")
@policy("chests.create")
def _closed(actor: Actor, record: Any | None) -> bool:
    raise PolicyDenied("Nothing is stored on a Sunday")
