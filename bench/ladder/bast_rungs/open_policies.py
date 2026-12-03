"""Rung 2: no authentication, so every action is open to anyone."""

from typing import Any

from bast import Actor, policy


def anyone(actor: Actor, record: Any | None = None) -> bool:
    return True


policy("orders.list")(anyone)
policy("orders.approve")(anyone)
