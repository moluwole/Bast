"""The app for tests/subscriptions/test_soft_delete_events.py: built with `database`, `auth`, `organizations`,
`audit` and `realtime`. `Memo` is an organization's soft-delete row that opted into every change. `GuardedMemo`'s
soft-delete hook emits "memo.guarded" and changes every `Memo`, then refuses a row whose text is "refuse".

It declares its model itself, so it is built with the `fresh_process` fixture.
"""

from typing import Any

from bast import SoftDelete, field, policy
from bast._context import Actor, Context
from bast.errors import InvalidInput


class Memo(SoftDelete):
    text: str = field(max_length=80)

    class Meta:
        expose = ["list", "get"]
        subscriptions = True


@policy("memos.list")
@policy("memos.get")
def _anyone(actor: Actor, record: Any | None) -> bool:
    return True


class GuardedMemo(SoftDelete):
    text: str = field(max_length=80)

    async def _bast_soft_deleted(self, ctx: Context) -> None:
        ctx.emit("memo.guarded", {"id": self.id})
        for memo in await Memo.where().get():
            memo.text = f"guarded by {self.id}"
            await memo.save()
        if self.text == "refuse":
            raise InvalidInput("refused by the hook")
