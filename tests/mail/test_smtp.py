"""The SMTP transport against a fake `smtplib`: the transport test suite, TLS rules, Unicode,
Bcc handling and error classification."""

import logging
import smtplib
import socket
import ssl
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from email import message_from_bytes, policy
from email.message import EmailMessage
from typing import Any, Literal

import pytest

from bast.errors import ConfigurationError
from bast.mail.message import Attachment, Message
from bast.mail.mime import build_mime
from bast.mail.testing import TransportContract
from bast.mail.transport import (
    PermanentMailError,
    RetryableMailError,
    Sent,
    Transport,
    transport_factory,
)
from bast.mail.transports import smtp as smtp_module
from bast.mail.transports.smtp import SmtpTransport

_STRUCTURAL = {"from", "to", "cc", "reply-to", "subject", "date", "message-id", "mime-version", "content-type", "content-transfer-encoding"}


@dataclass
class Delivery:
    message: EmailMessage
    raw: bytes
    from_addr: str | None
    to_addrs: list[str]


@dataclass
class FakeServer:
    """What the fake `smtplib` classes talk to: the server's extensions, failures to inject at a
    stage (`connect`, `starttls`, `login`, `send`), the connections made and the mail accepted."""

    extensions: frozenset[str] = frozenset({"starttls"})
    fail_at: dict[str, Exception] = field(default_factory=lambda: {})
    connections: list["FakeSmtp"] = field(default_factory=lambda: [])
    deliveries: list[Delivery] = field(default_factory=lambda: [])
    refused: dict[str, tuple[int, bytes]] = field(default_factory=lambda: {})  # what send_message returns


class FakeSmtp:
    server: FakeServer
    implicit_tls = False

    def __init__(self, host: str, port: int, timeout: float = 0, context: object = None) -> None:
        self.host, self.port, self.timeout, self.context = host, port, timeout, context
        self.calls: list[str] = []
        self.tls = type(self).implicit_tls
        self.server.connections.append(self)
        self._maybe_fail("connect")

    def _maybe_fail(self, stage: str) -> None:
        if stage in self.server.fail_at:
            raise self.server.fail_at[stage]

    def __enter__(self) -> "FakeSmtp":
        return self

    def __exit__(self, *exc: object) -> None:
        self.calls.append("quit")

    def ehlo(self) -> None:
        self.calls.append("ehlo")

    def has_extn(self, name: str) -> bool:
        return name.lower() in self.server.extensions and not self.tls

    def starttls(self, context: object = None) -> None:
        self._maybe_fail("starttls")
        self.tls = True
        self.calls.append("starttls")

    def login(self, user: str, password: str) -> None:
        self._maybe_fail("login")
        self.calls.append(f"login:{'tls' if self.tls else 'clear'}")

    def send_message(self, message: EmailMessage, from_addr: str | None = None, to_addrs: list[str] | None = None) -> dict[str, Any]:
        self._maybe_fail("send")
        self.calls.append(f"send:{'tls' if self.tls else 'clear'}")
        raw = message.as_bytes()
        self.server.deliveries.append(Delivery(message, raw, from_addr, list(to_addrs or [])))
        return dict(self.server.refused)


class FakeSmtpSsl(FakeSmtp):
    implicit_tls = True


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeServer]:
    fake = FakeServer()
    smtp_class = type("BoundSmtp", (FakeSmtp,), {"server": fake})
    ssl_class = type("BoundSmtpSsl", (FakeSmtpSsl,), {"server": fake})
    monkeypatch.setattr(smtp_module.smtplib, "SMTP", smtp_class)
    monkeypatch.setattr(smtp_module.smtplib, "SMTP_SSL", ssl_class)
    yield fake


