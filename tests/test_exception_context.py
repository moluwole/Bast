"""Errors raised in place of one that holds a secret or a caller's value keep no reference to it:
`from None` inside an `except` still leaves the original in `__context__`."""

import base64
import dataclasses
import io
import json
import smtplib
from collections.abc import Iterator
from email.message import EmailMessage
from types import SimpleNamespace
from typing import Any, cast

import click
import httpx
import pytest
from pydantic import SecretStr

from bast import Context, Settings, cli
from bast.auth.tokens import decode_access_claims, issue_access_token
from bast.errors import InvalidInput, Unauthenticated
from bast.jobs import reseal
from bast.jobs.envelope import Envelope
from bast.jobs.reseal import MessageNotOpened
from bast.mail import job as mail_job
from bast.mail import mime, sealed, sending
from bast.mail.job import SendMail
from bast.mail.message import Attachment, Message
from bast.mail.transport import PermanentMailError, RetryableMailError
from bast.mail.transports import aws_credentials
from bast.mail.transports.ses import SesTransport
from bast.mail.transports.smtp import SmtpTransport
from bast.rest import _json_object  # pyright: ignore[reportPrivateUsage]
from bast.settings import configure_settings
from bast.uploads.multipart import _text  # pyright: ignore[reportPrivateUsage]

NOT_ASCII = "hunter2-é"  # b64decode's own error for this holds the whole string


def assert_unchained(error: BaseException) -> None:
    assert [error.__cause__, error.__context__] == [None, None]


@pytest.fixture
def app_key(fresh_process: None) -> Iterator[None]:
    configure_settings(Settings(app_key=SecretStr("exception-context-tests-key-32-bytes-long")))
    yield


def test_a_body_that_is_not_json_is_not_kept() -> None:
    with pytest.raises(InvalidInput) as raised:
        _json_object(b'{"password": "hunter2"', 64)
    assert_unchained(raised.value)


def test_a_body_nested_too_deeply_is_not_kept() -> None:
    with pytest.raises(InvalidInput) as raised:
        _json_object(b'{"password": ' + b"[" * 100 + b'"hunter2"' + b"]" * 100 + b"}", 64)
    assert_unchained(raised.value)
    assert "hunter2" not in str(raised.value)


def test_a_multipart_field_that_is_not_utf8_is_not_kept() -> None:
    with pytest.raises(InvalidInput) as raised:
        _text(b"hunter2\xff")
    assert_unchained(raised.value)


def test_a_refused_access_token_keeps_no_decode_error(app_key: None) -> None:
    expired = issue_access_token(1, ttl=-10)
    with pytest.raises(Unauthenticated) as raised:
        decode_access_claims(expired)
    assert_unchained(raised.value)


async def test_a_queued_mail_that_does_not_open_keeps_nothing(app_key: None, monkeypatch: pytest.MonkeyPatch) -> None:
    # the job runs only under a worker's envelope: give it one, fresh, so the message is what fails
    monkeypatch.setattr(mail_job, "running_envelope", lambda: SimpleNamespace(job_id="j1", enqueued_at=0.0))
    monkeypatch.setattr(mail_job, "_check_age", lambda *_: None)
    with pytest.raises(InvalidInput) as raised:
        await SendMail().handle(cast(Context, None), NOT_ASCII, None)
    assert_unchained(raised.value)


def test_unsealing_what_is_not_base64_keeps_nothing(app_key: None) -> None:
    with pytest.raises(ValueError, match="not valid base64") as raised:
        sealed.unseal(NOT_ASCII)
    assert_unchained(raised.value)


def test_an_attachment_that_is_not_base64_is_not_kept() -> None:
    data = Message(to=("a@example.com",), subject="Hi", text="x").to_json()
    data["attachments"] = [{"filename": "a.txt", "content": NOT_ASCII}]
    with pytest.raises(ValueError, match="not valid base64") as raised:
        Message.from_json(data)
    assert_unchained(raised.value)


async def test_a_message_refused_by_send_keeps_no_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sending, "_installed", lambda: None)
    with pytest.raises(InvalidInput) as raised:
        await sending.send("a@example.com", "Hi\nBcc: x@example.com", "x")
    assert_unchained(raised.value)


def test_an_unsafe_attachment_keeps_no_error() -> None:
    attachment = Attachment("a.txt", b"x")
    message = Message(to=("a@example.com",), subject="Hi", text="x", attachments=(attachment,))
    object.__setattr__(attachment, "filename", "../hunter2")
    with pytest.raises(PermanentMailError) as raised:
        mime.check_attachments(message)
    assert_unchained(raised.value)


def test_a_message_mime_cannot_build_keeps_no_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(message: Message, *, sender: str) -> EmailMessage:
        "hunter2-\ud800".encode()  # the error holds the string it could not encode
        raise AssertionError("unreachable")

    monkeypatch.setattr(mime, "_build", refuse)
    with pytest.raises(PermanentMailError, match="could not be built") as raised:
        mime.build_mime(Message(to=("a@example.com",), subject="Hi", text="x"), sender="a@example.com")
    assert_unchained(raised.value)


async def test_a_message_ses_cannot_build_keeps_no_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: Any, **kwargs: Any) -> Message:
        raise ValueError("hunter2")

    transport = SesTransport("AKIAEXAMPLE", "secret", "eu-west-1", client=httpx.AsyncClient())
    message = Message(to=("a@example.com",), subject="Hi", text="x")
    monkeypatch.setattr(dataclasses, "replace", refuse)
    with pytest.raises(PermanentMailError, match="could not be built") as raised:
        await transport.send(message, sender="a@example.com")
    assert_unchained(raised.value)
    await transport.close()


