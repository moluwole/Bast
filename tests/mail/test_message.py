"""The mail message: what is accepted, what is refused, and how it travels as JSON."""

import json
from dataclasses import replace
from typing import Any

import pytest

from bast.errors import NotRetryable
from bast.mail.message import Attachment, Message
from bast.mail.transport import MailError, PermanentMailError, RetryableMailError, Sent


def test_message_requires_recipient_and_body() -> None:
    with pytest.raises(ValueError, match="recipient"):
        Message(to=(), subject="Hi", text="Body")
    with pytest.raises(ValueError, match="body"):
        Message(to=("a@example.com",), subject="Hi")
    assert Message(to=("a@example.com",), subject="Hi", text="Body").html is None
    assert Message(to=("a@example.com",), subject="Hi", html="<p>Body</p>").text is None


@pytest.mark.parametrize("address", ["nobody", "Name <nobody>", ""])
def test_message_refuses_addresses_without_an_at_sign(address: str) -> None:
    with pytest.raises(ValueError, match="address"):
        Message(to=(address,), subject="Hi", text="Body")


def test_message_accepts_display_names() -> None:
    message = Message(to=("Ada Lovelace <ada@example.com>",), subject="Hi", text="Body")
    assert message.to == ("Ada Lovelace <ada@example.com>",)


@pytest.mark.parametrize("bad", ["x\r\nBcc: evil@example.com", "x\ny", "x\ry"])
@pytest.mark.parametrize("where", ["subject", "to", "cc", "bcc", "reply_to", "sender", "header_name", "header_value", "tag_name", "tag_value"])
def test_message_refuses_header_injection(where: str, bad: str) -> None:
    address = f"a{bad}@example.com"
    fields: dict[str, Any] = {"to": ("a@example.com",), "subject": "Hi", "text": "Body"}
    match where:
        case "subject":
            fields["subject"] = bad
        case "to" | "cc" | "bcc" | "reply_to":
            fields[where] = (address,)
        case "sender":
            fields["sender"] = address
        case "header_name":
            fields["headers"] = {bad: "v"}
        case "header_value":
            fields["headers"] = {"X-Ok": bad}
        case "tag_name":
            fields["tags"] = {bad: "v"}
        case _:
            fields["tags"] = {"k": bad}
    with pytest.raises(ValueError, match="line break|CR|LF"):
        Message(**fields)


def test_message_json_round_trip() -> None:
    message = Message(
        to=("a@example.com", "Bo <b@example.com>"),
        subject="Héllo ☕",
        text="plain",
        html="<p>rich</p>",
        cc=("c@example.com",),
        bcc=("d@example.com",),
        reply_to=("r@example.com",),
        sender="Shop <shop@example.com>",
        attachments=(
            Attachment(filename="a.bin", content=bytes(range(256))),
            Attachment(filename="b.pdf", content=b"%PDF", content_type="application/pdf"),
        ),
        headers={"X-Trace": "1"},
        tags={"campaign": "welcome"},
    )
    data = message.to_json()
    assert json.loads(json.dumps(data)) == data  # plain JSON, attachments as base64 text
    assert Message.from_json(data) == message


def test_message_json_round_trip_minimal() -> None:
    message = Message(to=("a@example.com",), subject="Hi", text="Body")
    assert Message.from_json(message.to_json()) == message


def test_message_is_frozen_and_copies_its_mappings() -> None:
    headers = {"X-A": "1"}
    message = Message(to=["a@example.com"], subject="Hi", text="Body", headers=headers)  # pyright: ignore[reportArgumentType]
    headers["X-B"] = "2"
    assert message.headers == {"X-A": "1"}
    assert message.to == ("a@example.com",)
    with pytest.raises(AttributeError):
        message.subject = "Other"  # pyright: ignore[reportAttributeAccessIssue]
    assert replace(message, subject="Other").subject == "Other"


def test_attachment_defaults_to_octet_stream() -> None:
    assert Attachment(filename="a", content=b"").content_type == "application/octet-stream"


def test_mail_errors_form_the_documented_hierarchy() -> None:
    assert issubclass(RetryableMailError, MailError)
    assert issubclass(PermanentMailError, MailError)
    assert issubclass(PermanentMailError, NotRetryable)
    assert not issubclass(RetryableMailError, NotRetryable)
    assert Sent().provider_id is None
    assert Sent(provider_id="abc").provider_id == "abc"
