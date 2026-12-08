"""The mail message every transport receives: plain, immutable, validated on construction."""

import base64
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Any, cast

from bast._address import FORBIDDEN as _FORBIDDEN
from bast._address import check_address as _check_address


# `bast._address.FORBIDDEN` (every line end and control character) may reach no header or SMTP/API field.
_HEADER_NAME = re.compile(r"[!-9;-~]+")  # printable ASCII without colon or space
# A MIME media type (RFC 2045): type/subtype tokens, then `; name=value` parameters whose value is a
# token or a quoted string of printable ASCII. Slightly irregular forms are accepted (and written back in
# the canonical form, see `canonical_media_type`): spaces or tabs around the whole value and around each
# `;`, and one trailing `;`.
_TOKEN = r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+"
_QUOTED = r'"(?:[ !#-\[\]-~]|\\[ -~])*"'
_PARAMETER = rf"[ \t]*;[ \t]*({_TOKEN})=({_TOKEN}|{_QUOTED})"
_MEDIA_TYPE = re.compile(rf"[ \t]*({_TOKEN})/({_TOKEN})((?:{_PARAMETER})*)(?:[ \t]*;)?[ \t]*")
_PARAMETERS = re.compile(_PARAMETER)
_TOKEN_ONLY = re.compile(_TOKEN)
_QUOTED_PAIR = re.compile(r"\\(.)")
_PATH_SEPARATORS = frozenset("/\\")
MAX_CONTENT_TYPE_LENGTH = 1024
"""The longest attachment content type accepted, in characters: a real one is a few dozen."""
_CONTENT_TYPE_ERROR = "An attachment content type must be a media type such as 'application/pdf' or 'text/plain; charset=utf-8'"


def parse_media_type(content_type: str) -> tuple[str, str, dict[str, str]]:
    """`(maintype, subtype, parameters)` of an attachment's content type (quoted values unquoted), such as
    `("text", "plain", {"charset": "utf-8"})`. Spaces or tabs around the value and around each `;`, and one
    trailing `;`, are accepted. ValueError (never quoting the value) for anything that is not a media type,
    a parameter given twice (in any case), or more than `MAX_CONTENT_TYPE_LENGTH` characters."""
    if len(content_type) > MAX_CONTENT_TYPE_LENGTH:
        raise ValueError(f"An attachment content type must be at most {MAX_CONTENT_TYPE_LENGTH} characters")
    match = _MEDIA_TYPE.fullmatch(content_type)
    if match is None:
        raise ValueError(_CONTENT_TYPE_ERROR)
    parameters: dict[str, str] = {}
    seen: set[str] = set()
    for name, value in _PARAMETERS.findall(match.group(3)):
        # The `email` package decodes an RFC 2047 encoded word inside a quoted value when it writes the header,
        # so "=?utf-8?b?...?=" could carry a line break into the part's headers: refused, whatever it encodes.
        # Checked once unescaped: `"=\?...?="` holds the same encoded word.
        unquoted = _QUOTED_PAIR.sub(r"\1", value[1:-1]) if value.startswith('"') else value
        if "=?" in unquoted:
            raise ValueError("An attachment content type parameter must not hold an encoded word ('=?')")
        if name.lower() in seen:  # RFC 2045: a parameter appears once, whatever its case
            raise ValueError(_CONTENT_TYPE_ERROR)
        seen.add(name.lower())
        parameters[name] = unquoted
    return match.group(1), match.group(2), parameters


def canonical_media_type(content_type: str) -> str:
    """`content_type` written as `type/subtype; name=value; ...`: what `Message` keeps and every transport
    sends. A value is quoted only when it is not a token. A `name` or `filename*` parameter is dropped: the
    attachment's checked filename is the only name a recipient sees. ValueError as `parse_media_type`."""
    maintype, subtype, parameters = parse_media_type(content_type)
    parts = [f"{maintype}/{subtype}"]
    for name, value in parameters.items():
        if name.lower() == "name" or name.lower().startswith("filename"):
            continue  # the attachment's own (checked) filename names the file: no second, unchecked name
        if not _TOKEN_ONLY.fullmatch(value):
            value = '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'
        parts.append(f"{name}={value}")
    return "; ".join(parts)


