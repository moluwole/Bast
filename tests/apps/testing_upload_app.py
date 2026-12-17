"""An app for `bast.testing`'s upload helpers (tests/testing/test_uploads.py): built with `auth`,
`organizations`, `storage` and `mcp`, so an action taking an `Upload` is served through every door.

- `read_upload` (a tool): what arrived, its text, a note and the organization it ran in.
- `read_uploads`: the filename and text of each file of a list.
- `priced_upload`: the text of a file and the `Decimal` price sent beside it (a multipart field, or `_json`).
"""

from decimal import Decimal
from typing import Annotated, Any

from bast import Action, Context
from bast.storage import Accept, Upload


class ReadUpload(Action):
    """Say what file arrived, and what it says."""

    policy = "authenticated"
    tool = True

    async def handle(self, ctx: Context, file: Annotated[Upload, Accept("text/csv")], note: str = "") -> dict[str, Any]:
        return {
            "filename": file.filename,
            "content_type": file.content_type,
            "size": file.size,
            "text": (await file.read()).decode(),
            "note": note,
            "organization_id": ctx.organization_id,
        }


class ReadUploads(Action):
    """Say what files arrived."""

    policy = "authenticated"

    async def handle(self, ctx: Context, files: list[Upload]) -> list[dict[str, Any]]:
        return [{"filename": file.filename, "text": (await file.read()).decode()} for file in files]



class PricedUpload(Action):
    """Say what file arrived, and the price sent with it."""

    policy = "authenticated"

    async def handle(self, ctx: Context, file: Upload, price: Decimal) -> dict[str, Any]:
        return {"text": (await file.read()).decode(), "price": price}
