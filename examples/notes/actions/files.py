import secrets
from datetime import datetime, timedelta
from typing import Annotated, Literal

from pydantic import BaseModel, Field

from bast import Action, Context, NotFound
from bast.storage import disk

from models.files import NoteFile
from models.notes import Note

UPLOAD_LIFETIME = timedelta(minutes=10)
DOWNLOAD_LIFETIME = timedelta(minutes=5)
MAX_FILE_BYTES = 2_000_000  # below UPLOAD_MAX_BYTES (10 MB), the ceiling Bast puts on every upload link


# --8<-- [start:upload]
class UploadTicket(BaseModel):
    """Where and how to upload the file: send `method` to `url` with `headers` and the file as the body."""

    file_id: int
    url: str
    method: str
    headers: dict[str, str]
    expires_at: datetime


class AttachFile(Action):
    """Start attaching a file to a note: records it, and returns a link to upload its bytes to."""

    policy = "notes.attach"

    async def handle(
        self,
        ctx: Context,
        note: Note,
        filename: Annotated[str, Field(min_length=1, max_length=200)],
        content_type: Literal["image/png", "image/jpeg", "application/pdf", "text/plain"],
    ) -> UploadTicket:
        path = f"notes/{note.id}/{secrets.token_hex(8)}"  # not the client's file name: it never reaches a path
        record = NoteFile(
            note_id=note.id, filename=filename, content_type=content_type, path=path, author_id=ctx.actor.id
        )
        await record.save()
        link = await disk().upload_link(
            path, expires_in=UPLOAD_LIFETIME, content_type=content_type, max_bytes=MAX_FILE_BYTES
        )
        return UploadTicket(
            file_id=record.id, url=link.url, method=link.method, headers=dict(link.headers), expires_at=link.expires_at
        )
# --8<-- [end:upload]


# --8<-- [start:download]
class DownloadTicket(BaseModel):
    """A link that downloads the file, and how many seconds it works for."""

    url: str
    expires_in: int


class DownloadFile(Action):
    """A five-minute download link for an attached file."""

    policy = "note_files.download"
    mutates = False

    async def handle(self, ctx: Context, note_file: NoteFile) -> DownloadTicket:
        if not await disk().exists(note_file.path):
            raise NotFound("This file has not been uploaded")
        url = await disk().download_link(note_file.path, expires_in=DOWNLOAD_LIFETIME, filename=note_file.filename)
        return DownloadTicket(url=url, expires_in=int(DOWNLOAD_LIFETIME.total_seconds()))
# --8<-- [end:download]
