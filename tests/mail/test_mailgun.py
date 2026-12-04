"""The Mailgun transport over a recording `httpx.MockTransport`: the transport test suite, the
request shape, status classification, secret handling and the optional-dependency message."""

import base64
import logging
import subprocess
import sys
from typing import Literal

import httpx
import pytest

from bast.errors import ConfigurationError
from bast.mail.message import Attachment, Message
from bast.mail.testing import TransportContract
from bast.mail.transport import PermanentMailError, RetryableMailError, Sent, Transport, transport_factory
from bast.mail.transports.mailgun import MailgunTransport
from tests.mail.http_fakes import Backend, mailgun_fields, mailgun_message, parse_multipart, responder

SECRET = "key-SECRET-0123456789"
OK = {"id": "<20260101.1@mg.example.com>", "message": "Queued. Thank you."}


class TestMailgunTransport(TransportContract):
    def setup_method(self) -> None:
        self.backends: dict[int, Backend] = {}

    def _build(self, backend: Backend) -> Transport:
        transport = MailgunTransport("mg.example.com", SECRET, client=backend.client())
        self.backends[id(transport)] = backend
        return transport

    def make_transport(self) -> Transport:
        return self._build(Backend(OK))

    def make_failing_transport(self, kind: Literal["retryable", "permanent"]) -> Transport:
        return self._build(Backend(OK, fail=kind))

    def delivered(self, transport: Transport) -> list[Message]:
        return [mailgun_message(r) for r in self.backends[id(transport)].requests]

    def delivered_senders(self, transport: Transport) -> list[str]:
        return [mailgun_fields(r)["from"][0] for r in self.backends[id(transport)].requests]


async def test_mailgun_request_shape() -> None:
    backend = Backend(OK)
    transport = MailgunTransport("mg.example.com", SECRET, client=backend.client())
    message = Message(
        to=("a@example.com", "b@example.com"),
        subject="Hi",
        text="plain",
        html="<p>rich</p>",
        cc=("c@example.com",),
        bcc=("d@example.com",),
        reply_to=("r1@example.com", "r2@example.com"),
        attachments=(Attachment("a.pdf", b"%PDF", "application/pdf"),),
        headers={"X-Trace": "abc"},
        tags={"campaign": "welcome"},
    )
    result = await transport.send(message, sender="Shop <shop@example.com>")
    await transport.close()

    assert result == Sent(provider_id="<20260101.1@mg.example.com>")
    (request,) = backend.requests
    assert request.method == "POST"
    assert str(request.url) == "https://api.mailgun.net/v3/mg.example.com/messages"
    assert request.headers["authorization"] == "Basic " + base64.b64encode(f"api:{SECRET}".encode()).decode()
    assert request.headers["content-type"].startswith("multipart/form-data")
    assert mailgun_fields(request) == {
        "from": ["Shop <shop@example.com>"],
        "to": ["a@example.com", "b@example.com"],
        "cc": ["c@example.com"],
        "bcc": ["d@example.com"],
        "h:Reply-To": ["r1@example.com, r2@example.com"],
        "subject": ["Hi"],
        "text": ["plain"],
        "html": ["<p>rich</p>"],
        "h:X-Trace": ["abc"],
        "v:campaign": ["welcome"],
    }
    files = [p for p in parse_multipart(request) if p[1] is not None]
    assert files == [("attachment", "a.pdf", "application/pdf", b"%PDF")]


async def test_mailgun_endpoint_and_domain_are_used_in_the_url() -> None:
    backend = Backend(OK)
    transport = MailgunTransport("mg.example.eu", SECRET, endpoint="https://api.eu.mailgun.net/", client=backend.client())
    await transport.send(Message(to=("a@example.com",), subject="Hi", text="x"), sender="n@example.com")
    await transport.close()
    assert str(backend.requests[0].url) == "https://api.eu.mailgun.net/v3/mg.example.eu/messages"


@pytest.mark.parametrize(
    ("status", "kind"),
    [(401, PermanentMailError), (403, PermanentMailError), (422, PermanentMailError),
     (429, RetryableMailError), (500, RetryableMailError), (503, RetryableMailError)],
)
async def test_mailgun_classifies_statuses(status: int, kind: type[Exception]) -> None:
    client = responder(lambda request: httpx.Response(status, json={"message": "Forbidden"}))
    transport = MailgunTransport("mg.example.com", SECRET, client=client)
    with pytest.raises(kind) as info:
        await transport.send(Message(to=("a@example.com",), subject="Hi", text="x"), sender="n@example.com")
    await transport.close()
    assert isinstance(info.value, PermanentMailError) == (kind is PermanentMailError)
    assert str(status) in str(info.value)
    assert "Forbidden" in str(info.value)


