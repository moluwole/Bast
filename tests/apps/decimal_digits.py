"""A small app (`database`, `mcp`, `realtime`; one global model) whose `Decimal` fields declare their digits and places
(17tnw2bu3a7): `qty` NUMERIC(18, 4), `rate` NUMERIC(6, 3), `shown` an `AsString` NUMERIC(5, 3), `plain` the default
NUMERIC(18, 2), `frac` all places NUMERIC(3, 3), `maybe` an optional NUMERIC(10, 4), `wide` an optional NUMERIC(38, 10). `Stock` is listed, read, created and updated on every door."""

from decimal import Decimal
from typing import Annotated, Any

from bast import Model, field, policy
from bast._context import Actor
from bast.types import AsString


class Stock(Model):
    """Quantities at 4 places, a tax rate at 3."""

    qty: Decimal = field(max_digits=18, decimal_places=4)
    rate: Decimal = field(max_digits=6, decimal_places=3, default=Decimal("0"))
    shown: Annotated[Decimal, AsString] = field(max_digits=5, decimal_places=3, default=Decimal("0"))
    plain: Decimal = Decimal("0")
    frac: Decimal = field(max_digits=3, decimal_places=3, default=Decimal("0"))  # a fraction: -0.999 to 0.999
    maybe: Decimal | None = field(max_digits=10, decimal_places=4, default=None)
    wide: Decimal | None = field(max_digits=38, decimal_places=10, default=None)  # past Python's 28-digit context

    class Meta:
        global_model = True
        expose = ["list", "get", "create", "update"]
        tools = ["list", "get", "create", "update"]


@policy("stocks.list")
@policy("stocks.get")
@policy("stocks.create")
@policy("stocks.update")
def _anyone(actor: Actor, record: Any | None) -> bool:
    return True
