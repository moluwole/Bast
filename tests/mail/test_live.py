"""One plain message through each provider's sandbox. Skipped unless the provider's variables are
set (CI runs the mocked contract tests only):

- Mailgun: TEST_MAILGUN_DOMAIN, TEST_MAILGUN_SECRET (optional TEST_MAILGUN_TO: an authorised
  recipient of the sandbox domain, default postmaster@<domain>).
- Resend: TEST_RESEND_KEY (sends from onboarding@resend.dev to delivered@resend.dev).
"""

import os

import pytest

from bast.mail.message import Message
from bast.mail.transports.mailgun import MailgunTransport
from bast.mail.transports.resend import ResendTransport

pytestmark = [pytest.mark.live_mail, pytest.mark.asyncio]


@pytest.mark.skipif(
    not (os.environ.get("TEST_MAILGUN_DOMAIN") and os.environ.get("TEST_MAILGUN_SECRET")),
    reason="TEST_MAILGUN_DOMAIN and TEST_MAILGUN_SECRET are not set",
)
async def test_mailgun_sandbox_accepts_a_plain_message() -> None:
    domain = os.environ["TEST_MAILGUN_DOMAIN"]
    transport = MailgunTransport(domain, os.environ["TEST_MAILGUN_SECRET"])
    recipient = os.environ.get("TEST_MAILGUN_TO", f"postmaster@{domain}")
    try:
        sent = await transport.send(
            Message(to=(recipient,), subject="Bast live mail test", text="Sent by the Bast live_mail test."),
            sender=f"Bast test <postmaster@{domain}>",
        )
    finally:
        await transport.close()
    assert sent.provider_id


@pytest.mark.skipif(not os.environ.get("TEST_RESEND_KEY"), reason="TEST_RESEND_KEY is not set")
async def test_resend_sandbox_accepts_a_plain_message() -> None:
    transport = ResendTransport(os.environ["TEST_RESEND_KEY"])
    try:
        sent = await transport.send(
            Message(to=("delivered@resend.dev",), subject="Bast live mail test", text="Sent by the Bast live_mail test."),
            sender="Bast test <onboarding@resend.dev>",
        )
    finally:
        await transport.close()
    assert sent.provider_id
