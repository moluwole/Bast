"""The SES transport over a recording `httpx.MockTransport`: the transport test suite, the request
shape and its Signature V4, the raw MIME, error-code classification, secret handling, options."""

import asyncio
import base64
import json
import logging
import os
import subprocess
import sys
import time
from datetime import UTC, datetime
from email import message_from_bytes, policy
from email.message import EmailMessage
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal

import httpx
import pytest

from bast.errors import ConfigurationError
from bast.mail.message import Attachment, Message
from bast.mail.sigv4 import sign_request
from bast.mail.testing import TransportContract
from bast.mail.transport import PermanentMailError, RetryableMailError, Sent, Transport, transport_factory
from bast.mail.transports.ses import SesTransport
from tests.mail.http_fakes import Backend, responder, ses_message

KEY = "AKIAEXAMPLEKEYID"
SECRET = "wJalrXUtnFEMI/K7MDENG+bPxRfiCYSESSECRET"
TOKEN = "IQoJb3JpZ2luX2VjSESSIONTOKENVALUE"
OK = {"MessageId": "0000014a-f4d4-4f36-a1ee-0123456789ab-000000"}
NOW = datetime(2026, 12, 4, 10, 30, 15, tzinfo=UTC)
URL = "https://email.eu-west-1.amazonaws.com/v2/email/outbound-emails"
SIMPLE = Message(to=("a@example.com",), subject="Hi", text="x")


def build(client: httpx.AsyncClient, **options: object) -> SesTransport:
    return SesTransport(KEY, SECRET, "eu-west-1", client=client, clock=lambda: NOW, **options)  # type: ignore[arg-type]


class TestSesTransport(TransportContract):
    def setup_method(self) -> None:
        self.backends: dict[int, Backend] = {}

    def _build(self, backend: Backend) -> Transport:
        transport = build(backend.client())
        self.backends[id(transport)] = backend
        return transport

    def make_transport(self) -> Transport:
        return self._build(Backend(OK))

    def make_failing_transport(self, kind: Literal["retryable", "permanent"]) -> Transport:
        return self._build(Backend(OK, fail=kind))

    def delivered(self, transport: Transport) -> list[Message]:
        return [ses_message(r) for r in self.backends[id(transport)].requests]

    def delivered_senders(self, transport: Transport) -> list[str]:
        return [json.loads(r.content)["FromEmailAddress"] for r in self.backends[id(transport)].requests]


async def test_ses_request_shape_and_signature() -> None:
    backend = Backend(OK)
    transport = build(backend.client())
    message = Message(
        to=("a@example.com", "Bea <b@example.com>"), subject="Hi", text="plain", cc=("c@example.com",),
        bcc=("d@example.com",), reply_to=("r@example.com",), tags={"campaign": "welcome"},
    )
    result = await transport.send(message, sender="Shop <shop@example.com>")
    await transport.close()

    assert result == Sent(provider_id="0000014a-f4d4-4f36-a1ee-0123456789ab-000000")
    (request,) = backend.requests
    assert request.method == "POST"
    assert str(request.url) == URL
    assert request.headers["content-type"] == "application/json"
    body = json.loads(request.content)
    assert body["FromEmailAddress"] == "Shop <shop@example.com>"
    assert body["Destination"] == {
        "ToAddresses": ["a@example.com", "b@example.com"],
        "CcAddresses": ["c@example.com"],
        "BccAddresses": ["d@example.com"],
    }
    assert body["ReplyToAddresses"] == ["r@example.com"]
    assert body["EmailTags"] == [{"Name": "campaign", "Value": "welcome"}]
    assert set(body["Content"]) == {"Raw"}

    # The signature is exactly what the documented algorithm gives for the bytes on the wire.
    assert request.headers["x-amz-date"] == "20261204T103015Z"
    expected = sign_request(
        method="POST", url=URL, headers={"Content-Type": "application/json"}, body=request.content,
        key=KEY, secret=SECRET, region="eu-west-1", service="ses", now=NOW,
    )
    assert request.headers["authorization"] == expected["Authorization"]
    assert request.headers["x-amz-content-sha256"] == expected["X-Amz-Content-Sha256"]
    assert "SignedHeaders=content-type;host;x-amz-content-sha256;x-amz-date," in expected["Authorization"]
    assert "x-amz-security-token" not in request.headers


