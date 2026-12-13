"""The Resend transport over a recording `httpx.MockTransport`: the transport test suite, the
request shape, tag rules, status classification, secret handling and the optional-dependency message."""

import json
import logging
import sys
from typing import Literal

import httpx
import pytest

from bast.errors import ConfigurationError
from bast.mail.message import Attachment, Message
from bast.mail.testing import TransportContract
from bast.mail.transport import (
    PermanentMailError,
    RetryableMailError,
    Sent,
    Transport,
    idempotency_key,
    transport_factory,
    using_idempotency_key,
)
from bast.mail.transports.resend import ResendTransport
from tests.mail.http_fakes import Backend, resend_message, responder

KEY = "re_SECRET_0123456789"
OK = {"id": "49a3999c-0ce1-4ea6-ab68-afcd6dc2e794"}


class TestResendTransport(TransportContract):
    def setup_method(self) -> None:
        self.backends: dict[int, Backend] = {}

    def _build(self, backend: Backend) -> Transport:
        transport = ResendTransport(KEY, client=backend.client())
        self.backends[id(transport)] = backend
        return transport

    def make_transport(self) -> Transport:
        return self._build(Backend(OK))

    def make_failing_transport(self, kind: Literal["retryable", "permanent"]) -> Transport:
        return self._build(Backend(OK, fail=kind))

    def delivered(self, transport: Transport) -> list[Message]:
        return [resend_message(r) for r in self.backends[id(transport)].requests]

    def delivered_senders(self, transport: Transport) -> list[str]:
        return [json.loads(r.content)["from"] for r in self.backends[id(transport)].requests]


async def test_resend_request_shape() -> None:
    backend = Backend(OK)
    transport = ResendTransport(KEY, client=backend.client())
    message = Message(
        to=("a@example.com", "b@example.com"),
        subject="Hi",
        text="plain",
        html="<p>rich</p>",
        cc=("c@example.com",),
        bcc=("d@example.com",),
        reply_to=("r@example.com",),
        attachments=(Attachment("a.pdf", b"%PDF", "application/pdf"),),
        headers={"X-Trace": "abc"},
        tags={"campaign": "welcome-1", "tier": "pro_plan"},
    )
    result = await transport.send(message, sender="Shop <shop@example.com>")
    await transport.close()

    assert result == Sent(provider_id="49a3999c-0ce1-4ea6-ab68-afcd6dc2e794")
    (request,) = backend.requests
    assert request.method == "POST"
    assert str(request.url) == "https://api.resend.com/emails"
    assert request.headers["authorization"] == f"Bearer {KEY}"
    assert request.headers["content-type"] == "application/json"
    assert json.loads(request.content) == {
        "from": "Shop <shop@example.com>",
        "to": ["a@example.com", "b@example.com"],
        "cc": ["c@example.com"],
        "bcc": ["d@example.com"],
        "reply_to": ["r@example.com"],
        "subject": "Hi",
        "text": "plain",
        "html": "<p>rich</p>",
        "headers": {"X-Trace": "abc"},
        "attachments": [{"filename": "a.pdf", "content": "JVBERg==", "content_type": "application/pdf"}],
        "tags": [{"name": "campaign", "value": "welcome-1"}, {"name": "tier", "value": "pro_plan"}],
    }


async def test_resend_minimal_request_has_only_the_needed_fields() -> None:
    backend = Backend(OK)
    transport = ResendTransport(KEY, endpoint="https://resend.test/", client=backend.client())
    await transport.send(Message(to=("a@example.com",), subject="Hi", text="x"), sender="n@example.com")
    await transport.close()
    assert str(backend.requests[0].url) == "https://resend.test/emails"
    assert json.loads(backend.requests[0].content) == {
        "from": "n@example.com", "to": ["a@example.com"], "subject": "Hi", "text": "x",
    }