def reconstruct(delivery: Delivery, tags: dict[str, str]) -> Message:
    """Rebuild the Message from what went over the wire (tags never do: the caller supplies them)."""
    parsed = message_from_bytes(delivery.raw, policy=policy.default)
    assert isinstance(parsed, EmailMessage)

    def split(name: str) -> tuple[str, ...]:
        out: list[str] = []
        for value in parsed.get_all(name, []):
            out.extend(a.display_name and f"{a.display_name} <{a.addr_spec}>" or a.addr_spec for a in value.addresses)
        return tuple(out)

    to, cc, reply_to = split("To"), split("Cc"), split("Reply-To")
    visible = {a.rpartition("<")[2].rstrip(">") for a in (*to, *cc)}
    bcc = tuple(a for a in delivery.to_addrs if a not in visible)
    text_part = parsed.get_body(preferencelist=("plain",))
    html_part = parsed.get_body(preferencelist=("html",))
    attachments = tuple(
        Attachment(filename=part.get_filename() or "", content=part.get_content(), content_type=part.get_content_type())
        for part in parsed.iter_attachments()
    )
    headers = {name: str(value) for name, value in parsed.items() if name.lower() not in _STRUCTURAL}
    def body(part: Any) -> str | None:
        return None if part is None else part.get_content().removesuffix("\n")

    return Message(
        to=to,
        subject=str(parsed["Subject"]),
        text=body(text_part),
        html=body(html_part),
        cc=cc,
        bcc=bcc,
        reply_to=reply_to,
        attachments=attachments,
        headers=headers,
        tags=tags,
    )


class RecordingSmtp(SmtpTransport):
    """Remembers each message's tags by subject: tags are provider metadata SMTP cannot carry."""

    def __init__(self, **options: Any) -> None:
        super().__init__(**options)
        self.tags_by_subject: dict[str, dict[str, str]] = {}

    async def send(self, message: Message, *, sender: str) -> Any:
        self.tags_by_subject[message.subject] = dict(message.tags)
        return await super().send(message, sender=sender)


class TestSmtpTransport(TransportContract):
    @pytest.fixture(autouse=True)
    def _server(self, server: FakeServer) -> None:
        self.server = server

    def make_transport(self) -> Transport:
        return RecordingSmtp(host="mail.example.com", port=587)

    def make_failing_transport(self, kind: Literal["retryable", "permanent"]) -> Transport:
        self.server.fail_at["send"] = (
            smtplib.SMTPServerDisconnected("gone") if kind == "retryable" else smtplib.SMTPRecipientsRefused({"a@example.com": (550, b"no")})
        )
        return RecordingSmtp(host="mail.example.com")

    def delivered(self, transport: Transport) -> list[Message]:
        assert isinstance(transport, RecordingSmtp)
        out: list[Message] = []
        for delivery in self.server.deliveries:
            subject = str(delivery.message["Subject"])
            out.append(reconstruct(delivery, transport.tags_by_subject[subject]))
        return out

    def delivered_senders(self, transport: Transport) -> list[str]:
        return [str(d.message["From"]) for d in self.server.deliveries]


MESSAGE = Message(to=("a@example.com",), subject="Hi", text="Body")


@pytest.mark.parametrize("port", [25, 587, 2525])
async def test_smtp_tls_rules_starttls_whenever_offered(server: FakeServer, port: int) -> None:
    transport = SmtpTransport(host="mail", port=port, username="u", password="p")
    await transport.send(MESSAGE, sender="app@example.com")
    [conn] = server.connections
    assert conn.calls == ["ehlo", "starttls", "ehlo", "login:tls", "send:tls", "quit"]


async def test_smtp_tls_rules_port_465_is_implicit_tls(server: FakeServer) -> None:
    transport = SmtpTransport(host="mail", port=465, username="u", password="p")
    await transport.send(MESSAGE, sender="app@example.com")
    [conn] = server.connections
    assert type(conn).implicit_tls and conn.context is not None
    assert conn.calls == ["login:tls", "send:tls", "quit"]


async def test_smtp_tls_rules_credentials_without_tls_are_refused(server: FakeServer) -> None:
    server.extensions = frozenset()
    transport = SmtpTransport(host="mail", port=25, username="u", password="secret-pw")
    with pytest.raises(PermanentMailError, match="TLS") as info:
        await transport.send(MESSAGE, sender="app@example.com")
    assert "secret-pw" not in str(info.value)
    [conn] = server.connections
    assert not any(call.startswith(("login", "send")) for call in conn.calls)
    assert server.deliveries == []


