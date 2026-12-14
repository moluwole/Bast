"""A kernel-only app with one public action taking a JSON tree (tests/test_json_depth_doors.py)."""

from typing import Any

from bast import Action, Context


class EchoTree(Action):
    """Answer the tree it was given."""

    policy = "public"
    mutates = False

    async def handle(self, ctx: Context, tree: dict[str, Any]) -> dict[str, Any]:
        return {"tree": tree}
