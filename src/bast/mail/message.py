"""The mail message every transport receives: plain, immutable, validated on construction."""

import base64
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from email.utils import getaddresses
from typing import Any, cast


@dataclass(frozen=True)
class Attachment:
    filename: str
    content: bytes
    content_type: str = "application/octet-stream"


# Every character str.splitlines() ends a line at (\r \n \x0b \x0c \x1c \x1d \x1e \x85 U+2028 U+2029)
# plus NUL and the other C0 controls and DEL: none may reach a header or an SMTP/API field.
_FORBIDDEN = frozenset(map(chr, range(32))) | {"\x7f", "\x85", "\u2028", "\u2029"}
_HEADER_NAME = re.compile(r"[!-9;-~]+")  # printable ASCII without colon or space
_RESERVED_HEADERS = frozenset({"to", "cc", "bcc", "from", "reply-to", "subject", "sender"})


def _clean(what: str, value: str, *, allow_tab: bool = False) -> None:
    for char in value:
        if char in _FORBIDDEN and not (allow_tab and char == "\t"):
            raise ValueError(f"{what} must not contain a line break or control character: {value!r}")


def _check_address(what: str, value: str) -> None:
    if any(char in _FORBIDDEN for char in value):
        raise ValueError(f"{what} is not a valid address (no line breaks or control characters): {value!r}")
    # Without `strict` (older 3.12 patch releases) the parser is lenient, so the addr-spec is checked below too.
    parsed = getaddresses([value])
    spec = parsed[0][1] if len(parsed) == 1 else ""
    local, _, domain = spec.partition("@")
    # The parser forgives whitespace inside the addr-spec ("a@ x.com"), so the raw text must be the
    # addr-spec itself or end in "<addr-spec>".
    exact = value.strip() == spec or value.rstrip().endswith(f"<{spec}>")
    if not exact or spec.count("@") != 1 or not local or not domain or any(c.isspace() for c in spec):
        raise ValueError(f"{what} is not a valid address: {value!r}")


def _check_header_name(name: str) -> None:
    _clean("A header name", name)
    if not _HEADER_NAME.fullmatch(name):
        raise ValueError(f"A header name must be printable ASCII without a colon or space: {name!r}")
    if name.lower() in _RESERVED_HEADERS or name.lower().startswith("content-"):
        raise ValueError(f"The header {name!r} is reserved: it is set from the message fields")


@dataclass(frozen=True)
class Message:
    """One email. `sender` overrides the mailer's default from address; `tags` are provider
    metadata that transports may ignore. Raises ValueError for a message no transport could send
    or that could inject headers (a line break or control character in the subject, an address, a header or a tag)."""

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
            try:
                raw = base64.b64decode(cast(str, content), validate=True)
            except ValueError:  # binascii.Error is one
                raise ValueError("The field 'content' of an attachment is not valid base64") from None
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
