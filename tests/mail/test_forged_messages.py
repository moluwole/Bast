"""A message that got past `Message`'s checks (its fields changed after construction) is refused by
every built-in transport before any request, as a `PermanentMailError`: never a plain ValueError,
which the job engine would retry."""

from collections.abc import Callable, Iterator
from typing import Any

import httpx
import pytest

from bast.mail.message import Attachment, Message
from bast.mail.transport import PermanentMailError, Transport
from bast.mail.transports import smtp as smtp_module
from bast.mail.transports.mailgun import MailgunTransport
from bast.mail.transports.resend import ResendTransport
from bast.mail.transports.ses import SesTransport
from bast.mail.transports.smtp import SmtpTransport


class Calls:
    """Counts every request or SMTP connection a transport makes."""

    def __init__(self) -> None:
        self.count = 0

    def http(self) -> httpx.AsyncClient:
        def handler(request: httpx.Request) -> httpx.Response:
            self.count += 1
            return httpx.Response(200, json={"id": "x", "MessageId": "x"})

        return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> Iterator[Calls]:
    seen = Calls()

    def connect(*args: Any, **kwargs: Any) -> Any:
        seen.count += 1
        raise AssertionError("no SMTP connection may be made")

    monkeypatch.setattr(smtp_module.smtplib, "SMTP", connect)
    monkeypatch.setattr(smtp_module.smtplib, "SMTP_SSL", connect)
    yield seen


TRANSPORTS: dict[str, Callable[[Calls], Transport]] = {
    "smtp": lambda calls: SmtpTransport(host="mail.example.com"),
    "ses": lambda calls: SesTransport("AKIAEXAMPLE", "secret", "eu-west-1", client=calls.http()),
    "mailgun": lambda calls: MailgunTransport("mg.example.com", "key-secret", client=calls.http()),
    "resend": lambda calls: ResendTransport("re_secret", client=calls.http()),
}


def forged_attachment(**changes: str) -> Message:
    attachment = Attachment(filename="a.txt", content=b"x", content_type="text/plain")
    message = Message(to=("a@example.com",), subject="Hi", text="Body", attachments=(attachment,))
    for name, value in changes.items():
        object.__setattr__(attachment, name, value)  # past the message's checks
    return message


@pytest.mark.parametrize("name", list(TRANSPORTS))
@pytest.mark.parametrize(
    "changes",
    [
        {"filename": "a\r\nContent-Type: text/html"},
        {"filename": "../../etc/passwd"},
        {"content_type": 'text/plain"\r\nContent-Disposition: inline; x="'},
        {"content_type": "not a type"},
    ],
)
async def test_a_forged_attachment_is_refused_before_any_request(name: str, changes: dict[str, str], calls: Calls) -> None:
    transport = TRANSPORTS[name](calls)
    try:
        with pytest.raises(PermanentMailError, match="attachment"):
            await transport.send(forged_attachment(**changes), sender="shop@example.com")
    finally:
        await transport.close()
    assert calls.count == 0


@pytest.mark.parametrize("name", ["smtp", "ses"])
async def test_a_value_error_building_the_mime_message_is_permanent(name: str, calls: Calls) -> None:
    message = Message(to=("a@example.com",), subject="Hi", text="Body", headers={"X-Trace": "ok"})
    message.headers["X-Trace"] = "a\r\nBcc: x@example.com"  # type: ignore[index]  # the mapping is a plain dict
    transport = TRANSPORTS[name](calls)
    try:
        with pytest.raises(PermanentMailError):
            await transport.send(message, sender="shop@example.com")
    finally:
        await transport.close()
    assert calls.count == 0
