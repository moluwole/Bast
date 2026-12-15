"""The AI doors' test app (tests/ai/test_doors.py): two actions served as tools, each calling the model.

- `summarise` answers `ai.generate`'s text; `read_count` answers the `Count` that `ai.extract` parses.

`bast.ai` is imported inside the handlers only, as an app that may run with the `ai` feature off does it.
"""

from pydantic import BaseModel

from bast import Action, Context, policy
from bast._context import Actor


class Count(BaseModel):
    count: int


@policy("ai_doors.use")
def _anyone(actor: Actor, record: object | None) -> bool:  # pyright: ignore[reportUnusedFunction]
    return True


class Summarise(Action):
    """Summarise a text with the model (a tool)."""

    policy = "ai_doors.use"
    tool = True
    mutates = False

    async def handle(self, ctx: Context, text: str) -> dict[str, str]:
        from bast import ai

        return {"summary": await ai.generate(text)}


class ReadCount(Action):
    """Read a count out of a text with the model (a tool)."""

    policy = "ai_doors.use"
    tool = True
    mutates = False

    async def handle(self, ctx: Context, text: str) -> dict[str, int]:
        from bast import ai

        return {"count": (await ai.extract(Count, text)).count}
