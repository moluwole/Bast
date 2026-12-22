"""Reading a multipart request body on a REST route whose action takes an `Upload`, and the refusals
both doors share: the GraphQL door uses `not_sent`,
`part_content_type`, `part_filename`, `not_upload_field`, `NOT_MULTIPART` and `INCOMPLETE_BODY` too. (`media_type`, which
both doors and `Accept` compare by, is in `bast.uploads.upload`.)

`parse_multipart` streams a `multipart/form-data` body into python-multipart's `MultipartParser`:

- Over `max_bytes`: `TooLarge` the moment the bytes read pass the cap. The app's body cap
  (`bast.body_limit`, raised to `max_bytes` by the door) has already refused a `Content-Length` over
  it before a byte is read.
- A file part (one whose `Content-Disposition` has a `filename`, of at most `MAX_FILENAME_BYTES`;
  one named only by `filename*`, which the parser ignores, is refused) is spooled to a temp file, in
  memory up to `SPOOL_MEMORY_BYTES` and on disk after, and becomes a `SpooledPart`. Its name must
  be an upload field; a field in `many` (a `list[Upload]`) collects every part of that name, any
  other may come once.
- A file part with an empty filename and no bytes (a browser's empty file input) is not sent:
  its spool is closed and the field left out, so an `Upload | None` gets None; a `list[Upload]`
  whose every part was empty still gets `[]` (a list was sent), as over GraphQL.
- A non-file part is a form field: kept as the string sent for a `text_fields` name (a `str` or
  `str | None` parameter), else its value parsed as JSON when it parses, else kept as the
  string. A part named `_json` holding a JSON object is the base input, and the other fields are
  merged over it; a `list[Upload]` listed in `_json` and sent as file parts is one list, the
  references first. Any other field sent twice, or both in `_json` and as a part, is `InvalidInput`; so is
  one over `MAX_FIELD_BYTES` (it is decoded as JSON, which takes many times its size).

On any error the spools made so far are closed before it is raised; on success the caller closes
them (`SpooledPart.file`) when the request ends. No message names a file or a path.

python-multipart is imported only when a
multipart body is parsed (the `storage` extra); the storage feature checks at startup that it is
installed when a served action takes an `Upload`.
"""

import asyncio
import re
from tempfile import SpooledTemporaryFile
from typing import TYPE_CHECKING, Any, Final, cast

from starlette.requests import Request

from bast import _json
from bast.body_limit import too_large
from bast.errors import ROOT_FIELD, FieldError, InvalidInput, UnsupportedMediaType, shown_name
from bast.json_depth import too_deep, too_deep_message
from bast.uploads.upload import SpooledPart

if TYPE_CHECKING:
    from pydantic import BaseModel
    from python_multipart.multipart import MultipartCallbacks

SPOOL_MEMORY_BYTES: Final = 1024 * 1024
"""A spooled file part stays in memory up to this many bytes, then moves to a temp file on disk."""
MAX_FIELD_BYTES: Final = 1024 * 1024
"""The most bytes a form field (a part that is not a file, `_json` included) may have."""
FLUSH_BYTES: Final = 256 * 1024
"""File data bound for a spool on disk is held until this much has arrived, then written in one
thread hop (a hop per chunk would cost more than the write)."""
MAX_PARTS: Final = 1000
"""The most parts one multipart body may have."""
BASE_FIELD: Final = "_json"
DEFAULT_PART_TYPE: Final = "application/octet-stream"
MAX_FILENAME_BYTES: Final = 1024
"""The longest filename a file part may give, in bytes of UTF-8 (any real filename is far shorter):
an audit entry records it, so its size never rests on the parser's header limits."""
_FILENAME_STAR: Final = re.compile(rb";\s*filename\*\s*=", re.IGNORECASE)
NOT_MULTIPART: Final = "The request body is not valid multipart/form-data"
INCOMPLETE_BODY: Final = "The request body was not complete"
"""The `bad_request` answer to a client that disconnected mid-body (nobody reads it), on both doors."""


def _spool() -> SpooledTemporaryFile[bytes]:
    return SpooledTemporaryFile(max_size=SPOOL_MEMORY_BYTES)


