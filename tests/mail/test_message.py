"""The mail message: what is accepted, what is refused, and how it travels as JSON."""

import json
from dataclasses import replace
from typing import Any

import pytest

from bast.errors import NotRetryable
from bast.mail.message import Attachment, Message, parse_media_type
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


LINE_ENDS = ["\r", "\n", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029"]
CONTROLS = ["\x00", "\x01", "\x07", "\x08", "\x1b", "\x1f", "\x7f"]
FIELDS = ["subject", "to", "cc", "bcc", "reply_to", "sender", "to_name", "sender_name", "header_name", "header_value", "tag_name", "tag_value"]


def build(where: str, bad: str) -> Message:
    """A message with `bad` placed in the field `where`."""
    address = f"a{bad}b@example.com"
    named = f"Na{bad}me <a@example.com>"
    fields: dict[str, Any] = {"to": ("a@example.com",), "subject": "Hi", "text": "Body"}
    match where:
        case "subject":
            fields["subject"] = f"x{bad}y"
        case "to" | "cc" | "bcc" | "reply_to":
            fields[where] = (address,)
        case "sender":
            fields["sender"] = address
        case "to_name":
            fields["to"] = (named,)
        case "sender_name":
            fields["sender"] = named
        case "header_name":
            fields["headers"] = {f"X{bad}A": "v"}
        case "header_value":
            fields["headers"] = {"X-Ok": f"v{bad}w"}
        case "tag_name":
            fields["tags"] = {f"k{bad}": "v"}
        case _:
            fields["tags"] = {"k": f"v{bad}w"}
    return Message(**fields)


@pytest.mark.parametrize("where", FIELDS)
@pytest.mark.parametrize("bad", LINE_ENDS + CONTROLS)
def test_message_refuses_header_injection(where: str, bad: str) -> None:
    with pytest.raises(ValueError):
        build(where, bad)


@pytest.mark.parametrize("where", [f for f in FIELDS if f != "header_value"])
def test_tab_is_refused_everywhere_but_header_values(where: str) -> None:
    with pytest.raises(ValueError):
        build(where, "\t")


def test_tab_is_allowed_inside_a_header_value() -> None:
    assert build("header_value", "\t").headers == {"X-Ok": "v\tw"}


@pytest.mark.parametrize("name", ["X-Trace", "List-Unsubscribe", "x_custom.1"])
def test_message_accepts_ordinary_header_names(name: str) -> None:
    assert Message(to=("a@example.com",), subject="Hi", text="B", headers={name: "v"}).headers == {name: "v"}


@pytest.mark.parametrize("name", ["", "X Trace", "X:Trace", "X-Tr\u00e4ce", "X-Trace:", " X"])
def test_message_refuses_malformed_header_names(name: str) -> None:
    with pytest.raises(ValueError, match="header name"):
        Message(to=("a@example.com",), subject="Hi", text="B", headers={name: "v"})


@pytest.mark.parametrize(
    "name", ["To", "cc", "BCC", "From", "reply-to", "Subject", "SENDER", "Content-Type", "content-transfer-encoding", "Content-Disposition"]
)
def test_message_refuses_reserved_header_names(name: str) -> None:
    with pytest.raises(ValueError, match="reserved"):
        Message(to=("a@example.com",), subject="Hi", text="B", headers={name: "v"})


@pytest.mark.parametrize(
    "address",
    ["a@x.com, b@y.com", "a@", "@x.com", "a b@x.com", "a@x.com\x00", "a@b@c.com", "a@x.com,", "Name <a@x.com> <b@y.com>", "a@ x.com", "a@x .com", "<>", "Name <>"],
)
def test_message_refuses_malformed_addresses(address: str) -> None:
    with pytest.raises(ValueError, match="address"):
        Message(to=(address,), subject="Hi", text="Body")
    with pytest.raises(ValueError, match="address"):
        Message(to=("ok@example.com",), subject="Hi", text="Body", sender=address)


@pytest.mark.parametrize("address", ["Zo\u00eb <zoe@m\u00fcnchen.de>", "a+tag@x.com", '"Last, First" <a@x.com>', "a@x.com", "<a@x.com>", "Ada L. <ada@mail.example.co.uk>"])
def test_message_accepts_valid_addresses(address: str) -> None:
    assert Message(to=(address,), subject="Hi", text="Body").to == (address,)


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


# --- from_json: a job envelope's inputs feed it, so malformed data is a ValueError naming the field ---------


def _good() -> dict[str, Any]:
    return Message(
        to=("a@example.com",), subject="Hi", text="Body", attachments=(Attachment(filename="a.txt", content=b"x"),)
    ).to_json()


@pytest.mark.parametrize(
    ("change", "field"),
    [
        ({"to": None}, "to"),
        ({"to": "a@example.com"}, "to"),
        ({"to": [1]}, "to"),
        ({"subject": 5}, "subject"),
        ({"text": 5}, "text"),
        ({"html": ["x"]}, "html"),
        ({"cc": "c@example.com"}, "cc"),
        ({"bcc": [None]}, "bcc"),
        ({"reply_to": 1}, "reply_to"),
        ({"sender": 1}, "sender"),
        ({"attachments": "x"}, "attachments"),
        ({"attachments": [1]}, "attachments"),
        ({"attachments": [{"content": "eA==", "content_type": "text/plain"}]}, "filename"),
        ({"attachments": [{"filename": "a", "content": "!!not base64!!"}]}, "content"),
        ({"attachments": [{"filename": "a", "content": 5}]}, "content"),
        ({"attachments": [{"filename": "a", "content": "eA==", "content_type": 1}]}, "content_type"),
        ({"headers": [1]}, "headers"),
        ({"headers": {"X-A": 1}}, "headers"),
        ({"tags": "x"}, "tags"),
    ],
)
def test_from_json_names_the_malformed_field(change: dict[str, Any], field: str) -> None:
    data = {**_good(), **change}
    with pytest.raises(ValueError, match=field):
        Message.from_json(data)


@pytest.mark.parametrize("field", ["to", "subject"])
def test_from_json_names_a_missing_field(field: str) -> None:
    data = _good()
    del data[field]
    with pytest.raises(ValueError, match=field):
        Message.from_json(data)


def test_from_json_rejects_what_is_not_a_mapping() -> None:
    with pytest.raises(ValueError, match="message"):
        Message.from_json(["a"])  # pyright: ignore[reportArgumentType]


def test_from_json_never_echoes_the_body_in_its_error() -> None:
    data = {**_good(), "text": "SECRET-BODY-TOKEN", "subject": 5}
    with pytest.raises(ValueError) as info:
        Message.from_json(data)
    assert "SECRET-BODY-TOKEN" not in str(info.value)


def test_a_reserved_header_error_names_the_rule_never_the_value() -> None:
    with pytest.raises(ValueError, match="reserved") as info:
        Message(to=("a@example.com",), subject="Hi", text="x", headers={"Content-SECRETNAME": "v"})
    assert "SECRETNAME" not in str(info.value)
    with pytest.raises(ValueError, match="reserved") as info:
        Message(to=("a@example.com",), subject="Hi", text="x", headers={"Subject": "v"})
    assert "Subject" not in str(info.value)


# --- attachments (filename and content type reach part headers) ---------------------------------------


@pytest.mark.parametrize(
    "filename",
    ["", "a\r\nb.txt", "a\nX-Evil: 1", "a\x00b", "a b", "a\tb", "../../etc/passwd", "dir/a.txt", "dir\\a.txt"],
)
def test_message_refuses_an_attachment_with_an_unsafe_filename(filename: str) -> None:
    with pytest.raises(ValueError, match="filename") as info:
        Message(to=("a@example.com",), subject="Hi", text="x", attachments=(Attachment(filename=filename, content=b"x"),))
    assert filename not in str(info.value) or not filename


@pytest.mark.parametrize(
    "content_type",
    [
        "",
        "text",
        "text/",
        "/plain",
        "text plain",
        "text/plain\r\nX-Evil: 1",
        'text/plain"; x="1',
        "text/plain; charset",
        "text/plain; =utf-8",
        'text/plain; name="a\nb"',
        "text/pl ain",
        "text/plain\x00",
        "text/plain;\x85charset=utf-8",
    ],
)
def test_message_refuses_an_attachment_content_type_that_is_not_a_media_type(content_type: str) -> None:
    with pytest.raises(ValueError, match="content type"):
        Message(to=("a@example.com",), subject="Hi", text="x", attachments=(Attachment("a.txt", b"x", content_type),))


@pytest.mark.parametrize(
    "content_type",
    [
        "application/pdf",
        "text/plain; charset=utf-8",
        "text/plain;charset=utf-8; format=flowed",
        'text/plain; name="report 2026.txt"',
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "image/svg+xml",
    ],
)
def test_attachment_accepts_media_types_with_parameters(content_type: str) -> None:
    message = Message(to=("a@example.com",), subject="Hi", text="x", attachments=(Attachment("a.bin", b"x", content_type),))
    kept = parse_media_type(content_type)
    kept[2].pop("name", None)  # the attachment's filename is the only name it carries
    assert parse_media_type(message.attachments[0].content_type) == kept


@pytest.mark.parametrize(
    ("content_type", "canonical"),
    [
        ("application/pdf", "application/pdf"),
        ("  application/pdf  ", "application/pdf"),
        ("\tapplication/pdf\t", "application/pdf"),
        ("application/pdf;", "application/pdf"),
        ("application/pdf ; ", "application/pdf"),
        ("text/plain;charset=utf-8", "text/plain; charset=utf-8"),
        ("text/plain;\tcharset=utf-8", "text/plain; charset=utf-8"),
        ("text/plain ;\t charset=utf-8;", "text/plain; charset=utf-8"),
        ("text/plain;charset=utf-8; format=flowed", "text/plain; charset=utf-8; format=flowed"),
        ('text/plain; name="report 2026.txt"', "text/plain"),
        ('text/plain; charset=utf-8; NAME="../evil.exe"; filename*0=a', "text/plain; charset=utf-8"),
        ('text/plain; charset="utf-8"', "text/plain; charset=utf-8"),
        ('text/plain; x-note="a \\"b\\" c"', 'text/plain; x-note="a \\"b\\" c"'),
    ],
)
def test_attachment_content_type_is_kept_in_its_canonical_form(content_type: str, canonical: str) -> None:
    message = Message(to=("a@example.com",), subject="Hi", text="x", attachments=(Attachment("a.bin", b"x", content_type),))
    assert message.attachments[0].content_type == canonical


@pytest.mark.parametrize(
    ("content_type", "parsed"),
    [
        ("application/pdf", ("application", "pdf", dict[str, str]())),
        (" text/plain;\tcharset=utf-8 ;", ("text", "plain", {"charset": "utf-8"})),
        ('text/plain; name="a \\"b\\""; charset=utf-8', ("text", "plain", {"name": 'a "b"', "charset": "utf-8"})),
    ],
)
def test_parse_media_type_splits_type_subtype_and_parameters(content_type: str, parsed: tuple[str, str, dict[str, str]]) -> None:
    assert parse_media_type(content_type) == parsed


@pytest.mark.parametrize("content_type", ["text/plain;;", "text/plain; ;charset=x", "text/plain; charset=a; Charset=b", ";text/plain", "text/plain\r\n", "text/plain;\ncharset=x"])
def test_parse_media_type_refuses_what_is_still_not_a_media_type(content_type: str) -> None:
    with pytest.raises(ValueError, match="content type"):
        parse_media_type(content_type)


def test_a_content_type_longer_than_the_cap_is_refused_and_many_parameters_stay_cheap() -> None:
    import time

    from bast.mail.message import MAX_CONTENT_TYPE_LENGTH

    with pytest.raises(ValueError, match="at most"):
        parse_media_type("a/b; x=" + "y" * MAX_CONTENT_TYPE_LENGTH)
    many = "a/b;" + ";".join(f"p{i}=v" for i in range(4000))
    start = time.process_time()
    parse_media_type(many[:MAX_CONTENT_TYPE_LENGTH].rpartition(";")[0])
    spent = time.process_time() - start
    assert spent < 0.05


@pytest.mark.parametrize("filename", ["résumé.pdf", "report 2026 (final).xlsx", "a.tar.gz", ".hidden"])
def test_attachment_accepts_ordinary_filenames(filename: str) -> None:
    message = Message(to=("a@example.com",), subject="Hi", text="x", attachments=(Attachment(filename, b"x"),))
    assert message.attachments[0].filename == filename


def test_from_json_refuses_an_unsafe_attachment_filename() -> None:
    data = Message(to=("a@example.com",), subject="Hi", text="x", attachments=(Attachment("a.txt", b"x"),)).to_json()
    data["attachments"][0]["filename"] = "a\r\nContent-Type: text/html"
    with pytest.raises(ValueError, match="filename"):
        Message.from_json(data)


def test_the_public_mail_api_is_what_an_app_uses() -> None:
    import bast.mail
    from bast.mail.transport import register_transport

    assert set(bast.mail.__all__) == {
        "MAX_QUEUED_ATTACHMENT_BYTES", "Attachment", "MailError", "Message", "PermanentMailError",
        "RetryableMailError", "Sent", "Transport", "register_transport", "send",
        "MailExpired", "flush", "idempotency_key",
    }
    assert bast.mail.register_transport is register_transport
    assert not hasattr(bast.mail, "register_handler") and not hasattr(bast.mail, "MAIL_EVENT")  # plumbing


@pytest.mark.parametrize(
    "content_type",
    [
        'text/plain; charset="=?utf-8?b?eA0KQmNjOiB2aWN0aW1AZXZpbC5jb20=?="',  # x CRLF Bcc: victim@evil.com
        'text/plain; x="a =?utf-8?q?x=0D=0AX-Inj:_1?= b"',
        'text/plain; charset="=\\?utf-8?b?eA0KWC1Jbmo6IDEy?="',  # escaped: the same encoded word once unescaped
    ],
)
def test_a_content_type_parameter_with_an_encoded_word_is_refused(content_type: str) -> None:
    with pytest.raises(ValueError, match="encoded word") as info:
        Message(to=("a@example.com",), subject="Hi", text="x", attachments=(Attachment("a.txt", b"x", content_type),))
    assert "evil" not in str(info.value)