async def test_ses_minimal_request_has_only_the_needed_fields() -> None:
    backend = Backend(OK)
    transport = build(backend.client())
    await transport.send(SIMPLE, sender="n@example.com")
    await transport.close()
    body = json.loads(backend.requests[0].content)
    assert set(body) == {"FromEmailAddress", "Destination", "Content"}
    assert body["Destination"] == {"ToAddresses": ["a@example.com"]}


async def test_ses_session_token_is_sent_and_signed() -> None:
    backend = Backend(OK)
    transport = build(backend.client(), token=TOKEN)
    await transport.send(SIMPLE, sender="n@example.com")
    await transport.close()
    request = backend.requests[0]
    assert request.headers["x-amz-security-token"] == TOKEN
    assert "x-amz-security-token" in request.headers["authorization"]
    assert TOKEN not in repr(transport)


async def test_ses_endpoint_override_is_requested_and_signed_as_requested() -> None:
    backend = Backend(OK)
    transport = build(backend.client(), endpoint="http://localhost:4566/")
    await transport.send(SIMPLE, sender="n@example.com")
    await transport.close()
    request = backend.requests[0]
    assert str(request.url) == "http://localhost:4566/v2/email/outbound-emails"
    expected = sign_request(
        method="POST", url="http://localhost:4566/v2/email/outbound-emails",
        headers={"Content-Type": "application/json"}, body=request.content,
        key=KEY, secret=SECRET, region="eu-west-1", service="ses", now=NOW,
    )
    assert request.headers["authorization"] == expected["Authorization"]
    assert request.headers["host"] == "localhost:4566"


async def test_ses_raw_mime_unicode_and_attachments() -> None:
    backend = Backend(OK)
    transport = build(backend.client())
    message = Message(
        to=("Zoë <zoe@example.com>",), subject="Café ☕ 日本語", text="héllo ☕", html="<p>héllo ☕</p>",
        bcc=("hidden@example.com",),
        attachments=(
            Attachment("résumé.pdf", b"%PDF-1.4", "application/pdf"),
            Attachment("data.bin", bytes(range(256))),
        ),
    )
    await transport.send(message, sender="Shop <shop@example.com>")
    await transport.close()

    body = json.loads(backend.requests[0].content)
    raw = base64.b64decode(body["Content"]["Raw"]["Data"], validate=True)
    assert b"\r\n" in raw and b"\n" not in raw.replace(b"\r\n", b"")  # SMTP-style line ends
    assert b"hidden@example.com" not in raw  # Bcc is never a header
    parsed = message_from_bytes(raw, policy=policy.default)
    assert isinstance(parsed, EmailMessage)
    assert parsed["Subject"] == "Café ☕ 日本語"
    assert parsed["From"] == "Shop <shop@example.com>"
    assert parsed["Date"] is not None and parsed["Message-ID"] is not None
    assert [p.get_content_type() for p in parsed.iter_parts()] == ["multipart/alternative", "application/pdf", "application/octet-stream"]
    pdf, binary = list(parsed.iter_attachments())
    assert (pdf.get_filename(), pdf.get_content()) == ("résumé.pdf", b"%PDF-1.4")
    assert binary.get_content() == bytes(range(256))
    assert body["Destination"]["BccAddresses"] == ["hidden@example.com"]


def _error(status: int, code: str | None, *, header: str | None = None, message: str = "Nope") -> httpx.Response:
    body: dict[str, str] = {"message": message}
    if code is not None:
        body["__type"] = code
    headers = {"x-amzn-ErrorType": header} if header else {}
    return httpx.Response(status, json=body, headers=headers)