@pytest.mark.parametrize("tags", [{"bad tag": "v"}, {"k": "has space"}, {"café": "v"}, {"k": "é"}, {"k": ""}, {"": "v"}, {"a.b": "v"}])
async def test_resend_sends_without_tags_it_cannot_carry(tags: dict[str, str]) -> None:
    backend = Backend(OK)
    transport = ResendTransport(KEY, client=backend.client())
    result = await transport.send(Message(to=("a@example.com",), subject="Hi", text="x", tags=tags), sender="n@example.com")
    await transport.close()
    assert isinstance(result, Sent)
    assert "tags" not in json.loads(backend.requests[0].content)


async def test_resend_drops_tags_it_cannot_carry_and_sends_the_rest(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="bast.mail")
    backend = Backend(OK)
    transport = ResendTransport(KEY, client=backend.client())
    message = Message(to=("a@example.com",), subject="Hi", text="x", tags={"order id": "a/b", "tier": "pro_plan-1", "é": "v"})
    await transport.send(message, sender="n@example.com")
    await transport.close()
    assert json.loads(backend.requests[0].content)["tags"] == [{"name": "tier", "value": "pro_plan-1"}]
    assert "order id" in caplog.text and "a/b" not in caplog.text


@pytest.mark.parametrize(
    ("status", "kind"),
    [(401, PermanentMailError), (403, PermanentMailError), (422, PermanentMailError),
     (429, RetryableMailError), (500, RetryableMailError), (503, RetryableMailError)],
)
async def test_resend_classifies_statuses(status: int, kind: type[Exception]) -> None:
    client = responder(lambda request: httpx.Response(status, json={"name": "validation_error", "message": "Nope"}))
    transport = ResendTransport(KEY, client=client)
    with pytest.raises(kind) as info:
        await transport.send(Message(to=("a@example.com",), subject="Hi", text="x"), sender="n@example.com")
    await transport.close()
    assert isinstance(info.value, PermanentMailError) == (kind is PermanentMailError)
    assert str(status) in str(info.value)
    assert "Nope" in str(info.value)


@pytest.mark.parametrize("error", [httpx.ConnectError("refused"), httpx.ReadTimeout("slow")])
async def test_resend_network_errors_are_retryable(error: Exception) -> None:
    def fail(request: httpx.Request) -> httpx.Response:
        raise error

    transport = ResendTransport(KEY, client=responder(fail))
    with pytest.raises(RetryableMailError):
        await transport.send(Message(to=("a@example.com",), subject="Hi", text="x"), sender="n@example.com")
    await transport.close()


async def test_resend_never_leaks_key(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)

    def echo(request: httpx.Request) -> httpx.Response:
        if request.headers.get("x-case") == "boom":
            raise httpx.ConnectError(f"cannot reach, auth was {request.headers['authorization']}", request=request)
        return httpx.Response(401, json={"message": f"Invalid key {KEY}"})

    message = Message(to=("a@example.com",), subject="Hi", text="x")
    transport = ResendTransport(KEY, client=responder(echo))
    assert KEY not in repr(transport)
    assert KEY not in str(transport)
    with pytest.raises(PermanentMailError) as rejected:
        await transport.send(message, sender="n@example.com")
    assert KEY not in str(rejected.value)
    assert KEY not in repr(rejected.value)
    await transport.close()

    boom = ResendTransport(KEY, client=httpx.AsyncClient(transport=httpx.MockTransport(echo), headers={"x-case": "boom"}))
    with pytest.raises(RetryableMailError) as failed:
        await boom.send(message, sender="n@example.com")
    assert KEY not in str(failed.value)
    assert [failed.value.__cause__, failed.value.__context__] == [None, None]
    await boom.close()
    assert KEY not in caplog.text


async def test_resend_closes_the_client_and_close_is_idempotent() -> None:
    client = Backend(OK).client()
    transport = ResendTransport(KEY, client=client)
    await transport.close()
    await transport.close()
    assert client.is_closed


async def test_resend_creates_one_client_lazily_with_the_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    created: list[dict[str, object]] = []
    backend = Backend(OK)

    class Spy(httpx.AsyncClient):
        def __init__(self, **kwargs: object) -> None:
            created.append(kwargs)
            super().__init__(transport=httpx.MockTransport(backend))

    monkeypatch.setattr(httpx, "AsyncClient", Spy)
    transport = ResendTransport(KEY, timeout=7.5)
    assert created == []
    message = Message(to=("a@example.com",), subject="Hi", text="x")
    await transport.send(message, sender="n@example.com")
    await transport.send(message, sender="n@example.com")
    await transport.close()
    assert len(created) == 1
    assert created[0]["timeout"] == 7.5