async def test_smtp_without_credentials_may_use_a_plain_relay(server: FakeServer) -> None:
    server.extensions = frozenset()
    transport = SmtpTransport(host="relay", port=25)
    await transport.send(MESSAGE, sender="app@example.com")
    [conn] = server.connections
    assert conn.calls == ["ehlo", "send:clear", "quit"]


async def test_smtp_unicode_round_trip(server: FakeServer) -> None:
    message = Message(
        to=("Zoë Ångström <zoe@example.com>",),
        subject="Café ☕ 日本語",
        text="héllo wörld ☕",
        html="<p>héllo ☕</p>",
        attachments=(Attachment(filename="résumé 日本.pdf", content=b"%PDF", content_type="application/pdf"),),
    )
    await SmtpTransport(host="mail").send(message, sender="Shop ☕ <shop@example.com>")
    [delivery] = server.deliveries
    parsed = message_from_bytes(delivery.raw, policy=policy.default)
    assert isinstance(parsed, EmailMessage)
    assert parsed["Subject"] == "Café ☕ 日本語"
    assert parsed["From"].addresses[0].display_name == "Shop ☕"
    assert parsed["To"].addresses[0].display_name == "Zoë Ångström"
    body = parsed.get_body(preferencelist=("plain",))
    assert body is not None and body.get_content() == "héllo wörld ☕\n"
    [attachment] = list(parsed.iter_attachments())
    assert attachment.get_filename() == "résumé 日本.pdf"
    assert attachment.get_content_type() == "application/pdf"
    assert attachment.get_content() == b"%PDF"


async def test_smtp_bcc_not_in_headers(server: FakeServer) -> None:
    message = Message(to=("a@example.com",), cc=("c@example.com",), bcc=("Hidden <b@example.com>",), subject="Hi", text="Body")
    await SmtpTransport(host="mail").send(message, sender="Shop <shop@example.com>")
    [delivery] = server.deliveries
    assert delivery.to_addrs == ["a@example.com", "c@example.com", "b@example.com"]
    assert delivery.from_addr == "shop@example.com"
    assert "bcc" not in {name.lower() for name in delivery.message.keys()}
    assert b"b@example.com" not in delivery.raw


@pytest.mark.parametrize(
    ("stage", "error"),
    [
        ("connect", smtplib.SMTPConnectError(421, b"busy")),
        ("connect", ConnectionRefusedError("refused")),
        ("connect", socket.timeout("timed out")),
        ("connect", TimeoutError("timed out")),
        ("connect", OSError("unreachable")),
        ("send", smtplib.SMTPServerDisconnected("dropped")),
        ("send", smtplib.SMTPResponseException(451, b"try later")),
        ("send", smtplib.SMTPDataError(452, b"insufficient storage")),
        ("send", smtplib.SMTPRecipientsRefused({"a@example.com": (450, b"greylisted")})),
        ("send", smtplib.SMTPRecipientsRefused({"a@example.com": (450, b"later"), "b@example.com": (550, b"no")})),
        ("send", smtplib.SMTPSenderRefused(451, b"refused", "x@example.com")),
        ("login", smtplib.SMTPAuthenticationError(454, b"temporary auth failure")),
    ],
)
async def test_smtp_classifies_errors_retryable(server: FakeServer, stage: str, error: Exception) -> None:
    server.fail_at[stage] = error
    with pytest.raises(RetryableMailError) as info:
        await SmtpTransport(host="mail", username="u", password="p").send(MESSAGE, sender="app@example.com")
    assert type(error).__name__ in str(info.value)


