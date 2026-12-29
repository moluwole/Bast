"""Actions whose inputs can be large, for what one audit entry keeps of them (tests/test_audit_size.py)."""

from typing import Any

from bast import Action, Context, RateLimit, record_event


class KeepText(Action):
    """Take text of any length."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context, text: str) -> bool:
        return True


class KeepData(Action):
    """Take JSON of any shape."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context, data: dict[str, Any]) -> bool:
        return True


class KeepTwo(Action):
    """Take two inputs of any shape."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context, first: dict[str, Any], second: dict[str, Any]) -> bool:
        return True


class KeepLimited(Action):
    """Take text of any length, at most once a minute; over that, the action still runs."""

    policy = "public"
    tool = True
    rate_limits = (RateLimit("1/minute", by="ip", refuse="pass"),)

    async def handle(self, ctx: Context, text: str) -> bool:
        return True


class NoteData(Action):
    """Record a business event with the caller's JSON."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context, data: dict[str, Any]) -> bool:
        await record_event("data.noted", metadata=data)
        return True
