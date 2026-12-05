from bast import Model, field

from models.notes import Note


class NoteFile(Model):
    """A file attached to a note. The bytes live on the disk, at `path`; this row is the record of them."""

    note: Note
    filename: str = field(max_length=200, read_only=True)
    content_type: str = field(max_length=100, read_only=True)
    path: str = field(max_length=300, read_only=True, hidden=True)
    author_id: str | None = field(read_only=True, default=None)

    class Meta:
        expose = ["list", "get"]  # files are created by the AttachFile action
