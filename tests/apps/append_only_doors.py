"""An append-only model with generated actions, for tests/models/test_append_only_doors.py."""

from typing import Any

from bast import AppendOnly, field, policy
from bast._context import Actor


class Receipt(AppendOnly):
    memo: str = field(max_length=40)

    class Meta:
        global_model = True
        expose = ["list", "get", "create"]
        tools = ["list", "get", "create"]


@policy("receipts.list")
@policy("receipts.get")
@policy("receipts.create")
def _anyone(actor: Actor, record: Any | None) -> bool:  # pyright: ignore[reportUnusedFunction]
    return True
