"""A kernel-only app whose one action asks the AI module (tests/ai/test_calling.py)."""

from bast import Action, Context


class Ask(Action):
    """Ask the default model a question."""

    policy = "public"
    mutates = False

    async def handle(self, ctx: Context, question: str) -> str:
        from bast import ai

        return await ai.generate(question)