class _Collector:
    """The parser's callbacks: the parts as they arrive. Raises InvalidInput from inside the parser."""

    def __init__(
        self,
        file_fields: frozenset[str],
        many: frozenset[str],
        text_fields: frozenset[str],
        max_json_depth: int,
        exact: "type[BaseModel] | None" = None,
    ) -> None:
        self.file_fields = file_fields
        self.exact = exact
        self.max_json_depth = max_json_depth
        self.many = many
        self.text_fields = text_fields
        self.spools: list[SpooledPart] = []
        self.fields: dict[str, Any] = {}
        self.files: dict[str, SpooledPart | list[SpooledPart]] = {}
        self.base: dict[str, Any] | None = None
        self.parts = 0
        self.ended = False
        self.pending: list[tuple[SpooledPart, bytes]] = []
        """File data the parser gave since the last flush (written outside the callbacks)."""
        self._header_name = b""
        self._header_value = b""
        self._headers: dict[bytes, bytes] = {}
        self._name = ""
        self._part: SpooledPart | None = None
        self._data = bytearray()

    def on_part_begin(self) -> None:
        self.parts += 1
        if self.parts > MAX_PARTS:
            raise InvalidInput(f"The request body has more than {MAX_PARTS} parts")
        self._headers = {}
        self._part = None
        self._data = bytearray()

    def on_header_field(self, data: bytes, start: int, end: int) -> None:
        self._header_name += data[start:end]

    def on_header_value(self, data: bytes, start: int, end: int) -> None:
        self._header_value += data[start:end]

    def on_header_end(self) -> None:
        self._headers[self._header_name.strip().lower()] = self._header_value
        self._header_name = self._header_value = b""

    def on_headers_finished(self) -> None:
        from python_multipart.multipart import parse_options_header

        disposition = self._headers.get(b"content-disposition", b"")
        _, options = parse_options_header(disposition)
        if b"name" not in options:
            raise InvalidInput("Every part of a multipart body needs a name")
        self._name = _text(options[b"name"])
        if b"filename" not in options:
            if _FILENAME_STAR.search(disposition):  # the parser ignores it: not a text field either
                label, key = _named(self._name)
                raise InvalidInput(
                    f"{label} names its file only with filename*: send filename",
                    details={key: FieldError(code="filename_required", message="Send filename, not only filename*")},
                )
            return
        if self._name not in self.file_fields:
            raise not_upload_field(self._name)
        content_type = part_content_type(self._name, _text(self._headers.get(b"content-type", b"")))
        filename = part_filename(self._name, _text(options[b"filename"])) or None
        part = SpooledPart(filename=filename, content_type=content_type, size=0, file=_spool())
        self.spools.append(part)
        self._part = part

    def on_part_data(self, data: bytes, start: int, end: int) -> None:
        if self._part is None:
            if len(self._data) + end - start > MAX_FIELD_BYTES:  # decoded as JSON later: bounded here
                label, key = _named(self._name)
                raise InvalidInput(
                    f"{label} is larger than {MAX_FIELD_BYTES} bytes", details={key: FieldError(code="too_large", message="Too large")}
                )
            self._data += data[start:end]
        else:
            self._part.size += end - start
            self.pending.append((self._part, data[start:end]))

    def on_part_end(self) -> None:
        name = self._name
        if self._part is not None:
            if name in self.many:
                if name in self.fields:  # a text part under the list's name came first
                    raise _duplicate(name)
                # A list was sent even when its every file input was empty: the field is [] then.
                listed = self.files.setdefault(name, [])
                assert isinstance(listed, list)
                if not_sent(self._part):
                    self._part.file.close()
                else:
                    listed.append(self._part)
                return
            if not_sent(self._part):
                self._part.file.close()
                return
            self._unique(name)
            self.files[name] = self._part
            return
        text = _text(bytes(self._data))
        value = text if name in self.text_fields else _value(name, text, self.max_json_depth, self.exact)
        if name == BASE_FIELD:
            if self.base is not None:
                raise _duplicate(name)
            if not isinstance(value, dict):
                raise InvalidInput(f"The {BASE_FIELD} part must be a JSON object", details={BASE_FIELD: FieldError(code="not_a_json_object", message="Not a JSON object")})
            self.base = value  # pyright: ignore[reportUnknownMemberType]
            return
        self._unique(name)
        self.fields[name] = value

    def on_end(self) -> None:
        self.ended = True

    def _unique(self, name: str) -> None:
        if name in self.fields or name in self.files:
            raise _duplicate(name)

    def merged(self) -> dict[str, Any]:
        """The input: `_json`, with the fields and files merged over it (each at most once). A
        `list[Upload]` given as a list in `_json` and as file parts is one list: the references,
        then the files in part order (an empty file input added nothing). A text part under the
        list's name with its file parts is a duplicate, in either order."""
        raw: dict[str, Any] = dict(self.base or {})
        for name, value in [*self.fields.items(), *self.files.items()]:
            if name in raw:
                given = raw[name]
                if (
                    name in self.many
                    and name not in self.fields  # only `_json` references join the file parts
                    and value is self.files.get(name)
                    and isinstance(given, list)
                    and isinstance(value, list)
                ):
                    raw[name] = [*cast(list[Any], given), *value]
                    continue
                raise _duplicate(name)
            raw[name] = value
        return raw


