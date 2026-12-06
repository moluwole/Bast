"""`SendMail`: a message sent by a worker, as a job on the `mail` queue (see `bast.mail.sending`).

It runs as the system actor "mail" in no organization. Its inputs are the message, encrypted
(`bast.mail.sealed`: AES-256-GCM keyed from APP_KEY, so the queue never holds a body or a reset token
in clear), and the mailer's name, and a failed run is retried by the job engine with backoff, except a refusal for good
(`PermanentMailError`, which is `NotRetryable`) and a message or mailer that no longer holds up
or does not decrypt (`InvalidInput`, `ConfigurationError`), which park the job at once.
"""

from typing import Any

from bast._context import Actor, Context
from bast.errors import InvalidInput
from bast.jobs.job import Job
from bast.mail.message import Message
from bast.mail.sealed import unseal
from bast.mail.sending import deliver
from bast.policies import register_builtin


def _anyone(actor: Actor, record: Any | None = None) -> bool:
    return True


register_builtin("mail.send", _anyone)
"""Allow-all, like `jobs.status`: only code can queue the job (`queue_as`, which names who it runs as)."""


class SendMail(Job):
    """Send one email through a named mailer."""

    name = "mail.send"
    policy = "mail.send"
    queue = "mail"
    retries = 5
    backoff = 30.0
    timeout = 120.0
    requires = ("mail",)
    payload_max_bytes = 32 * 1024 * 1024
    """Its own cap, not `JOB_PAYLOAD_MAX_BYTES`: `send` already refuses more than 10 MiB of attachments
    (`MAX_QUEUED_ATTACHMENT_BYTES`), which travel base64-encoded twice (in the message, then sealed),
    about 18.7 MiB, and a refusal here would come after the commit, where it can only be logged."""
    mutates = False
    """It changes no data of the app, and a mutating action's inputs are written to the audit log: the
    message (a body that may hold a reset token, attachments) must not be, so its attempts are not audited."""

    async def handle(self, ctx: Context, message: str, mailer: str | None) -> None:
        parsed: Message | None = None
        problem = ""
        try:
            parsed = Message.from_json(unseal(message))
        except ValueError as error:  # names the problem, never the ciphertext or a field's value
            problem = str(error)
        if parsed is None:  # raised outside the `except`, so the exception has no __context__ (the message)
            raise InvalidInput(f"The queued message is malformed: {problem}")
        await deliver(parsed, mailer)