@pytest.mark.parametrize(
    ("status", "code", "kind"),
    [
        (400, "MessageRejected", PermanentMailError),
        (400, "MailFromDomainNotVerifiedException", PermanentMailError),
        (400, "AccountSuspendedException", PermanentMailError),
        (400, "SendingPausedException", PermanentMailError),
        (400, "BadRequestException", PermanentMailError),
        (404, "NotFoundException", PermanentMailError),
        (403, "SignatureDoesNotMatch", PermanentMailError),
        (418, None, PermanentMailError),
        (429, "TooManyRequestsException", RetryableMailError),
        (400, "TooManyRequestsException", RetryableMailError),
        (400, "LimitExceededException", RetryableMailError),
        (429, None, RetryableMailError),
        (500, "InternalFailure", RetryableMailError),
        (503, None, RetryableMailError),
    ],
)
async def test_ses_classifies_statuses(status: int, code: str | None, kind: type[Exception]) -> None:
    transport = build(responder(lambda request: _error(status, code)))
    with pytest.raises(kind) as info:
        await transport.send(SIMPLE, sender="n@example.com")
    await transport.close()
    assert isinstance(info.value, PermanentMailError) == (kind is PermanentMailError)
    assert str(status) in str(info.value)
    assert "Nope" in str(info.value)
    if code:
        assert code in str(info.value)


async def test_ses_reads_the_error_code_from_the_header_and_cleans_it() -> None:
    transport = build(responder(lambda request: _error(400, None, header="TooManyRequestsException:http://internal.amazon.com/coral/")))
    with pytest.raises(RetryableMailError) as info:
        await transport.send(SIMPLE, sender="n@example.com")
    await transport.close()
    assert "http://" not in str(info.value)
    assert "TooManyRequestsException" in str(info.value)


async def test_ses_code_with_namespace_prefix_is_classified() -> None:
    transport = build(responder(lambda request: _error(400, "com.amazonaws.sesv2#LimitExceededException")))
    with pytest.raises(RetryableMailError):
        await transport.send(SIMPLE, sender="n@example.com")
    await transport.close()


@pytest.mark.parametrize("error", [httpx.ConnectError("refused"), httpx.ReadTimeout("slow")])
async def test_ses_network_errors_are_retryable(error: Exception) -> None:
    def fail(request: httpx.Request) -> httpx.Response:
        raise error

    transport = build(responder(fail))
    with pytest.raises(RetryableMailError):
        await transport.send(SIMPLE, sender="n@example.com")
    await transport.close()