def test_resend_factory_builds_a_transport_from_options() -> None:
    transport = transport_factory("resend")({"key": KEY, "endpoint": "https://x.test"})
    assert isinstance(transport, ResendTransport)
    assert KEY not in repr(transport)


def test_resend_factory_names_the_missing_option() -> None:
    with pytest.raises(ConfigurationError, match="resend"):
        transport_factory("resend")({})


def test_missing_httpx_names_extra(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "httpx", None)
    with pytest.raises(ConfigurationError) as info:
        transport_factory("resend")({"key": KEY})
    assert str(info.value) == "the resend transport needs bast[resend]: pip install 'bast[resend]'"


@pytest.mark.parametrize(
    ("error", "kind"),
    [(httpx.DecodingError, RetryableMailError), (httpx.TooManyRedirects, PermanentMailError),
     (httpx.UnsupportedProtocol, PermanentMailError)],
)
async def test_resend_other_request_errors_are_classified_without_chaining(error: type[httpx.RequestError], kind: type[Exception]) -> None:
    def fail(request: httpx.Request) -> httpx.Response:
        raise error(f"failed, auth was {request.headers['authorization']}", request=request)

    transport = ResendTransport(KEY, client=responder(fail))
    with pytest.raises(kind) as info:
        await transport.send(Message(to=("a@example.com",), subject="Hi", text="x"), sender="n@example.com")
    await transport.close()
    assert isinstance(info.value, PermanentMailError) == (kind is PermanentMailError)
    assert KEY not in str(info.value)
    assert [info.value.__cause__, info.value.__context__] == [None, None]


# --- idempotency (a queued mail's retries, and replays, carry the same key) --------------------------


async def test_resend_sends_no_idempotency_key_outside_a_queued_mail() -> None:
    backend = Backend(OK)
    transport = ResendTransport(KEY, client=backend.client())
    await transport.send(Message(to=("a@example.com",), subject="Hi", text="x"), sender="n@example.com")
    await transport.close()
    assert "idempotency-key" not in backend.requests[0].headers


async def test_resend_sends_the_idempotency_key_it_is_given() -> None:
    backend = Backend(OK)
    transport = ResendTransport(KEY, client=backend.client())
    message = Message(to=("a@example.com",), subject="Hi", text="x")
    with using_idempotency_key("bast-mail-1234"):
        assert idempotency_key() == "bast-mail-1234"
        await transport.send(message, sender="n@example.com")
        await transport.send(message, sender="n@example.com")
    await transport.send(message, sender="n@example.com")
    await transport.close()
    assert [r.headers.get("idempotency-key") for r in backend.requests] == ["bast-mail-1234", "bast-mail-1234", None]
    assert idempotency_key() is None


@pytest.mark.parametrize(
    ("name", "kind"),
    [("concurrent_idempotent_requests", RetryableMailError), ("invalid_idempotent_request", PermanentMailError)],
)
async def test_resend_classifies_idempotency_conflicts(name: str, kind: type[Exception]) -> None:
    client = responder(lambda request: httpx.Response(409, json={"statusCode": 409, "name": name, "message": "Conflict"}))
    transport = ResendTransport(KEY, client=client)
    with pytest.raises(kind) as info, using_idempotency_key("bast-mail-1"):
        await transport.send(Message(to=("a@example.com",), subject="Hi", text="x"), sender="n@example.com")
    await transport.close()
    assert isinstance(info.value, PermanentMailError) == (kind is PermanentMailError)
    assert name in str(info.value)


def test_an_idempotency_key_must_be_one_resend_accepts() -> None:
    for bad in ("", "x" * 257, "a\r\nb"):
        with pytest.raises(ValueError, match="idempotency key"), using_idempotency_key(bad):
            pass
