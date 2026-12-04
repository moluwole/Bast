"""The mail message every transport receives: plain, immutable, validated on construction."""

import base64
from collections.abc import Mapping
from dataclasses import dataclass, field
from email.utils import parseaddr
from typing import Any


@dataclass(frozen=True)
class Attachment:
    filename: str
    content: bytes
    content_type: str = "application/octet-stream"


def _no_line_break(what: str, value: str) -> None:
    if "\r" in value or "\n" in value:
        raise ValueError(f"{what} must not contain a line break (CR or LF): {value!r}")


def _check_address(what: str, value: str) -> None:
    _no_line_break(what, value)
    if "@" not in parseaddr(value)[1]:
        raise ValueError(f"{what} is not a valid address: {value!r}")


@dataclass(frozen=True)
class Message:
    """One email. `sender` overrides the mailer's default from address; `tags` are provider
    metadata that transports may ignore. Raises ValueError for a message no transport could send
    or that could inject headers (CR or LF in the subject, an address, a header or a tag)."""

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
        _no_line_break("The subject", self.subject)
        for what, addresses in (("A recipient", self.to), ("A cc address", self.cc), ("A bcc address", self.bcc), ("A reply-to address", self.reply_to)):
            for address in addresses:
                _check_address(what, address)
        if self.sender is not None:
            _check_address("The sender", self.sender)
        for name, value in self.headers.items():
            _no_line_break("A header name", name)
            _no_line_break("A header value", value)
        for name, value in self.tags.items():
            _no_line_break("A tag name", name)
            _no_line_break("A tag value", value)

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
        return cls(
            to=tuple(data["to"]),
            subject=data["subject"],
            text=data.get("text"),
            html=data.get("html"),
            cc=tuple(data.get("cc", ())),
            bcc=tuple(data.get("bcc", ())),
            reply_to=tuple(data.get("reply_to", ())),
            sender=data.get("sender"),
            attachments=tuple(
                Attachment(
                    filename=a["filename"],
                    content=base64.b64decode(a["content"]),
                    content_type=a.get("content_type", "application/octet-stream"),
                )
                for a in data.get("attachments", ())
            ),
            headers=data.get("headers", {}),
            tags=data.get("tags", {}),
        )
