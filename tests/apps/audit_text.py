"""A small app (`database`, `audit`, `mcp`, `realtime`) for tests/test_audit_text.py: actions that take text, a number
or JSON from any caller and refuse it, accept it or save it, so the entry each leaves can be read back.

It declares its model itself, so it is built with the `fresh_process` fixture."""

from typing import Any

from bast import Action, ChangeLogged, Context, field, record_event
from bast.errors import InvalidInput


class Memo(ChangeLogged):
    """A row whose changes are logged, holding JSON of any shape."""

    data: dict[str, Any] = field(default={})

    class Meta:
        global_model = True


class RefuseText(Action):
    """Refuse the text."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context, text: str) -> dict[str, Any]:
        raise InvalidInput("not this text")


class SaveBesideText(Action):
    """Save a memo that does not hold the text."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context, text: str) -> dict[str, Any]:
        await Memo(data={}).save()
        return {"ok": True}


class RefuseData(Action):
    """Refuse the JSON object."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context, data: dict[str, Any]) -> dict[str, Any]:
        raise InvalidInput("not this data")


class TakeNumber(Action):
    """Accept the number."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context, number: float) -> dict[str, Any]:
        return {"ok": True}


class SaveMemo(Action):
    """Save a memo holding the JSON object."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context, data: dict[str, Any]) -> dict[str, Any]:
        await Memo(data=data).save()
        return {"ok": True}


class NoteEvent(Action):
    """Record a business event about the JSON object."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context, data: dict[str, Any]) -> dict[str, Any]:
        await record_event("memo.noted", before={}, after=data, metadata=data)
        return {"ok": True}


class ChangeMemo(Action):
    """Give the only memo another JSON object."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context, data: dict[str, Any]) -> dict[str, Any]:
        memo = await Memo.query().first_or_fail()
        memo.data = data
        await memo.save()
        return {"ok": True}
