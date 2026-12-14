"""The `Upload` an action's `handle` receives, the `Accept` rules on it, and its input-model field.

    class ImportContacts(Action):
        \"\"\"Import contacts from a CSV file.\"\"\"

        policy = "contacts.import"

        async def handle(self, ctx: Context, file: Annotated[Upload, Accept("text/csv", max_bytes=5_000_000)]) -> int:
            rows = (await file.read()).decode().splitlines()
            ...

A parameter is `Upload`, `Upload | None` (defaulting to None) or `list[Upload]`, optionally inside
`Annotated[..., Accept(...)]`. Its input-model field (`UploadValue`) takes a reference string (the
`reference` of an upload link: JSON, GraphQL, MCP), a `SpooledPart` (only the multipart doors make
one), or, under the job runner's validation context only, the stored form `{disk, path,
organization_id}`. The pipeline turns that value into an `Upload` before the policy runs.

`Upload.filename` is the client's name for the file, kept as given: it is never used as a path, and
`save()` always takes an explicit one. Dumping the input model shows `"[upload]"` for an upload
field, never a reference, so no token reaches an audit entry or a log line through a dump.

This module imports nothing from `bast.storage` at import time (`bast.storage` re-exports it).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from tempfile import SpooledTemporaryFile
from typing import TYPE_CHECKING, Annotated, Any, Final, NoReturn

from pydantic import GetCoreSchemaHandler, GetJsonSchemaHandler, ValidationInfo
from pydantic.json_schema import JsonSchemaValue
from pydantic_core import CoreSchema, PydanticCustomError, core_schema

from bast.errors import ConfigurationError, InvalidInput

if TYPE_CHECKING:
    from bast.storage.base import Disk, StoredFile
    from bast.storage.disks import DiskView

MAX_REFERENCE_LENGTH: Final = 4096
"""The longest reference string an upload field accepts (a real one is far shorter)."""
PLACEHOLDER: Final = "[upload]"
"""What a dump of the input model shows for an upload field."""
REFERENCE_DESCRIPTION: Final = (
    "An upload reference: the `reference` of an upload link this app gave you, after the file was uploaded to it."
)
CHANGED: Final = "The upload changed after it was checked"
INVALID_REFERENCE: Final = "The upload reference is not valid"
"""The one message for every bad reference (the uniform refusal)."""
DEFAULT_MAX_FILES: Final = 20
"""The most files a `list[Upload]` parameter takes when its `Accept` sets no `max_files`."""
JOB_CONTEXT: Final = "bast_job"
"""The pydantic validation-context key only the job runner sets: it allows the stored form."""


def media_type(content_type: str) -> str:
    """`type/subtype` of a content type, lower-cased, without parameters (`Text/CSV; charset=utf-8`
    is `text/csv`): what the doors and `Accept` compare."""
    return content_type.split(";", 1)[0].strip().lower()


@dataclass
class SpooledPart:
    """A multipart file part, spooled to a temp file by a door. JSON cannot express one, so a client
    cannot forge it. The door that made it closes `file` when the request ends.

    `lock` is the spool's own: every `SpooledPart` and `Upload` over the same `file` must share it
    (a copy made with `dataclasses.replace` does), so concurrent reads of one spool never
    interleave their seeks and reads."""

    filename: str | None
    content_type: str
    size: int
    file: SpooledTemporaryFile[bytes]
    lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False, compare=False)

    def __repr__(self) -> str:
        return f"SpooledPart(filename={self.filename!r}, content_type={self.content_type!r}, size={self.size})"


@dataclass(frozen=True, init=False)
class Accept:
    """The rules on an `Upload` parameter: the content types it accepts (any, when none is given),
    the most bytes it may have (no limit of its own, when None) and, for a `list[Upload]` only, the
    most files it takes (`DEFAULT_MAX_FILES`, when None)."""

    content_types: tuple[str, ...]
    max_bytes: int | None
    max_files: int | None

    def __init__(self, *content_types: str, max_bytes: int | None = None, max_files: int | None = None) -> None:
        from bast.storage.base import check_content_type

        for content_type in content_types:
            try:
                check_content_type(content_type)
            except (TypeError, ValueError):
                raise ConfigurationError(
                    f"Accept({content_type!r}): not a content type (expected 'type/subtype')"
                ) from None
        if max_bytes is not None and (type(max_bytes) is not int or max_bytes < 1):
            raise ConfigurationError(f"Accept: max_bytes must be a positive int or None, got {max_bytes!r}")
        if max_files is not None and (type(max_files) is not int or max_files < 1):
            raise ConfigurationError(f"Accept: max_files must be a positive int or None, got {max_files!r}")
        object.__setattr__(self, "content_types", tuple(content_types))
        object.__setattr__(self, "max_bytes", max_bytes)
        object.__setattr__(self, "max_files", max_files)


@dataclass(frozen=True)
class UploadParam:
    """An `Upload` parameter of an action (`ActionSpec.upload_params`)."""

    name: str
    many: bool
    """`list[Upload]`."""
    optional: bool
    """`Upload | None`, defaulting to None."""
    accept: Accept | None
    max_files: int | None = None
    """For `list[Upload]`: the most files it takes (its input field's `max_length`); None otherwise."""


# --- the input-model field ----------------------------------------------------------------------------


def _refuse() -> NoReturn:
    # The message names no value: it may be a reference token.
    raise PydanticCustomError("upload", "An upload must be an upload reference (a string)")


def _job_form(value: dict[Any, Any]) -> dict[str, Any]:
    if set(value) != {"disk", "path", "organization_id"}:
        _refuse()
    disk, path, organization_id = value["disk"], value["path"], value["organization_id"]
    if not isinstance(disk, str) or not isinstance(path, str):
        _refuse()
    if organization_id is not None and type(organization_id) is not int:
        _refuse()
    return {"disk": disk, "path": path, "organization_id": organization_id}


def _validate(value: Any, info: ValidationInfo) -> str | SpooledPart | dict[str, Any]:
    if isinstance(value, str):
        if len(value) > MAX_REFERENCE_LENGTH:
            raise PydanticCustomError("upload_reference", INVALID_REFERENCE)
        return value
    if isinstance(value, SpooledPart):
        return value
    context: object = info.context
    if isinstance(value, dict) and isinstance(context, dict) and context.get(JOB_CONTEXT) is True:  # pyright: ignore[reportUnknownMemberType]
        return _job_form(value)  # pyright: ignore[reportUnknownArgumentType]
    _refuse()


def _placeholder(_value: Any) -> str:
    return PLACEHOLDER


class _UploadValueSchema:
    """The pydantic schema of `UploadValue`: validated by `_validate`, dumped as `"[upload]"`, and
    shown in JSON schema (the MCP tool schema) as a string."""

    def __get_pydantic_core_schema__(self, source: Any, handler: GetCoreSchemaHandler) -> CoreSchema:
        return core_schema.with_info_plain_validator_function(
            _validate,
            serialization=core_schema.plain_serializer_function_ser_schema(
                _placeholder, return_schema=core_schema.str_schema()
            ),
        )

    def __get_pydantic_json_schema__(self, schema: CoreSchema, handler: GetJsonSchemaHandler) -> JsonSchemaValue:
        return {"type": "string", "description": REFERENCE_DESCRIPTION}


UploadValue = Annotated[str | SpooledPart | dict[str, Any], _UploadValueSchema()]
"""The input-model field type of an `Upload` parameter (see the module docstring)."""


# --- the Upload --------------------------------------------------------------------------------------

type _Source = Callable[[int], AsyncIterator[bytes]]


class Upload:
    """A file an action received: from a disk (by reference) or from a multipart request (spooled).

    `filename` is the client's name for a multipart file (None for a reference), kept verbatim and
    never used as a path. `stored` is `(disk, full path)` while the file is on a disk (a reference,
    or after `save`), None for a spool that was not saved. `read()` and `stream()` refuse
    (InvalidInput) a file that has grown past the size checked when it was resolved."""

    def __init__(
        self,
        *,
        filename: str | None,
        content_type: str,
        size: int,
        source: _Source,
        stored: tuple[str, str] | None,
        view: DiskView | None,
    ) -> None:
        self.filename = filename
        self.content_type = content_type
        self.size = size
        self._source = source
        self._stored = stored
        self._view = view

    @classmethod
    def __get_pydantic_core_schema__(cls, source: Any, handler: GetCoreSchemaHandler) -> NoReturn:
        raise ConfigurationError(
            "Upload can only be the type of an action's `handle` parameter (Upload, Upload | None or "
            "list[Upload]), not part of a model, dataclass or other type"
        )

    @classmethod
    def _from_disk(cls, disk: Disk, path: str, *, view: DiskView, content_type: str, size: int) -> Upload:
        """The file at `path` on `disk` itself (organization prefix included), checked at `size`
        bytes; `view` is the organization view `save()` copies into."""

        def source(chunk_size: int) -> AsyncIterator[bytes]:
            return disk.stream(path, chunk_size=chunk_size)

        return cls(
            filename=None, content_type=content_type, size=size, source=source, stored=(disk.name, path), view=view
        )

    @classmethod
    def _from_spool(cls, part: SpooledPart) -> Upload:
        """The multipart file in `part`. Each stream keeps its own offset; a seek-and-read holds
        the spool's lock, shared by every `Upload` over it, so streams of one spool may run at once."""
        lock = part.lock

        def read_at(offset: int, size: int) -> bytes:
            part.file.seek(offset)
            return part.file.read(size)

        async def source(chunk_size: int) -> AsyncIterator[bytes]:
            offset = 0
            while True:
                async with lock:
                    if getattr(part.file, "_rolled", True):  # on disk: read in a thread
                        chunk = await asyncio.to_thread(read_at, offset, chunk_size)
                    else:  # still in memory: no I/O, so no thread hop
                        chunk = read_at(offset, chunk_size)
                if not chunk:
                    return
                offset += len(chunk)
                yield chunk

        return cls(
            filename=part.filename, content_type=part.content_type, size=part.size, source=source, stored=None, view=None
        )

    def __repr__(self) -> str:
        return f"Upload(filename={self.filename!r}, content_type={self.content_type!r}, size={self.size})"

    @property
    def stored(self) -> tuple[str, str] | None:
        """`(disk, full path)` while the file is on a disk; None for an unsaved spool."""
        return self._stored

    async def stream(self, chunk_size: int = 65536) -> AsyncIterator[bytes]:
        """The file in chunks of at most `chunk_size` bytes. InvalidInput if it holds more bytes
        than were checked (it was overwritten after the check)."""
        if type(chunk_size) is not int or chunk_size < 1:
            raise ValueError("chunk_size must be a positive int")
        chunks = self._source(chunk_size)
        seen = 0
        try:
            async for chunk in chunks:
                seen += len(chunk)
                if seen > self.size:
                    raise InvalidInput(CHANGED)
                yield chunk
        finally:
            close: Callable[[], Any] | None = getattr(chunks, "aclose", None)
            if close is not None:
                await close()

    async def read(self) -> bytes:
        """The whole file. InvalidInput if it holds more bytes than were checked."""
        return b"".join([chunk async for chunk in self.stream()])

    async def save(self, path: str, *, disk: str | None = None) -> StoredFile:
        """Store the file at `path`, an explicit path (never the client's filename), and return it.

        A multipart upload goes to `disk()` (the default, or `disk`): the current context's
        organization view. A referenced upload is copied (streamed) within the organization view it
        was resolved in, on its own disk or on `disk`; the original stays where it is.
        Afterwards, for either kind, `stored` names the saved copy and reads come from that copy
        (not from the spool or the original)."""
        from bast.storage.disks import disk as get_disk

        if self._view is None:
            target = get_disk(disk)
        elif disk is None or disk == self._view.name:
            target = self._view
        else:
            target = get_disk(disk, unscoped=True)
            if self._view.organization_id is not None:
                target = target.for_organization(self._view.organization_id)
        saved = await target.put(path, self.stream(), content_type=self.content_type)
        self._stored = (target.name, target.disk_path(saved.path))

        def source(chunk_size: int) -> AsyncIterator[bytes]:
            return target.stream(saved.path, chunk_size=chunk_size)

        self._source, self._view, self.size = source, target, saved.size
        return saved

    def _job_form(self) -> dict[str, Any]:
        """Framework-internal (`Job.dispatch`): where the file is, for a job envelope:
        `{disk, path, organization_id}`, never a token or bytes. ConfigurationError for a spool
        that was not saved: it is gone once the request ends."""
        if self._stored is None:
            raise ConfigurationError("save the upload before queueing a job with it")
        disk, path = self._stored
        organization_id = None if self._view is None else self._view.organization_id
        return {"disk": disk, "path": path, "organization_id": organization_id}

    def audit_form(self) -> dict[str, Any]:
        """What an audit entry records for this upload: metadata only, never bytes or a token."""
        if self._stored is None:
            return {"upload": {"filename": self.filename, "size": self.size, "content_type": self.content_type}}
        disk, path = self._stored
        return {
            "upload": {
                "disk": disk,
                "path": path,
                "filename": self.filename,
                "size": self.size,
                "content_type": self.content_type,
            }
        }