def not_upload_field(name: str) -> InvalidInput:
    """The refusal of a file sent for `name`, which is not an upload field."""
    label, key = _named(name)
    return InvalidInput(
        f"{label} is not an upload field: only an upload field takes a file", details={key: FieldError(code="not_an_upload_field", message="Not an upload field")}
    )


def part_content_type(name: str, sent: str) -> str:
    """The content type of a file part for the field `name`: as sent (stripped), or
    `DEFAULT_PART_TYPE` when none was. InvalidInput when it is not a valid one: it is what a disk
    stores and later serves."""
    from bast.storage.base import check_content_type

    content_type = sent.strip() or DEFAULT_PART_TYPE
    try:
        check_content_type(content_type)
    except ValueError:
        raise InvalidInput(
            f"{name!r} has a file part whose content type is not valid", details={name: FieldError(code="invalid_content_type", message="Not a valid content type")}
        ) from None
    return content_type


def part_filename(name: str, filename: str) -> str:
    """The filename of a file part for the field `name`, as sent. InvalidInput when it is longer
    than `MAX_FILENAME_BYTES` of UTF-8."""
    if len(filename.encode("utf-8", "surrogatepass")) > MAX_FILENAME_BYTES:
        raise InvalidInput(
            f"{name!r} has a file part whose filename is longer than {MAX_FILENAME_BYTES} bytes",
            details={name: FieldError(code="filename_too_long", message="Filename too long")},
        )
    return filename


def not_sent(part: SpooledPart) -> bool:
    """Whether `part` is a browser's file input left empty (an empty filename, no bytes): such a
    part counts as not sent."""
    return part.filename is None and part.size == 0


def _named(name: str) -> tuple[str, str]:
    """How a refusal names the part `name`, in its message and its `details`: the caller chose it, so as itself only
    when it is a name (`shown_name`), else "A field", under `ROOT_FIELD` (an email as a part's name is not repeated)."""
    return (repr(name), name) if shown_name(name) else ("A field", ROOT_FIELD)


def _duplicate(name: str) -> InvalidInput:
    label, key = _named(name)
    return InvalidInput(f"{label} was sent more than once", details={key: FieldError(code="sent_more_than_once", message="Sent more than once")})


def _text(value: bytes) -> str:
    try:
        return value.decode("utf-8")
    except UnicodeDecodeError:
        pass
    # raised outside the `except`, so the exception has no __context__ (the field's bytes)
    raise InvalidInput("A multipart name or field is not valid UTF-8")


def _value(name: str, text: str, max_depth: int, exact: "type[BaseModel] | None" = None) -> Any:
    """A form field's value: its JSON when it parses, else the string itself; InvalidInput for JSON nested
    past `max_depth` (`REQUEST_MAX_JSON_DEPTH`), before it is decoded. With `exact`, the input model of an action
    whose input holds a `Decimal`, each number with a fraction is read from its text into what the model reads for
    the field `name` (`bast._json.exact_field`; for the `_json` part, the whole input: `exact_input`), and JSON
    too costly to read so is refused (`bast._json.TOO_COSTLY_MESSAGE`)."""
    if too_deep(text, max_depth):
        raise InvalidInput(too_deep_message(max_depth), details={_named(name)[1]: FieldError(code="nested_too_deeply", message="Nested too deeply")})
    try:
        value = _json.loads(text, exact_fractions=exact is not None)
        if exact is None:
            return value
        # the `_json` part holds the input's fields themselves; any other field is one of them
        return _json.exact_input(exact, value) if name == BASE_FIELD else _json.exact_field(exact, name, value)
    except _json.JSONTooCostly:
        pass
    except _json.JSONDecodeError:
        return text
    # too costly to read exactly; raised outside the `except`, so the exception has no __context__ (the field)
    raise InvalidInput(_json.TOO_COSTLY_MESSAGE, details={_named(name)[1]: FieldError(code="too_many_values", message="Too many values")})


