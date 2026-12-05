from bast import Action, Context

from models.memos import Memo


class WriteMemo(Action):
    """Write a memo. The caller becomes its author."""

    policy = "memos.write"
    path = "/memos"
    tool = True

    async def handle(self, ctx: Context, text: str) -> Memo:
        memo = Memo(text=text, author_id=ctx.actor.id)
        await memo.save()
        return memo


class ApproveMemo(Action):
    """Approve a memo. Owners and admins only."""

    policy = "memos.approve"
    tool = True

    async def handle(self, ctx: Context, memo: Memo) -> Memo:
        memo.approved = True
        await memo.save()
        ctx.emit("memo.approved", memo)
        return memo
