"""A kernel-only app whose one public action fails (tests/test_cors.py: a 500 still carries CORS headers)."""

from bast import Action, Context


class Boom(Action):
    """Always fails with an unexpected error."""

    policy = "public"
    mutates = False

    async def handle(self, ctx: Context) -> dict[str, str]:
        raise RuntimeError("boom")