@pytest.mark.parametrize("error", [httpx.ConnectError("refused"), httpx.ReadTimeout("slow")])
async def test_mailgun_network_errors_are_retryable(error: Exception) -> None:
    def fail(request: httpx.Request) -> httpx.Response:
        raise error

    transport = MailgunTransport("mg.example.com", SECRET, client=responder(fail))
    with pytest.raises(RetryableMailError):
        await transport.send(Message(to=("a@example.com",), subject="Hi", text="x"), sender="n@example.com")
    await transport.close()


async def test_mailgun_never_leaks_key(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)

    def echo(request: httpx.Request) -> httpx.Response:
        if request.headers.get("x-case") == "boom":
            raise httpx.ConnectError(f"cannot reach, auth was {request.headers['authorization']}", request=request)
        return httpx.Response(401, json={"message": f"Invalid key {SECRET}"})

    transport = MailgunTransport("mg.example.com", SECRET, client=responder(echo))
    assert SECRET not in repr(transport)
    assert SECRET not in str(transport)
    message = Message(to=("a@example.com",), subject="Hi", text="x")
    with pytest.raises(PermanentMailError) as rejected:
        await transport.send(message, sender="n@example.com")
    assert SECRET not in str(rejected.value)
    assert SECRET not in repr(rejected.value)
    await transport.close()

    boom_client = httpx.AsyncClient(transport=httpx.MockTransport(echo), headers={"x-case": "boom"})
    boom = MailgunTransport("mg.example.com", SECRET, client=boom_client)
    with pytest.raises(RetryableMailError) as failed:
        await boom.send(message, sender="n@example.com")
    assert SECRET not in str(failed.value)
    assert [failed.value.__cause__, failed.value.__context__] == [None, None]  # httpx errors hold the request
    await boom.close()
    assert SECRET not in caplog.text


async def test_mailgun_closes_the_client_and_close_is_idempotent() -> None:
    client = Backend(OK).client()
    transport = MailgunTransport("mg.example.com", SECRET, client=client)
    await transport.close()
    await transport.close()
    assert client.is_closed


async def test_mailgun_creates_one_client_lazily_with_the_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    created: list[dict[str, object]] = []
    backend = Backend(OK)

    class Spy(httpx.AsyncClient):
        def __init__(self, **kwargs: object) -> None:
            created.append(kwargs)
            super().__init__(transport=httpx.MockTransport(backend))

    monkeypatch.setattr(httpx, "AsyncClient", Spy)
    transport = MailgunTransport("mg.example.com", SECRET, timeout=7.5)
    assert created == []
    message = Message(to=("a@example.com",), subject="Hi", text="x")
    await transport.send(message, sender="n@example.com")
    await transport.send(message, sender="n@example.com")
    await transport.close()
    assert len(created) == 1
    assert created[0]["timeout"] == 7.5


def test_mailgun_factory_builds_a_transport_from_options() -> None:
    transport = transport_factory("mailgun")({"domain": "mg.example.com", "secret": SECRET, "endpoint": "https://x.test"})
    assert isinstance(transport, MailgunTransport)
    assert SECRET not in repr(transport)


@pytest.mark.parametrize("config", [{"secret": SECRET}, {"domain": "mg.example.com"}])
def test_mailgun_factory_names_the_missing_option(config: dict[str, str]) -> None:
    with pytest.raises(ConfigurationError, match="mailgun"):
        transport_factory("mailgun")(config)


def test_missing_httpx_names_extra(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "httpx", None)
    with pytest.raises(ConfigurationError) as info:
        transport_factory("mailgun")({"domain": "mg.example.com", "secret": SECRET})
    assert str(info.value) == "the mailgun transport needs bast[mailgun]: pip install 'bast[mailgun]'"


def test_importing_the_mail_package_does_not_import_httpx() -> None:
    code = "import sys, bast.mail, bast.mail.transport; sys.exit('httpx' in sys.modules)"
    assert subprocess.run([sys.executable, "-c", code]).returncode == 0


@pytest.mark.parametrize(
    ("error", "kind"),
    [(httpx.DecodingError, RetryableMailError), (httpx.TooManyRedirects, PermanentMailError),
     (httpx.UnsupportedProtocol, PermanentMailError)],
)
async def test_mailgun_other_request_errors_are_classified_without_chaining(error: type[httpx.RequestError], kind: type[Exception]) -> None:
    def fail(request: httpx.Request) -> httpx.Response:
        raise error(f"failed, auth was {request.headers['authorization']}", request=request)

    transport = MailgunTransport("mg.example.com", SECRET, client=responder(fail))
    with pytest.raises(kind) as info:
        await transport.send(Message(to=("a@example.com",), subject="Hi", text="x"), sender="n@example.com")
    await transport.close()
    assert isinstance(info.value, PermanentMailError) == (kind is PermanentMailError)
    assert SECRET not in str(info.value)
    assert [info.value.__cause__, info.value.__context__] == [None, None]