async def _flush(collector: _Collector, *, final: bool = False) -> None:
    """Write the file data the parser gave. While every part it is for still fits in memory, it is
    written at once (no disk I/O); data bound for a spool on disk is held until `FLUSH_BYTES` have
    arrived (or the body has ended: `final`), then written in one thread hop."""
    pending = collector.pending
    if not pending:
        return
    if all(part.size <= SPOOL_MEMORY_BYTES for part, _ in pending):
        _write(pending)
    elif final or sum(len(data) for _, data in pending) >= FLUSH_BYTES:
        await asyncio.to_thread(_write, _coalesced(pending))
    else:
        return
    pending.clear()


def _write(writes: list[tuple[SpooledPart, bytes]]) -> None:
    for part, data in writes:
        part.file.write(data)


def _coalesced(writes: list[tuple[SpooledPart, bytes]]) -> list[tuple[SpooledPart, bytes]]:
    """`writes` with each run of data for the same part joined into one write, in order."""
    joined: list[tuple[SpooledPart, list[bytes]]] = []
    for part, data in writes:
        if joined and joined[-1][0] is part:
            joined[-1][1].append(data)
        else:
            joined.append((part, [data]))
    return [(part, b"".join(chunks)) for part, chunks in joined]


async def parse_multipart(
    request: Request,
    *,
    max_bytes: int,
    max_json_depth: int,
    file_fields: frozenset[str],
    many: frozenset[str] = frozenset(),
    text_fields: frozenset[str] = frozenset(),
    exact: "type[BaseModel] | None" = None,
) -> tuple[dict[str, Any], list[SpooledPart]]:
    """The input of a `multipart/form-data` request (file parts as `SpooledPart`s) and every spool
    made, which the caller closes when the request ends (see the module docstring).

    `file_fields`: the names a file part may have; `many`: those of them that take a list;
    `text_fields`: the form fields kept as the string sent (a `str` parameter), never JSON-decoded;
    `max_json_depth`: how deeply another field's JSON may nest (`REQUEST_MAX_JSON_DEPTH`); `exact`: the input
    model of an action whose input holds a `Decimal`, so each field's JSON is read exactly for it
    (`bast._json.exact_field`).
    UnsupportedMediaType for a body that is not `multipart/form-data` with a boundary; TooLarge
    over `max_bytes`; InvalidInput for a malformed body or a refused part."""
    from python_multipart.exceptions import FormParserError
    from python_multipart.multipart import MultipartParser, parse_options_header

    media_type, params = parse_options_header(request.headers.get("content-type"))
    boundary = params.get(b"boundary")
    if media_type != b"multipart/form-data" or not boundary:
        raise UnsupportedMediaType()
    collector = _Collector(file_fields, many, text_fields, max_json_depth, exact)
    callbacks: "MultipartCallbacks" = {
        "on_part_begin": collector.on_part_begin,
        "on_part_data": collector.on_part_data,
        "on_part_end": collector.on_part_end,
        "on_header_field": collector.on_header_field,
        "on_header_value": collector.on_header_value,
        "on_header_end": collector.on_header_end,
        "on_headers_finished": collector.on_headers_finished,
        "on_end": collector.on_end,
    }
    try:
        try:
            parser = MultipartParser(boundary, callbacks)
            seen = 0
            async for chunk in request.stream():
                seen += len(chunk)
                if seen > max_bytes:
                    raise too_large(max_bytes)
                parser.write(chunk)
                await _flush(collector)
            parser.finalize()
            await _flush(collector, final=True)
        except FormParserError:  # malformed, or a boundary too long
            raise InvalidInput(NOT_MULTIPART) from None
        if not collector.ended:
            raise InvalidInput(NOT_MULTIPART)
        return collector.merged(), collector.spools
    except BaseException:
        close_spools(collector.spools)
        raise


def close_spools(parts: list[SpooledPart]) -> None:
    """Close every spool in `parts` (a spool on disk is removed)."""
    for part in parts:
        part.file.close()