def check_attachment(filename: str, content_type: str) -> None:
    """Raise ValueError (never quoting either value) unless `filename` is a plain file name (not empty,
    no path separator, line break or control character) and `content_type` a media type such as
    `text/plain; charset=utf-8`: both reach a part header (MIME, Mailgun's multipart form)."""
    if not filename or any(char in _FORBIDDEN or char in _PATH_SEPARATORS for char in filename):
        raise ValueError(
            "An attachment filename must be a plain file name: not empty, with no path separator, line break or control character"
        )
    parse_media_type(content_type)


@dataclass(frozen=True)
class Attachment:
    """A file sent with a message. Its filename and content type are checked by the `Message` that
    carries it (`check_attachment`), so `send` refuses an unsafe one as `InvalidInput`; the message also keeps
    its content type in canonical form (`canonical_media_type`), so an `Attachment` read back from a `Message`
    may differ from the one given."""

    filename: str
    content: bytes
    content_type: str = "application/octet-stream"
_RESERVED_HEADERS = frozenset({"to", "cc", "bcc", "from", "reply-to", "subject", "sender"})


def _clean(what: str, value: str, *, allow_tab: bool = False) -> None:
    for char in value:
        if char in _FORBIDDEN and not (allow_tab and char == "\t"):
            raise ValueError(f"{what} must not contain a line break or control character")


def _check_header_name(name: str) -> None:
    _clean("A header name", name)
    if not _HEADER_NAME.fullmatch(name):
        raise ValueError("A header name must be printable ASCII without a colon or space")
    if name.lower() in _RESERVED_HEADERS or name.lower().startswith("content-"):
        raise ValueError("A header may not be one the message sets itself (to, cc, bcc, from, reply-to, subject, sender, content-*): it is reserved")