@pytest.mark.parametrize(
    "error",
    [
        smtplib.SMTPResponseException(550, b"no such user"),
        smtplib.SMTPDataError(554, b"rejected"),
        smtplib.SMTPRecipientsRefused({"a@example.com": (550, b"no"), "b@example.com": (551, b"no")}),
        smtplib.SMTPAuthenticationError(535, b"bad credentials"),
        smtplib.SMTPSenderRefused(553, b"bad sender", "x@example.com"),
        ssl.SSLCertVerificationError("certificate verify failed"),
    ],
)
async def test_smtp_classifies_errors_permanent(server: FakeServer, error: Exception) -> None:
    server.fail_at["send"] = error
    with pytest.raises(PermanentMailError) as info:
        await SmtpTransport(host="mail").send(MESSAGE, sender="app@example.com")
    assert type(error).__name__ in str(info.value)


async def test_smtp_error_messages_never_carry_the_password(server: FakeServer) -> None:
    server.fail_at["login"] = smtplib.SMTPAuthenticationError(535, b"password=hunter2 rejected")
    transport = SmtpTransport(host="mail", username="u", password="hunter2")
    with pytest.raises(PermanentMailError) as info:
        await transport.send(MESSAGE, sender="app@example.com")
    assert "hunter2" not in str(info.value) and "535" in str(info.value)
    assert "hunter2" not in repr(transport)


