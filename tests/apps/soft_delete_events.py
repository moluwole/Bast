"""The app for tests/subscriptions/test_soft_delete_events.py: built with `database`, `auth`, `organizations`,
`audit` and `realtime`. `Memo` is an organization's soft-delete row that opted into every change.

It declares its model itself, so it is built with the `fresh_process` fixture.
"""

from typing import Any

from bast import SoftDelete, field, policy
from bast._context import Actor


class Memo(SoftDelete):
    text: str = field(max_length=80)

    class Meta:
        expose = ["list", "get"]
        subscriptions = True


@policy("memos.list")
@policy("memos.get")
def _anyone(actor: Actor, record: Any | None) -> bool:
    return True
