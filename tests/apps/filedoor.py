"""A public action that reads a file from the default disk (tests/storage/test_fail_closed.py)."""

from bast import Action, Context
from bast.storage import disk


class ReadSharedFile(Action):
    """Return a stored file's text: public, so a caller may come with no organization."""

    policy = "public"
    mutates = False

    async def handle(self, ctx: Context, path: str) -> str:
        return (await disk().read(path)).decode()
