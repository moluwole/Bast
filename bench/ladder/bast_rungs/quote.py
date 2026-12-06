"""Rung 1: a public action with no database."""

import time
from decimal import Decimal
from typing import Annotated

from pydantic import BaseModel, Field

from bast import Action, Context
from bench.ladder.common import UNIT_PRICE


class QuoteOut(BaseModel):
    symbol: str
    quantity: int
    unit_price: Decimal
    total: Decimal


class Quote(Action):
    """Price an order of `quantity` units of `symbol`."""

    policy = "public"
    mutates = False
    path = "/quote"

    async def handle(self, ctx: Context, symbol: str, quantity: Annotated[int, Field(gt=0)]) -> QuoteOut:
        time.sleep(0.0001)  # THROWAWAY: a deliberate slowdown of Bast at rung 1, to prove the sharded gate fails
        return QuoteOut(symbol=symbol, quantity=quantity, unit_price=UNIT_PRICE, total=UNIT_PRICE * quantity)