async def test_ses_never_leaks_secret(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    signatures: list[str] = []

    def echo(request: httpx.Request) -> httpx.Response:
        auth = request.headers["authorization"]
        signature = auth.rsplit("Signature=", 1)[1]
        signatures.append(signature)
        if request.headers.get("x-case") == "boom":
            raise httpx.ConnectError(f"cannot reach, auth was {auth} token {request.headers['x-amz-security-token']}", request=request)
        return _error(403, "SignatureDoesNotMatch", message=f"bad {SECRET} {TOKEN} sig {signature} Authorization: {auth}")

    transport = build(responder(echo), token=TOKEN)
    for text in (repr(transport), str(transport)):
        assert SECRET not in text and TOKEN not in text
    with pytest.raises(PermanentMailError) as rejected:
        await transport.send(SIMPLE, sender="n@example.com")
    for text in (str(rejected.value), repr(rejected.value)):
        assert SECRET not in text and TOKEN not in text and signatures[0] not in text
    await transport.close()

    boom_client = httpx.AsyncClient(transport=httpx.MockTransport(echo), headers={"x-case": "boom"})
    boom = build(boom_client, token=TOKEN)
    with pytest.raises(RetryableMailError) as failed:
        await boom.send(SIMPLE, sender="n@example.com")
    for text in (str(failed.value), repr(failed.value)):
        assert SECRET not in text and TOKEN not in text and signatures[-1] not in text
    assert [failed.value.__cause__, failed.value.__context__] == [None, None]
    await boom.close()
    for secret in (SECRET, TOKEN, *signatures):
        assert secret not in caplog.text


async def test_ses_closes_the_client_and_close_is_idempotent() -> None:
    client = Backend(OK).client()
    transport = build(client)
    await transport.close()
    await transport.close()
    assert client.is_closed


async def test_ses_creates_one_client_lazily_with_the_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    created: list[dict[str, object]] = []
    backend = Backend(OK)

    class Spy(httpx.AsyncClient):
        def __init__(self, **kwargs: object) -> None:
            created.append(kwargs)
            super().__init__(transport=httpx.MockTransport(backend))

    monkeypatch.setattr(httpx, "AsyncClient", Spy)
    transport = SesTransport(KEY, SECRET, "eu-west-1", timeout=7.5)
    assert created == []
    await transport.send(SIMPLE, sender="n@example.com")
    await transport.send(SIMPLE, sender="n@example.com")
    await transport.close()
    assert len(created) == 1 and created[0]["timeout"] == 7.5
    assert backend.requests[0].headers["x-amz-date"] != ""


def test_ses_factory_builds_a_transport_from_options() -> None:
    transport = transport_factory("ses")(
        {"key": KEY, "secret": SECRET, "region": "us-east-1", "token": TOKEN, "endpoint": "https://x.test", "timeout": "5"}
    )
    assert isinstance(transport, SesTransport)
    assert SECRET not in repr(transport) and TOKEN not in repr(transport)


@pytest.mark.parametrize("missing", ["key", "secret", "region"])
def test_ses_factory_names_the_missing_option(missing: str) -> None:
    options = {"key": KEY, "secret": SECRET, "region": "us-east-1"}
    del options[missing]
    with pytest.raises(ConfigurationError, match=f"'{missing}'"):
        transport_factory("ses")(options)


@pytest.mark.parametrize("region", ["evil.com/x", "us east", "a@b", "UPPER", ""])
def test_ses_refuses_a_region_that_is_not_a_region(region: str) -> None:
    with pytest.raises(ConfigurationError, match="region"):
        transport_factory("ses")({"key": KEY, "secret": SECRET, "region": region})


def test_ses_factory_refuses_a_bad_timeout() -> None:
    with pytest.raises(ConfigurationError, match="timeout"):
        transport_factory("ses")({"key": KEY, "secret": SECRET, "region": "us-east-1", "timeout": "soon"})


def test_missing_httpx_names_extra(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "httpx", None)
    with pytest.raises(ConfigurationError) as info:
        transport_factory("ses")({"key": KEY, "secret": SECRET, "region": "us-east-1"})
    assert str(info.value) == "the ses transport needs bast[ses]: pip install 'bast[ses]'"


async def test_ses_from_address_is_7bit_ascii_with_an_encoded_display_name() -> None:
    from email.utils import parseaddr

    backend = Backend(OK)
    transport = build(backend.client())
    await transport.send(SIMPLE, sender="Café ☕ <s@example.com>")
    await transport.close()
    sent = json.loads(backend.requests[0].content)["FromEmailAddress"]
    assert sent.isascii()
    assert "=?utf-8?" in sent.lower()
    from email.header import decode_header, make_header

    name, address = parseaddr(sent)
    assert str(make_header(decode_header(name))) == "Café ☕"
    assert address == "s@example.com"


async def test_ses_from_address_without_a_name_is_the_bare_address() -> None:
    backend = Backend(OK)
    transport = build(backend.client())
    await transport.send(SIMPLE, sender="s@example.com")
    await transport.close()
    assert json.loads(backend.requests[0].content)["FromEmailAddress"] == "s@example.com"


async def test_ses_domains_are_idna_encoded_in_the_from_and_every_destination_address() -> None:
    backend = Backend(OK)
    transport = build(backend.client())
    message = Message(
        to=("Zoë <user@bücher.de>",), cc=("c@bücher.de",), bcc=("b@bücher.de",),
        reply_to=("r@bücher.de",), subject="Hi", text="x",
    )
    await transport.send(message, sender="Shop <shop@bücher.de>")
    await transport.close()
    body = json.loads(backend.requests[0].content)
    assert body["FromEmailAddress"] == "Shop <shop@xn--bcher-kva.de>"
    assert body["Destination"] == {
        "ToAddresses": ["user@xn--bcher-kva.de"],
        "CcAddresses": ["c@xn--bcher-kva.de"],
        "BccAddresses": ["b@xn--bcher-kva.de"],
    }
    assert body["ReplyToAddresses"] == ["r@xn--bcher-kva.de"]
    assert body["FromEmailAddress"].isascii()


async def test_ses_drops_tags_it_cannot_carry_and_sends_the_rest(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="bast.mail")
    backend = Backend(OK)
    transport = build(backend.client())
    message = Message(to=("a@example.com",), subject="Hi", text="x", tags={"order id": "a/b", "tier": "pro_plan-1", "é": "v"})
    result = await transport.send(message, sender="n@example.com")
    await transport.close()
    assert isinstance(result, Sent)
    assert json.loads(backend.requests[0].content)["EmailTags"] == [{"Name": "tier", "Value": "pro_plan-1"}]
    assert "order id" in caplog.text and "a/b" not in caplog.text


async def test_ses_sends_no_email_tags_when_none_are_valid() -> None:
    backend = Backend(OK)
    transport = build(backend.client())
    await transport.send(Message(to=("a@example.com",), subject="Hi", text="x", tags={"bad tag": "v"}), sender="n@example.com")
    await transport.close()
    assert "EmailTags" not in json.loads(backend.requests[0].content)


# --- credentials from AWS's standard chain -------------------------------------------------------

CHAIN_KEY = "AKIACHAINKEYID0000"
CHAIN_SECRET = "chainSECRETvalue/abcdefghijklmnopqrstu"
CHAIN_TOKEN = "CHAINSESSIONTOKENvalue0123456789"


@pytest.fixture
def aws_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """No real AWS: no ambient credentials or profile, no instance-metadata lookup, empty temp files."""
    for name in list(os.environ):
        if name.startswith(("AWS_", "SES_")):
            monkeypatch.delenv(name)
    config, credentials = tmp_path / "config", tmp_path / "credentials"
    config.write_text("")
    credentials.write_text("")
    monkeypatch.setenv("AWS_CONFIG_FILE", str(config))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(credentials))
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    return tmp_path


