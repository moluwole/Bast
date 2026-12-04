"""Outgoing mail: `send(to, subject, body)` through a named mailer, after commit or as a retried job.

    from bast.mail import send

    await send("ada@example.com", "Welcome", "Hello Ada")
    await send(["a@example.com", "b@example.com"], "Receipt", html="<p>Thanks</p>", mailer="billing")

A mailer is a transport (console, memory, SMTP, Mailgun, Resend, SES, failover, or your own: see
`bast.mail.transport`) plus its default from address, configured in `config/mail.py` or from the
settings (`bast.mail.mailers`). Inside an action `send` returns at once and the message goes out once
the action commits; with the `jobs` feature it is queued as a job on the `mail` queue and retried
when the provider fails (`bast.mail.sending`).
"""

from bast.mail.message import Attachment, Message
from bast.mail.sending import MAIL_EVENT, MAX_QUEUED_ATTACHMENT_BYTES, register_handler, send
from bast.mail.transport import MailError, PermanentMailError, RetryableMailError, Sent, Transport

__all__ = [
    "MAIL_EVENT",
    "MAX_QUEUED_ATTACHMENT_BYTES",
    "Attachment",
    "MailError",
    "Message",
    "PermanentMailError",
    "RetryableMailError",
    "Sent",
    "Transport",
    "register_handler",
    "send",
]
