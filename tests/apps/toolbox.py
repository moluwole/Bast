"""A kernel-only app for the MCP tool door: marked actions of every outcome, and one unmarked action."""

from bast import Action, Actor, Context, policy


@policy("toolbox.refused")
def _never(actor: Actor, record: object | None) -> bool:
    return False


class Echo(Action):
    """Echo the text back."""

    policy = "public"
    mutates = False
    tool = True

    async def handle(self, ctx: Context, text: str) -> dict[str, str]:
        return {"text": text}


class Note(Action):
    """Save a note (the docstring; the tool description says otherwise)."""

    policy = "public"
    tool = True
    tool_description = "Write a note."

    async def handle(self, ctx: Context, text: str) -> dict[str, str]:
        ctx.emit("note.saved", {"text": text})
        return {"saved": text}


class Hidden(Action):
    """Not marked: REST and GraphQL serve it, the tool door does not."""

    policy = "public"
    mutates = False

    async def handle(self, ctx: Context) -> dict[str, str]:
        return {"hidden": "yes"}


class Boom(Action):
    """Fail with an internal error."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context) -> dict[str, str]:
        raise RuntimeError("secret detail")


class Refused(Action):
    """Refused for everyone by its policy."""

    policy = "toolbox.refused"
    tool = True

    async def handle(self, ctx: Context) -> dict[str, str]:
        return {"refused": "never"}


class Odd(Action):
    """Return a value the serializer cannot render."""

    policy = "public"
    mutates = False
    tool = True

    async def handle(self, ctx: Context) -> object:
        return object()