async def test_smtp_does_not_block_the_event_loop(server: FakeServer, monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio
    import threading

    seen: list[bool] = []
    original = FakeSmtp.send_message

    def record(self: FakeSmtp, *args: Any, **kwargs: Any) -> dict[str, Any]:
        seen.append(threading.current_thread() is threading.main_thread())
        return original(self, *args, **kwargs)

    monkeypatch.setattr(FakeSmtp, "send_message", record)
    await asyncio.wait_for(SmtpTransport(host="mail").send(MESSAGE, sender="a@example.com"), 5)
    assert seen == [False]


async def test_smtp_partial_refusal_returns_sent_and_logs_a_warning(server: FakeServer, caplog: pytest.LogCaptureFixture) -> None:
    server.refused = {"b@example.com": (550, b"no such user")}
    message = Message(to=("a@example.com", "b@example.com"), subject="Hi", text="secret body")
    with caplog.at_level(logging.WARNING, logger="bast.mail"):
        result = await SmtpTransport(host="mail").send(message, sender="app@example.com")
    assert isinstance(result, Sent)
    [record] = [r for r in caplog.records if r.name == "bast.mail"]
    assert "1" in record.getMessage() and "550" in record.getMessage()
    assert "secret body" not in caplog.text and "b@example.com" not in caplog.text


async def test_smtp_certificate_failure_message_has_class_only(server: FakeServer) -> None:
    server.fail_at["connect"] = ssl.SSLCertVerificationError("hostname 'mail' doesn't match")
    with pytest.raises(PermanentMailError) as info:
        await SmtpTransport(host="mail").send(MESSAGE, sender="app@example.com")
    assert "SSLCertVerificationError" in str(info.value) and "doesn't match" not in str(info.value)


@pytest.mark.parametrize("sender", ["", "no address here", "<>"])
async def test_smtp_unparseable_sender_is_permanent_before_connecting(server: FakeServer, sender: str) -> None:
    with pytest.raises(PermanentMailError, match="sender"):
        await SmtpTransport(host="mail").send(MESSAGE, sender=sender)
    assert server.connections == []


async def test_smtp_returns_the_message_id_as_provider_id(server: FakeServer) -> None:
    result = await SmtpTransport(host="mail").send(MESSAGE, sender="App <app@shop.example.com>")
    [delivery] = server.deliveries
    message_id = str(delivery.message["Message-ID"])
    assert message_id.endswith("@shop.example.com>") and result.provider_id == message_id


async def test_smtp_returns_a_caller_supplied_message_id(server: FakeServer) -> None:
    message = Message(to=("a@example.com",), subject="Hi", text="x", headers={"Message-ID": "<mine@example.com>"})
    result = await SmtpTransport(host="mail").send(message, sender="app@example.com")
    assert result.provider_id == "<mine@example.com>"
    assert [str(d.message["Message-ID"]) for d in server.deliveries] == ["<mine@example.com>"]


@pytest.mark.parametrize("option", ["port", "timeout"])
@pytest.mark.parametrize("value", [None, "", "abc"])
def test_smtp_factory_rejects_a_bad_number_naming_the_option(option: str, value: Any) -> None:
    with pytest.raises(ConfigurationError, match=option):
        transport_factory("smtp")({"host": "h", option: value})


def test_smtp_factory_is_registered_as_a_built_in() -> None:
    factory: Callable[..., Transport] = transport_factory("smtp")
    transport = factory({"host": "smtp.example.com", "port": "2525", "username": "u", "password": "p", "timeout": 5})
    assert isinstance(transport, SmtpTransport)
    assert (transport.host, transport.port, transport.username, transport.password, transport.timeout) == (
        "smtp.example.com", 2525, "u", "p", 5.0,
    )


def test_smtp_factory_defaults() -> None:
    transport = transport_factory("smtp")({"host": "h"})
    assert isinstance(transport, SmtpTransport)
    assert (transport.port, transport.username, transport.password, transport.timeout) == (587, None, None, 30.0)


@pytest.mark.parametrize("config", [{}, {"host": ""}, {"host": None}])
def test_smtp_factory_requires_host(config: dict[str, Any]) -> None:
    with pytest.raises(ConfigurationError, match="host"):
        transport_factory("smtp")(config)


def test_password_is_not_in_repr() -> None:
    assert "secret" not in repr(SmtpTransport(host="h", username="u", password="secret"))


def _parse(message: EmailMessage) -> EmailMessage:
    parsed = message_from_bytes(message.as_bytes(), policy=policy.default)
    assert isinstance(parsed, EmailMessage)
    return parsed


class TestBuildMime:
    def test_text_only_is_a_single_part(self) -> None:
        mime = _parse(build_mime(MESSAGE, sender="App <app@example.com>"))
        assert mime.get_content_type() == "text/plain"
        assert mime["From"] == "App <app@example.com>"
        assert mime["To"] == "a@example.com"
        assert mime["Subject"] == "Hi"

    def test_html_only_is_a_single_part(self) -> None:
        mime = _parse(build_mime(Message(to=("a@example.com",), subject="Hi", html="<p>x</p>"), sender="a@example.com"))
        assert mime.get_content_type() == "text/html"

    def test_text_and_html_is_multipart_alternative(self) -> None:
        message = Message(to=("a@example.com",), subject="Hi", text="plain", html="<p>rich</p>")
        mime = _parse(build_mime(message, sender="a@example.com"))
        assert mime.get_content_type() == "multipart/alternative"
        assert [p.get_content_type() for p in mime.iter_parts()] == ["text/plain", "text/html"]

    def test_attachments_with_text_and_html(self) -> None:
        message = Message(
            to=("a@example.com",), subject="Hi", text="plain", html="<p>rich</p>",
            attachments=(Attachment("a.csv", b"1,2", "text/csv"), Attachment("b.bin", b"\x00\xff")),
        )
        mime = _parse(build_mime(message, sender="a@example.com"))
        assert mime.get_content_type() == "multipart/mixed"
        attached = list(mime.iter_attachments())
        assert [(a.get_filename(), a.get_content_type()) for a in attached] == [
            ("a.csv", "text/csv"), ("b.bin", "application/octet-stream"),
        ]
        assert attached[1].get_content() == b"\x00\xff"

    def test_headers_and_recipients_and_no_bcc_no_tags(self) -> None:
        message = Message(
            to=("a@example.com", "b@example.com"), cc=("c@example.com",), bcc=("d@example.com",),
            reply_to=("r@example.com",), subject="Hi", text="x", headers={"X-Trace": "abc"}, tags={"campaign": "welcome"},
        )
        mime = build_mime(message, sender="s@example.com")
        assert mime["To"] == "a@example.com, b@example.com"
        assert mime["Cc"] == "c@example.com"
        assert mime["Reply-To"] == "r@example.com"
        assert mime["X-Trace"] == "abc"
        assert mime["Bcc"] is None
        assert "welcome" not in mime.as_string() and "campaign" not in mime.as_string()
        assert "d@example.com" not in mime.as_string()

    def test_date_and_message_id_are_added(self) -> None:
        mime = build_mime(MESSAGE, sender="App <app@shop.example.com>")
        assert mime["Date"].datetime.utcoffset().total_seconds() == 0  # type: ignore[union-attr]
        assert str(mime["Message-ID"]).startswith("<") and str(mime["Message-ID"]).endswith("@shop.example.com>")

    def test_caller_supplied_date_and_message_id_are_kept(self) -> None:
        message = Message(
            to=("a@example.com",), subject="Hi", text="x",
            headers={"Date": "Mon, 01 Jan 2024 00:00:00 GMT", "Message-ID": "<mine@example.com>"},
        )
        mime = build_mime(message, sender="app@example.com")
        assert [d.datetime.isoformat() for d in mime.get_all("Date")] == ["2024-01-01T00:00:00+00:00"]  # type: ignore[union-attr]
        assert mime.get_all("Message-ID") == ["<mine@example.com>"]

    def test_message_sender_field_is_not_the_from_header(self) -> None:
        message = Message(to=("a@example.com",), subject="Hi", text="x", sender="override@example.com")
        assert build_mime(message, sender="resolved@example.com")["From"] == "resolved@example.com"


async def test_smtp_attachment_keeps_its_content_type_parameters(server: FakeServer) -> None:
    message = Message(
        to=("a@example.com",),
        subject="Hi",
        text="Body",
        attachments=(Attachment("notes.txt", "héllo".encode("latin-1"), " text/plain;\tcharset=iso-8859-1; format=flowed;"),),
    )
    await SmtpTransport(host="mail").send(message, sender="shop@example.com")
    [delivery] = server.deliveries
    parsed = message_from_bytes(delivery.raw, policy=policy.default)
    assert isinstance(parsed, EmailMessage)
    [attachment] = list(parsed.iter_attachments())
    assert attachment.get_content_type() == "text/plain"
    assert attachment.get_param("charset") == "iso-8859-1"
    assert attachment.get_param("format") == "flowed"
    assert attachment.get_filename() == "notes.txt"
    assert attachment.get_payload(decode=True) == "héllo".encode("latin-1")


def test_build_mime_writes_quoted_parameters_back_quoted() -> None:
    message = Message(
        to=("a@example.com",),
        subject="Hi",
        text="Body",
        attachments=(Attachment("a.csv", b"x", 'text/csv; charset="utf-8"; header=present'),),
    )
    [attachment] = list(build_mime(message, sender="shop@example.com").iter_attachments())
    assert attachment.get_content_type() == "text/csv"
    assert attachment.get_param("charset") == "utf-8"
    assert attachment.get_param("header") == "present"


async def test_smtp_a_header_the_email_package_refuses_to_write_is_permanent(
    server: FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    from email.errors import MessageError  # HeaderWriteError (3.12.5+) is one; 3.12.3 has no such class

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise MessageError("folded header contains newline")

    monkeypatch.setattr(SmtpTransport, "_send", refuse)
    with pytest.raises(PermanentMailError, match="refuses") as info:
        await SmtpTransport(host="mail").send(Message(to=("a@example.com",), subject="Hi", text="x"), sender="s@example.com")
    assert info.value.__context__ is None and info.value.__cause__ is None


def test_build_mime_never_writes_a_name_parameter_of_its_own() -> None:
    message = Message(to=("a@example.com",), subject="Hi", text="x", attachments=(Attachment("r.txt", b"x", "text/plain"),))
    object.__setattr__(message.attachments[0], "content_type", 'text/plain; name="evil.exe"; charset=utf-8')
    [attachment] = list(build_mime(message, sender="s@example.com").iter_attachments())
    assert attachment.get_param("name") is None and attachment.get_param("charset") == "utf-8"
    assert attachment.get_filename() == "r.txt"