@dataclass(frozen=True)
class Message:
    """One email. `sender` overrides the mailer's default from address; `tags` are provider
    metadata that transports may ignore. Raises ValueError for a message no transport could send
    or that could inject headers (a line break or control character in the subject, an address, a header,
    a tag or an attachment's filename or content type; a path in an attachment's filename)."""

    to: tuple[str, ...]
    subject: str
    text: str | None = None
    html: str | None = None
    cc: tuple[str, ...] = ()
    bcc: tuple[str, ...] = ()
    reply_to: tuple[str, ...] = ()
    sender: str | None = None
    attachments: tuple[Attachment, ...] = ()
    headers: Mapping[str, str] = field(default_factory=lambda: {})
    tags: Mapping[str, str] = field(default_factory=lambda: {})

    def __post_init__(self) -> None:
        # Own the collections: a caller mutating the list or dict it passed must not change the message.
        for name in ("to", "cc", "bcc", "reply_to", "attachments"):
            object.__setattr__(self, name, tuple(getattr(self, name)))
        object.__setattr__(self, "headers", dict(self.headers))
        object.__setattr__(self, "tags", dict(self.tags))
        if not self.to:
            raise ValueError("A message needs at least one recipient")
        if self.text is None and self.html is None:
            raise ValueError("A message needs a text or an html body")
        _clean("The subject", self.subject)
        for what, addresses in (("A recipient", self.to), ("A cc address", self.cc), ("A bcc address", self.bcc), ("A reply-to address", self.reply_to)):
            for address in addresses:
                _check_address(what, address)
        if self.sender is not None:
            _check_address("The sender", self.sender)
        for name, value in self.headers.items():
            _check_header_name(name)
            _clean("A header value", value, allow_tab=True)
        for name, value in self.tags.items():
            _clean("A tag name", name)
            _clean("A tag value", value)
        for attachment in self.attachments:
            check_attachment(attachment.filename, attachment.content_type)
        # Every transport sends the canonical form: no stray space, tab or trailing `;` reaches a provider.
        object.__setattr__(
            self,
            "attachments",
            tuple(
                a if (canonical := canonical_media_type(a.content_type)) == a.content_type else replace(a, content_type=canonical)
                for a in self.attachments
            ),
        )

    def to_json(self) -> dict[str, Any]:
        """Plain JSON data (attachment bytes as base64 text); `from_json` is the inverse."""
        return {
            "to": list(self.to),
            "subject": self.subject,
            "text": self.text,
            "html": self.html,
            "cc": list(self.cc),
            "bcc": list(self.bcc),
            "reply_to": list(self.reply_to),
            "sender": self.sender,
            "attachments": [
                {
                    "filename": a.filename,
                    "content": base64.b64encode(a.content).decode("ascii"),
                    "content_type": a.content_type,
                }
                for a in self.attachments
            ],
            "headers": dict(self.headers),
            "tags": dict(self.tags),
        }

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> "Message":
        """The message `to_json` wrote. A job envelope's inputs feed this, so anything malformed is a
        ValueError naming the field (never quoting its value: it may be a body or an address)."""
        if not isinstance(data, Mapping):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise ValueError("A message must be a mapping of fields")
        attachments: list[Attachment] = []
        for item in _items(data, "attachments"):
            if not isinstance(item, Mapping):
                raise ValueError("The field 'attachments' must hold mappings of filename and content")
            fields = cast("Mapping[str, Any]", item)
            content = _text(fields, "content", required=True, where="attachments")
            raw: bytes | None = None
            try:
                raw = base64.b64decode(cast(str, content), validate=True)
            except ValueError:  # binascii.Error is one
                pass
            if raw is None:  # raised outside the `except`, so the exception has no __context__ (the content)
                raise ValueError("The field 'content' of an attachment is not valid base64")
            attachments.append(
                Attachment(
                    filename=cast(str, _text(fields, "filename", required=True, where="attachments")),
                    content=raw,
                    content_type=_text(fields, "content_type", where="attachments") or "application/octet-stream",
                )
            )
        return cls(
            to=_strings(data, "to", required=True),
            subject=cast(str, _text(data, "subject", required=True)),
            text=_text(data, "text"),
            html=_text(data, "html"),
            cc=_strings(data, "cc"),
            bcc=_strings(data, "bcc"),
            reply_to=_strings(data, "reply_to"),
            sender=_text(data, "sender"),
            attachments=tuple(attachments),
            headers=_strings_by_name(data, "headers"),
            tags=_strings_by_name(data, "tags"),
        )


def _items(data: Mapping[str, Any], field: str, *, required: bool = False) -> list[Any]:
    value: Any = data.get(field)
    if value is None:
        if required:
            raise ValueError(f"The field {field!r} is missing")
        return []
    if not isinstance(value, list | tuple):
        raise ValueError(f"The field {field!r} must be a list")
    return list(cast("list[Any] | tuple[Any, ...]", value))


def _strings(data: Mapping[str, Any], field: str, *, required: bool = False) -> tuple[str, ...]:
    items = _items(data, field, required=required)
    if not all(isinstance(item, str) for item in items):
        raise ValueError(f"The field {field!r} must be a list of text")
    return tuple(cast("list[str]", items))


def _text(data: Mapping[str, Any], field: str, *, required: bool = False, where: str | None = None) -> str | None:
    value: Any = data.get(field)
    label = f"The field {field!r}" + (" of an attachment" if where == "attachments" else "")
    if value is None:
        if required:
            raise ValueError(f"{label} is missing")
        return None
    if not isinstance(value, str):
        raise ValueError(f"{label} must be text")
    return value


def _strings_by_name(data: Mapping[str, Any], field: str) -> dict[str, str]:
    value: Any = data.get(field)
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ValueError(f"The field {field!r} must be a mapping of text to text")
    pairs = cast("Mapping[Any, Any]", value)
    if not all(isinstance(k, str) and isinstance(v, str) for k, v in pairs.items()):
        raise ValueError(f"The field {field!r} must be a mapping of text to text")
    return dict(cast("Mapping[str, str]", pairs))