def _credential(request: httpx.Request) -> str:
    """The access key id the request was signed with."""
    return request.headers["authorization"].split("Credential=", 1)[1].split("/", 1)[0]


def chain(client: httpx.AsyncClient, **options: object) -> SesTransport:
    return SesTransport(None, None, "eu-west-1", client=client, clock=lambda: NOW, **options)  # type: ignore[arg-type]


async def test_ses_static_keys_still_work(aws_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", CHAIN_KEY)
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", CHAIN_SECRET)
    backend = Backend(OK)
    transport = build(backend.client())
    await transport.send(SIMPLE, sender="n@example.com")
    await transport.close()
    assert _credential(backend.requests[0]) == KEY  # explicit keys win over the ambient chain


async def test_ses_default_chain_from_environment(aws_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", CHAIN_KEY)
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", CHAIN_SECRET)
    backend = Backend(OK)
    transport = chain(backend.client())
    await transport.send(SIMPLE, sender="n@example.com")
    await transport.close()
    request = backend.requests[0]
    assert _credential(request) == CHAIN_KEY
    assert "x-amz-security-token" not in request.headers
    expected = sign_request(
        method="POST", url=URL, headers={"Content-Type": "application/json"}, body=request.content,
        key=CHAIN_KEY, secret=CHAIN_SECRET, region="eu-west-1", service="ses", now=NOW,
    )
    assert request.headers["authorization"] == expected["Authorization"]


async def test_ses_profile_from_aws_config_file(aws_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (aws_env / "credentials").write_text(
        f"[mailer]\naws_access_key_id = {CHAIN_KEY}\naws_secret_access_key = {CHAIN_SECRET}\n"
        "[default]\naws_access_key_id = AKIADEFAULTPROFILE00\naws_secret_access_key = defaultsecret\n"
    )
    backend = Backend(OK)
    transport = chain(backend.client(), profile="mailer")
    await transport.send(SIMPLE, sender="n@example.com")
    await transport.close()
    assert _credential(backend.requests[0]) == CHAIN_KEY


async def test_ses_session_token_signed(aws_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", CHAIN_KEY)
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", CHAIN_SECRET)
    monkeypatch.setenv("AWS_SESSION_TOKEN", CHAIN_TOKEN)
    backend = Backend(OK)
    transport = chain(backend.client())
    await transport.send(SIMPLE, sender="n@example.com")
    await transport.close()
    request = backend.requests[0]
    assert request.headers["x-amz-security-token"] == CHAIN_TOKEN
    assert "x-amz-security-token" in request.headers["authorization"]


class FakeCredentials:
    """What aiobotocore's refreshable credentials look like to the transport: a fresh frozen triple
    each time it is asked, as when the provider re-reads near expiry."""

    def __init__(self) -> None:
        self.calls = 0

    async def get_frozen_credentials(self) -> SimpleNamespace:
        self.calls += 1
        return SimpleNamespace(
            access_key=f"AKIAROTATED{self.calls:07d}", secret_key=f"{CHAIN_SECRET}-{self.calls}", token=f"{CHAIN_TOKEN}-{self.calls}"
        )


def fake_session(monkeypatch: pytest.MonkeyPatch, credentials: object, *, seen: list[str | None] | None = None,
                 delay: float = 0.0) -> None:
    class FakeSession:
        def __init__(self, profile: str | None = None) -> None:
            if seen is not None:
                seen.append(profile)

        async def get_credentials(self) -> object:
            if delay:
                await asyncio.sleep(delay)
            return credentials

    import aiobotocore.session

    monkeypatch.setattr(aiobotocore.session, "get_session", lambda: FakeSession())


async def test_ses_refreshes_expiring_credentials(aws_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    credentials = FakeCredentials()
    fake_session(monkeypatch, credentials)
    backend = Backend(OK)
    transport = chain(backend.client())
    await transport.send(SIMPLE, sender="n@example.com")
    await transport.send(SIMPLE, sender="n@example.com")
    await transport.close()
    first, second = backend.requests
    assert _credential(first) == "AKIAROTATED0000001" and _credential(second) == "AKIAROTATED0000002"
    assert first.headers["x-amz-security-token"] == f"{CHAIN_TOKEN}-1"
    assert second.headers["x-amz-security-token"] == f"{CHAIN_TOKEN}-2"


async def test_ses_chain_credentials_never_leak(aws_env: Path, monkeypatch: pytest.MonkeyPatch,
                                                caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", CHAIN_KEY)
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", CHAIN_SECRET)
    monkeypatch.setenv("AWS_SESSION_TOKEN", CHAIN_TOKEN)

    def reject(request: httpx.Request) -> httpx.Response:
        return _error(403, "SignatureDoesNotMatch", message=f"bad {CHAIN_SECRET} {CHAIN_TOKEN}")

    transport = chain(responder(reject))
    with pytest.raises(PermanentMailError) as rejected:
        await transport.send(SIMPLE, sender="n@example.com")
    for text in (repr(transport), str(transport), str(rejected.value), repr(rejected.value)):
        assert CHAIN_SECRET not in text and CHAIN_TOKEN not in text
    await transport.close()
    assert CHAIN_SECRET not in caplog.text and CHAIN_TOKEN not in caplog.text


def test_ses_no_credentials_named_at_startup(aws_env: Path) -> None:
    with pytest.raises(ConfigurationError) as info:
        transport_factory("ses")({"region": "eu-west-1"})
    text = str(info.value)
    assert "SES_KEY" in text and "SES_SECRET" in text and "profile" in text and "role" in text


def test_ses_unknown_profile_is_named_at_startup(aws_env: Path) -> None:
    with pytest.raises(ConfigurationError, match="'ghost'"):
        transport_factory("ses")({"region": "eu-west-1", "profile": "ghost"})


@pytest.mark.parametrize("given", ["key", "secret"])
def test_ses_one_static_half_is_refused_at_startup(aws_env: Path, given: str) -> None:
    other = "secret" if given == "key" else "key"
    with pytest.raises(ConfigurationError, match=f"'{other}'"):
        transport_factory("ses")({given: "x", "region": "eu-west-1"})


def test_ses_startup_with_chain_credentials_builds_a_transport(aws_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", CHAIN_KEY)
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", CHAIN_SECRET)
    transport = transport_factory("ses")({"region": "eu-west-1"})
    assert isinstance(transport, SesTransport)
    assert CHAIN_SECRET not in repr(transport) and CHAIN_KEY not in repr(transport)


async def test_ses_startup_check_works_inside_a_running_loop(aws_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", CHAIN_KEY)
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", CHAIN_SECRET)
    assert isinstance(transport_factory("ses")({"region": "eu-west-1"}), SesTransport)


def test_ses_startup_resolution_is_bounded(aws_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from bast.mail.transports import aws_credentials

    fake_session(monkeypatch, FakeCredentials(), delay=30)
    monkeypatch.setattr(aws_credentials, "STARTUP_TIMEOUT", 0.2)
    started = time.monotonic()
    with pytest.raises(ConfigurationError, match="did not finish"):
        transport_factory("ses")({"region": "eu-west-1"})
    assert time.monotonic() - started < 5


def test_ses_profile_reaches_the_resolver(aws_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str | None] = []
    fake_session(monkeypatch, FakeCredentials(), seen=seen)
    monkeypatch.setattr("aiobotocore.session.get_session", lambda: _ProfileSession(seen))
    transport_factory("ses")({"region": "eu-west-1", "profile": "mailer"})
    assert seen and set(seen) == {"mailer"}


class _ProfileSession:
    def __init__(self, seen: list[str | None]) -> None:
        self._seen = seen

    def set_config_variable(self, name: str, value: str | None) -> None:
        assert name == "profile"
        self._seen.append(value)

    async def get_credentials(self) -> object:
        return FakeCredentials()


def test_missing_aiobotocore_names_extra_only_when_the_chain_is_needed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "aiobotocore", None)
    monkeypatch.setitem(sys.modules, "aiobotocore.session", None)
    assert isinstance(transport_factory("ses")({"key": KEY, "secret": SECRET, "region": "eu-west-1"}), SesTransport)
    with pytest.raises(ConfigurationError) as info:
        transport_factory("ses")({"region": "eu-west-1"})
    assert "bast[ses]" in str(info.value) and "aiobotocore" in str(info.value)


def test_importing_bast_mail_does_not_import_aiobotocore() -> None:
    code = "import sys, bast.mail, bast.mail.transports.ses, bast.mail.mailers; assert 'aiobotocore' not in sys.modules"
    subprocess.run([sys.executable, "-c", code], check=True)


# --- fix round 1 ---------------------------------------------------------------------------------


async def test_ses_nothing_found_at_send_time_is_retryable(aws_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_session(monkeypatch, None)  # a metadata hiccup: the chain finds nothing this time
    backend = Backend(OK)
    transport = chain(backend.client())
    with pytest.raises(RetryableMailError):
        await transport.send(SIMPLE, sender="n@example.com")
    assert backend.requests == []
    await transport.close()


def test_ses_startup_gives_up_at_the_timeout_even_when_a_thread_is_stuck(aws_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from bast.mail.transports import aws_credentials

    class Stuck:
        async def get_frozen_credentials(self) -> object:
            await asyncio.to_thread(time.sleep, 4)  # like a threaded DNS lookup
            return SimpleNamespace(access_key="a", secret_key="b", token=None)

    fake_session(monkeypatch, Stuck())
    monkeypatch.setattr(aws_credentials, "STARTUP_TIMEOUT", 0.3)
    started = time.monotonic()
    with pytest.raises(ConfigurationError, match="did not finish"):
        transport_factory("ses")({"region": "eu-west-1"})
    assert time.monotonic() - started < 1.5


async def test_ses_send_time_credential_refresh_is_bounded(aws_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class Slow:
        async def get_frozen_credentials(self) -> object:
            await asyncio.sleep(30)

    fake_session(monkeypatch, Slow())
    transport = chain(Backend(OK).client(), timeout=0.2)
    started = time.monotonic()
    with pytest.raises(RetryableMailError):
        await transport.send(SIMPLE, sender="n@example.com")
    assert time.monotonic() - started < 2
    await transport.close()


async def test_ses_known_secrets_keep_only_the_current_and_previous(aws_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    credentials = FakeCredentials()
    fake_session(monkeypatch, credentials)
    transport = chain(Backend(OK).client())
    shared = transport._known_secrets  # type: ignore[reportPrivateUsage]
    for _ in range(5):
        await transport.send(SIMPLE, sender="n@example.com")
    assert transport._known_secrets is shared  # type: ignore[reportPrivateUsage]  # the HttpSession's list, replaced in place
    assert len(shared) <= 4
    assert f"{CHAIN_SECRET}-5" in shared and f"{CHAIN_TOKEN}-5" in shared
    assert f"{CHAIN_SECRET}-4" in shared and f"{CHAIN_SECRET}-1" not in shared
    await transport.close()


def test_ses_profile_with_static_keys_is_refused() -> None:
    with pytest.raises(ConfigurationError, match=r"profile.*key"):
        SesTransport(KEY, SECRET, "eu-west-1", profile="mailer")
    with pytest.raises(ConfigurationError, match=r"profile.*key"):
        transport_factory("ses")({"key": KEY, "secret": SECRET, "region": "eu-west-1", "profile": "mailer"})


async def test_ses_attachment_keeps_its_content_type_parameters() -> None:
    backend = Backend(OK)
    transport = build(backend.client())
    message = Message(
        to=("a@example.com",), subject="Hi", text="x",
        attachments=(Attachment("notes.txt", b"hi", "text/plain;\tcharset=iso-8859-1;"),),
    )
    await transport.send(message, sender="shop@example.com")
    await transport.close()
    raw = base64.b64decode(json.loads(backend.requests[0].content)["Content"]["Raw"]["Data"], validate=True)
    parsed = message_from_bytes(raw, policy=policy.default)
    assert isinstance(parsed, EmailMessage)
    [attachment] = list(parsed.iter_attachments())
    assert (attachment.get_content_type(), attachment.get_param("charset")) == ("text/plain", "iso-8859-1")


def test_serialize_turns_a_header_the_email_package_refuses_into_a_permanent_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from email.errors import MessageError  # HeaderWriteError (3.12.5+) is one; 3.12.3 has no such class
    from email.message import EmailMessage as Mime

    from bast.mail.mime import serialize

    def refuse(*args: Any, **kwargs: Any) -> bytes:
        raise MessageError("folded header contains newline")

    monkeypatch.setattr(Mime, "as_bytes", refuse)
    with pytest.raises(PermanentMailError, match="refuses") as info:
        serialize(Mime())
    assert info.value.__context__ is None and info.value.__cause__ is None
