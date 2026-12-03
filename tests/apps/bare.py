"""A kernel-only app: one public action, no models, no database (tests/test_no_database.py)."""

from decimal import Decimal
from typing import Final

from pydantic import BaseModel

from bast import Action, Context

PRICE: Final = Decimal("2.50")


class QuoteOut(BaseModel):
    symbol: str
    total: Decimal


class Quote(Action):
    """Price a quantity of a symbol at a fixed price."""

    policy = "public"
    mutates = False

    async def handle(self, ctx: Context, symbol: str, quantity: int) -> QuoteOut:
        return QuoteOut(symbol=symbol, total=PRICE * quantity)