async def test_a_failed_aws_credential_lookup_keeps_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken(profile: str | None) -> Any:
        base64.b64decode(NOT_ASCII)  # as a credential_process answer that cannot be parsed would

    monkeypatch.setattr(aws_credentials, "_credentials", broken)
    with pytest.raises(aws_credentials.CredentialsFailed) as raised:
        await aws_credentials.ChainCredentials().current()
    assert_unchained(raised.value)


@pytest.mark.parametrize(("mail", "inputs"), [(True, False), (False, True)])
def test_a_refused_old_app_key_is_not_kept(monkeypatch: pytest.MonkeyPatch, mail: bool, inputs: bool) -> None:
    monkeypatch.setattr(cli, "_stdin_is_terminal", lambda: False)
    monkeypatch.setattr("sys.stdin", io.StringIO("hunter2-" + "x" * 40 + "\udcff\n"))  # an undecodable byte
    with pytest.raises(Exception, match="nothing was changed") as raised:
        cli._old_keys(True, mail=mail, inputs=inputs)  # pyright: ignore[reportPrivateUsage]
    assert_unchained(raised.value)


async def test_a_refused_smtp_login_keeps_no_server_reply(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: Any) -> None:
        raise smtplib.SMTPAuthenticationError(535, b"bad credentials hunter2")

    transport = SmtpTransport(host="mail", username="u", password="hunter2")
    monkeypatch.setattr(transport, "_send", refuse)
    with pytest.raises(PermanentMailError) as raised:
        await transport.send(Message(to=("a@example.com",), subject="Hi", text="x"), sender="a@example.com")
    assert_unchained(raised.value)


@pytest.mark.parametrize(
    ("error", "kind"),
    [
        (smtplib.SMTPRecipientsRefused({"secret-person@example.com": (550, b"no such user secret-person")}), PermanentMailError),
        (smtplib.SMTPRecipientsRefused({"secret-person@example.com": (450, b"greylisted secret-person")}), RetryableMailError),
        (smtplib.SMTPSenderRefused(553, b"secret-person not allowed", "secret-person@example.com"), PermanentMailError),
        (smtplib.SMTPDataError(554, b"rejected for secret-person@example.com"), PermanentMailError),
        (smtplib.SMTPServerDisconnected("lost while sending to secret-person@example.com"), RetryableMailError),
        (OSError("unreachable"), RetryableMailError),
    ],
    ids=["recipients-refused", "recipients-greylisted", "sender-refused", "data-refused", "disconnected", "os-error"],
)
async def test_a_failed_smtp_send_keeps_no_recipient(
    monkeypatch: pytest.MonkeyPatch, error: Exception, kind: type[Exception]
) -> None:
    def fail(*args: Any) -> None:
        raise error

    transport = SmtpTransport(host="mail")
    monkeypatch.setattr(transport, "_send", fail)
    message = Message(to=("secret-person@example.com",), subject="Hi", text="x")
    with pytest.raises(kind) as raised:
        await transport.send(message, sender="app@example.com")
    assert_unchained(raised.value)
    assert "secret-person" not in str(raised.value)


def test_a_parked_mail_that_does_not_open_keeps_no_plaintext(app_key: None, monkeypatch: pytest.MonkeyPatch) -> None:
    def not_json(text: str, **kwargs: Any) -> dict[str, Any]:
        return json.loads("hunter2")  # the error holds the whole decrypted text

    monkeypatch.setattr(sealed, "unseal", not_json)
    envelope = cast(Envelope, SimpleNamespace(inputs={"message": "x"}))
    with pytest.raises(MessageNotOpened) as raised:
        reseal._opened(envelope, ())  # pyright: ignore[reportPrivateUsage]
    assert_unchained(raised.value)


async def test_an_unreachable_redis_keeps_no_url(monkeypatch: pytest.MonkeyPatch) -> None:
    async def refuse() -> None:
        raise ConnectionError("redis://:hunter2@cache")

    monkeypatch.setattr(cli, "_check_queue", refuse)
    with pytest.raises(click.ClickException, match="details withheld") as raised:
        await cli._check_redis()  # pyright: ignore[reportPrivateUsage]
    assert_unchained(raised.value)


def test_a_failed_queue_command_keeps_no_url(monkeypatch: pytest.MonkeyPatch) -> None:
    async def refuse(app: Any, work: Any, *, lasting: bool) -> None:
        raise ConnectionError("redis://:hunter2@cache")

    monkeypatch.setattr(cli, "_closing", refuse)
    with pytest.raises(click.ClickException, match="details withheld") as raised:
        cli._run_queue_command(cast(Any, None), "app:app", cast(Any, None), "Stopped")  # pyright: ignore[reportPrivateUsage]
    assert_unchained(raised.value)


def test_an_old_app_key_that_cannot_be_decoded_is_not_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "_stdin_is_terminal", lambda: False)
    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(b"hunter2-\xff\n"), encoding="utf-8"))
    with pytest.raises(click.ClickException, match="not valid text") as raised:
        cli._old_keys(True, mail=True, inputs=False)  # pyright: ignore[reportPrivateUsage]
    assert_unchained(raised.value)
