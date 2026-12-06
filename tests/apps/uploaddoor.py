"""Actions taking uploads, served over REST and GraphQL multipart (tests/uploads/test_rest_multipart.py,
tests/uploads/test_graphql_multipart.py)."""

import hashlib
from typing import Annotated, Any

from bast import Action, Context
from bast._context import Actor
from bast.policies import policy
from bast.storage import Accept, Upload


@policy("uploaddoor.never")
def never(actor: Actor, record: Any | None) -> bool:
    return False


class StoreFile(Action):
    """Save the uploaded file and say what arrived."""

    policy = "public"

    async def handle(
        self, ctx: Context, file: Annotated[Upload, Accept("text/csv", "text/plain")], note: str = "", tags: list[str] | None = None
    ) -> dict[str, Any]:
        data = await file.read()
        await file.save("saved/file.txt")
        return {
            "filename": file.filename,
            "content_type": file.content_type,
            "size": file.size,
            "text": data.decode(),
            "note": note,
            "tags": tags,
        }


class StoreOptional(Action):
    """An optional file, a text field and a number."""

    policy = "public"

    async def handle(self, ctx: Context, file: Upload | None = None, note: str | None = None, count: int = 0) -> dict[str, Any]:
        return {"sent": file is not None, "file": None if file is None else file.filename, "note": note, "count": count}


class StoreMany(Action):
    """Say what files arrived."""

    policy = "public"

    async def handle(self, ctx: Context, files: list[Upload]) -> list[str | None]:
        return [file.filename for file in files]


class StoreDenied(Action):
    """Never allowed: its handler would save the file."""

    policy = "uploaddoor.never"

    async def handle(self, ctx: Context, file: Upload) -> None:
        await file.save("denied/file.txt")


class StoreBroken(Action):
    """Reads the file, then fails."""

    policy = "public"

    async def handle(self, ctx: Context, file: Upload) -> None:
        await file.read()
        raise RuntimeError("broken")


class StoreWithData(Action):
    """A file and a JSON value: a file mapped into the JSON value is refused."""

    policy = "public"

    async def handle(self, ctx: Context, file: Upload, data: dict[str, Any] | None = None) -> str:
        return repr(data)


class DigestUpload(Action):
    """Hash the file as it streams, in small chunks (4 KB). Read-only, so GraphQL runs several of its
    fields at once."""

    policy = "public"
    mutates = False

    async def handle(self, ctx: Context, file: Upload) -> str:
        digest = hashlib.sha256()
        async for chunk in file.stream(4096):
            digest.update(chunk)
        return digest.hexdigest()


class Echo(Action):
    """No upload: echoes its text."""

    policy = "public"

    async def handle(self, ctx: Context, text: str) -> str:
        return text
