"""One plain message through each provider's sandbox. Skipped unless the provider's variables are
set (CI runs the mocked contract tests only):

- Mailgun: TEST_MAILGUN_DOMAIN, TEST_MAILGUN_SECRET (optional TEST_MAILGUN_TO: an authorised
  recipient of the sandbox domain, default postmaster@<domain>).
- Resend: TEST_RESEND_KEY (sends from onboarding@resend.dev to delivered@resend.dev).
- SES: TEST_SES_KEY, TEST_SES_SECRET, TEST_SES_REGION, TEST_SES_FROM (a verified sender; optional
  TEST_SES_TOKEN for temporary credentials and TEST_SES_TO, default the SES mailbox simulator's
  success@simulator.amazonses.com, which counts as no real delivery).
"""

import os

import pytest

from bast.mail.message import Message
from bast.mail.transports.mailgun import MailgunTransport
from bast.mail.transports.resend import ResendTransport
from bast.mail.transports.ses import SesTransport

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


@pytest.mark.skipif(
    not all(os.environ.get(name) for name in ("TEST_SES_KEY", "TEST_SES_SECRET", "TEST_SES_REGION", "TEST_SES_FROM")),
    reason="TEST_SES_KEY, TEST_SES_SECRET, TEST_SES_REGION and TEST_SES_FROM are not set",
)
async def test_ses_sandbox_accepts_a_plain_message() -> None:
    transport = SesTransport(
        os.environ["TEST_SES_KEY"],
        os.environ["TEST_SES_SECRET"],
        os.environ["TEST_SES_REGION"],
        token=os.environ.get("TEST_SES_TOKEN") or None,
    )
    try:
        sent = await transport.send(
            Message(
                to=(os.environ.get("TEST_SES_TO", "success@simulator.amazonses.com"),),
                subject="Bast live mail test",
                text="Sent by the Bast live_mail test.",
            ),
            sender=os.environ["TEST_SES_FROM"],
        )
    finally:
        await transport.close()
    assert sent.provider_id
