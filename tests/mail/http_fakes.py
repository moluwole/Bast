"""Shared fakes for the HTTP transports: a recording `httpx.MockTransport` backend and parsers
that turn a captured request back into the message it carried."""

import base64
import json
import re
from collections.abc import Callable
from typing import Any, Literal

import httpx

from bast.mail.message import Attachment, Message


class Backend:
    """Records every request and answers like a provider: `ok_body` with 200, or a failure."""

    def __init__(self, ok_body: dict[str, Any], *, fail: Literal["retryable", "permanent"] | None = None) -> None:
        self.requests: list[httpx.Request] = []
        self.ok_body = ok_body
        self.fail = fail

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.fail == "retryable":
            return httpx.Response(503, json={"message": "try later"})
        if self.fail == "permanent":
            return httpx.Response(422, json={"message": "bad recipient"})
        return httpx.Response(200, json=self.ok_body)

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self))


def responder(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def parse_multipart(request: httpx.Request) -> list[tuple[str, str | None, str | None, bytes]]:
    """(field name, filename, part content type, body) for each part, in order."""
    boundary = re.search(r"boundary=([^;]+)", request.headers["content-type"])
    assert boundary is not None
    parts: list[tuple[str, str | None, str | None, bytes]] = []
    for chunk in request.content.split(b"--" + boundary.group(1).encode())[1:-1]:
        head, _, body = chunk.partition(b"\r\n\r\n")
        headers = head.decode("utf-8")
        name = re.search(r'name="([^"]*)"', headers)
        assert name is not None
        filename = re.search(r'filename="([^"]*)"', headers)
        content_type = re.search(r"(?im)^content-type: (.+)$", headers)
        parts.append((name.group(1), filename.group(1) if filename else None,
                      content_type.group(1).strip() if content_type else None, body[: -len(b"\r\n")]))
    return parts


def mailgun_fields(request: httpx.Request) -> dict[str, list[str]]:
    fields: dict[str, list[str]] = {}
    for name, filename, _, body in parse_multipart(request):
        if filename is None:
            fields.setdefault(name, []).append(body.decode("utf-8"))
    return fields


def mailgun_message(request: httpx.Request) -> Message:
    """The Message a Mailgun request carries."""
    fields = mailgun_fields(request)
    one = lambda name: fields[name][0] if name in fields else None  # noqa: E731
    subject = one("subject")
    assert subject is not None
    return Message(
        to=tuple(fields["to"]),
        subject=subject,
        text=one("text"),
        html=one("html"),
        cc=tuple(fields.get("cc", ())),
        bcc=tuple(fields.get("bcc", ())),
        reply_to=tuple(fields["h:Reply-To"][0].split(", ")) if "h:Reply-To" in fields else (),
        attachments=tuple(
            Attachment(filename=filename, content=body, content_type=content_type or "")
            for name, filename, content_type, body in parse_multipart(request)
            if name == "attachment" and filename is not None
        ),
        headers={n[2:]: v[0] for n, v in fields.items() if n.startswith("h:") and n != "h:Reply-To"},
        tags={n[2:]: v[0] for n, v in fields.items() if n.startswith("v:")},
    )


def resend_message(request: httpx.Request) -> Message:
    """The Message a Resend request carries."""
    body = json.loads(request.content)
    return Message(
        to=tuple(body["to"]),
        subject=body["subject"],
        text=body.get("text"),
        html=body.get("html"),
        cc=tuple(body.get("cc", ())),
        bcc=tuple(body.get("bcc", ())),
        reply_to=tuple(body.get("reply_to", ())),
        attachments=tuple(
            Attachment(a["filename"], base64.b64decode(a["content"]), a["content_type"]) for a in body.get("attachments", ())
        ),
        headers=body.get("headers", {}),
        tags={t["name"]: t["value"] for t in body.get("tags", ())},
    )


def ses_message(request: httpx.Request) -> Message:
    """The Message a SES request carries: the raw MIME in `Content.Raw.Data`, plus the Bcc
    recipients that only the envelope (`Destination`) holds."""
    from email import message_from_bytes, policy
    from email.message import EmailMessage

    body = json.loads(request.content)
    parsed = message_from_bytes(base64.b64decode(body["Content"]["Raw"]["Data"]), policy=policy.default)
    assert isinstance(parsed, EmailMessage)

    def split(name: str) -> tuple[str, ...]:
        out: list[str] = []
        for value in parsed.get_all(name, []):
            out.extend(a.display_name and f"{a.display_name} <{a.addr_spec}>" or a.addr_spec for a in value.addresses)
        return tuple(out)

    structural = {"from", "to", "cc", "reply-to", "subject", "date", "message-id", "mime-version",
                  "content-type", "content-transfer-encoding"}

    def text(part: Any) -> str | None:
        return None if part is None else part.get_content().replace("\r\n", "\n").removesuffix("\n")

    return Message(
        to=split("To"),
        subject=str(parsed["Subject"]),
        text=text(parsed.get_body(preferencelist=("plain",))),
        html=text(parsed.get_body(preferencelist=("html",))),
        cc=split("Cc"),
        bcc=tuple(body["Destination"].get("BccAddresses", ())),
        reply_to=split("Reply-To"),
        attachments=tuple(
            Attachment(part.get_filename() or "", part.get_content(), part.get_content_type())
            for part in parsed.iter_attachments()
        ),
        headers={n: str(v) for n, v in parsed.items() if n.lower() not in structural},
        tags={t["Name"]: t["Value"] for t in body.get("EmailTags", ())},
    )
