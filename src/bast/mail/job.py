"""`SendMail`: a message sent by a worker, as a job on the `mail` queue (see `bast.mail.sending`).

It runs as the system actor "mail" in no organization. Its inputs are the message, encrypted
(`bast.mail.sealed`: AES-256-GCM keyed from APP_KEY, so the queue never holds a body or a reset token
in clear), and the mailer's name, and a failed run is retried by the job engine with backoff, except a refusal for good
(`PermanentMailError`, which is `NotRetryable`) and a message or mailer that no longer holds up
or does not decrypt (`InvalidInput`, `ConfigurationError`), which park the job at once.

Every attempt carries the idempotency key `bast-mail-<job id>` (`bast.mail.transport.idempotency_key`;
Resend sends it), and a job queued more than `MAIL_JOB_MAX_AGE` seconds before a worker takes it is
parked as `MailExpired` and never sent: together they limit what replaying a captured envelope can do.
"""

import logging
from collections.abc import Mapping
from typing import Any

from bast._context import Actor, Context
from bast.errors import ConfigurationError, InvalidInput, logged
from bast.jobs.job import Job
from bast.jobs.runtime import running_envelope, runtime
from bast.mail.message import Message
from bast.mail.receipts import settle_json
from bast.mail.sealed import unseal
from bast.mail.sending import deliver
from bast.mail.transport import MailExpired, using_idempotency_key
from bast.policies import register_builtin
from bast.settings import get_settings

logger = logging.getLogger("bast.mail")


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
    optional_inputs = frozenset({"receipt"})
    """A mail sent without a receipt queues the envelope it always did."""
    mutates = False
    """It changes no data of the app, and a mutating action's inputs are written to the audit log: the
    message (a body that may hold a reset token, attachments) must not be, so its attempts are not audited."""

    @classmethod
    async def settled(cls, inputs: Mapping[str, Any], succeeded: bool) -> None:
        """The job's fate is final: settle the mail's receipt, when its sender asked for one (`bast.mail.receipts`)."""
        await settle_json(inputs.get("receipt"), succeeded)

    async def handle(self, ctx: Context, message: str, mailer: str | None, receipt: dict[str, Any] | None = None) -> None:
        envelope = running_envelope()
        if envelope is None:  # fail closed: without its envelope neither the age nor the key can be applied
            raise ConfigurationError("mail.send runs only as a queued job, run by a worker")
        _check_age(envelope.enqueued_at)
        parsed: Message | None = None
        problem = ""
        try:
            parsed = Message.from_json(unseal(message))
        except ValueError as error:  # names the problem, never the ciphertext or a field's value
            problem = str(error)
        if parsed is None:  # raised outside the `except`, so the exception has no __context__ (the message)
            raise InvalidInput(f"The queued message is malformed: {problem}")
        # One key per job, the same on every retry (and on a replay of the same envelope).
        with using_idempotency_key(f"bast-mail-{envelope.job_id}"):
            await deliver(parsed, mailer)


def _check_age(enqueued_at: float) -> None:
    """MailExpired when the job was queued more than `MAIL_JOB_MAX_AGE` seconds ago, by the worker's clock.

    `enqueued_at` is signed (the worker checked the envelope's signature before the run), so a captured
    envelope pushed again can be replayed only within that window; with Resend, whose idempotency key
    lasts a day, a replay within the default window is not delivered again either."""
    age = runtime().clock() - enqueued_at
    limit = get_settings().mail_job_max_age
    if age > limit:
        logger.error(
            "A queued mail was not sent: it was queued %d s ago, more than MAIL_JOB_MAX_AGE (%d s)", int(age), limit,
            extra=logged("MailExpired", report=False),  # the job runner reports the failed job
        )
        raise MailExpired(
            f"The mail was queued {int(age)} s ago, more than MAIL_JOB_MAX_AGE ({limit} s): not sent. "
            "`jobs:retry` keeps the time it was queued, so it expires again: send the mail again, or raise "
            "MAIL_JOB_MAX_AGE above its age and retry it"
        )
