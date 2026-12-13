"""The app of the realtime rung: the WebSocket door alone (`realtime`, memory broker), no database, so the
numbers are the door's own cost: framing, the pipeline per call, and push fan-out.

    REALTIME_BROKER=memory APP_KEY=... granian --interface asgi --factory bench.ladder.realtime_app:create_app
"""

from typing import Any

from bast import Action, Bast, Context, realtime

realtime.channel("ticks", policy="public")


class Echo(Action):
    """Answer `text`: one call through the pipeline and back."""

    policy = "public"
    mutates = False

    async def handle(self, ctx: Context, text: str) -> dict[str, Any]:
        return {"text": text}


class Tick(Action):
    """Publish `n` and when it was sent (`sent`, the publisher's clock) on "ticks"."""

    policy = "public"
    mutates = False

    async def handle(self, ctx: Context, n: int, sent: float) -> dict[str, Any]:
        realtime.publish("ticks", {"n": n, "sent": sent})
        return {"n": n}


def create_app() -> Bast:
    return Bast(modules=[__name__], features=("realtime",))
