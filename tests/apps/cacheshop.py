"""A small app with the `cache` feature on (memory store): the shop models, their policies, and actions that
write, declare `invalidates`, or fail after writing. Declares no models of its own (ruling R7)."""

from typing import Any

from bast import Action, Context, policy
from bast._context import Actor
from bast.app import Bast
from bast.settings import Settings
from tests.conftest import ALL_FEATURES
from tests.support.shop_models import Country, Customer

FEATURES = (*ALL_FEATURES, "cache")


def _member(actor: Actor, record: Any | None) -> bool:
    return bool(actor.roles)


for _op in ("list", "get", "create", "update", "delete"):
    policy(f"customers.{_op}")(_member)
# Every order policy the shared shop actions name (`tests.support.shop_actions`, imported by other test modules):
# booting refuses an app whose registered actions name an unregistered policy.
for _name in ("orders.list", "orders.get", "orders.create", "orders.approve", "order_items.list", "users.me"):
    policy(_name)(_member)
policy("cacheshop.write")(_member)


class RefreshReport(Action):
    """Say the report changed (it is computed elsewhere): invalidates the `reports` tag once it commits."""

    policy = "cacheshop.write"
    invalidates = ("reports",)

    async def handle(self, ctx: Context, fail: bool = False) -> None:
        if fail:
            raise RuntimeError("refreshing failed")


class AddCountry(Action):
    """Add a country (a global model)."""

    policy = "cacheshop.write"

    async def handle(self, ctx: Context, name: str, code: str) -> Country:
        country = Country(name=name, code=code)
        await country.save()
        return country


class AddCustomerThenFail(Action):
    """Write a customer, then fail: the write is rolled back."""

    policy = "cacheshop.write"

    async def handle(self, ctx: Context, name: str) -> None:
        await Customer(name=name, email=f"{name}@x.io").save()
        raise RuntimeError("after the write")


def create_app(settings: Settings | None = None) -> Bast:
    return Bast(modules=[__name__], features=FEATURES, settings=settings)
