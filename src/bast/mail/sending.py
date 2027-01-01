"""`send`: build a message, check the mailer exists, then hand it over.

Inside a context (an action, `bast.context()`) the message travels as the built-in event
`MAIL_EVENT`, so it goes out only once the context has committed: never for a rolled-back action,
and never while the action holds a database transaction. Outside any context it goes out at once.

Handing over is the same either way:

- with the `jobs` feature the message is queued, encrypted (`bast.mail.sealed`), as a `SendMail` job
  on the `mail` queue (which `panther worker` serves by default) and retried when the provider fails;
- without it the transport is called directly, and a failure after a commit is logged (the action
  has already succeeded) while one outside any context is raised.

Without `jobs`, mail sent from an action is delivered in a background task once it commits, so the
response never waits on the provider: a password reset for a known address answers as fast as one for
an unknown address (it would otherwise wait on the provider, and its timing would tell). The memory and
console transports, which wait on nothing, still deliver before the action returns. At most
`MAX_BACKGROUND_DELIVERIES` run at once: past that, a delivery waits inside the request (nothing is
dropped). `flush` waits for those still running; the app's shutdown does, for up to `SHUTDOWN_FLUSH_TIMEOUT`.

Nothing here logs a body, an attachment or the job's inputs: a failure names the subject and how
many recipients the message had.
"""

import asyncio
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from bast._context import Context, current_context, system
from bast.actors import ref_of
from bast.errors import ConfigurationError, InvalidInput, MissingContextError
from bast.events import register_builtin
from bast.hooks import get_hooks
from bast.mail.mailers import Mailers
from bast.mail.message import Attachment, Message
from bast.mail.receipts import Receipt, settle
from bast.mail.transport import Sent

logger = logging.getLogger("bast.mail")

MAIL_EVENT: Final = "bast.mail.send"
MAX_BACKGROUND_DELIVERIES: Final = 256
"""The most mail deliveries (without `jobs`) running in the background at once; past it, the request waits."""
SHUTDOWN_FLUSH_TIMEOUT: Final = 10.0
"""Seconds the app's shutdown waits for background deliveries before closing the transports: well inside
the usual 30-second grace period (Kubernetes, most ASGI servers), so the rest of the shutdown still runs."""
MAX_QUEUED_ATTACHMENT_BYTES: Final = 10 * 1024 * 1024
"""The most attachment bytes in one message queued as a job: it travels base64-encoded in the job's
envelope. A message sent without the `jobs` feature has no cap of Bast's (providers have their own)."""


@dataclass(frozen=True)
class Outgoing:
    """A message and the name of the mailer that sends it (the default's name when none was asked for)."""

    message: Message
    mailer: str
    receipt: Receipt | None = None
    """Settled once the mail's fate is final (`bast.mail.receipts`), when the sender asked for one."""


async def send(
    to: str | Sequence[str],
    subject: str,
    body: str | None = None,
    *,
    html: str | None = None,
    cc: Sequence[str] = (),
    bcc: Sequence[str] = (),
    reply_to: Sequence[str] = (),
    sender: str | None = None,
    attachments: Sequence[Attachment] = (),
    headers: Mapping[str, str] | None = None,
    tags: Mapping[str, str] | None = None,
    mailer: str | None = None,
    template: str | None = None,
    context: Mapping[str, Any] | None = None,
    receipt: Receipt | None = None,
) -> None:
    """Send an email through the named mailer (the default, `MAIL_MAILER`, without one).

    `body` is the text body and `html` the HTML one: a message needs at least one. `sender` overrides the
    mailer's own from address. `tags` are provider metadata that a transport may ignore.

    `template` (the `views` feature) renders the bodies from the app's templates instead, with `context`:
    `template="mail/welcome"` makes `html` from `mail/welcome.html` (escaped like every page) and `body` from
    `mail/welcome.txt` when that file exists. Give a template or `body`/`html`, not both.

    A message that cannot be sent (no recipient or body, a line break in a header, a bad address) is
    `InvalidInput`, and an unknown mailer or the `mail` feature being off is a `ConfigurationError`,
    both raised here, before anything is emitted or queued. Inside a context the message is sent once
    it commits (see the module docstring) and `send` returns at once. Outside any context it is sent
    now: with the `jobs` feature it is queued (an `InvalidInput` when its attachments total more than
    `MAX_QUEUED_ATTACHMENT_BYTES`), without it it is delivered and a failure raises the `MailError`.

    `receipt` reports the mail's final fate back to its sender (`bast.mail.receipts`).
    """
    if template is not None:
        if body is not None or html is not None:
            raise InvalidInput("Give send() a template or a body and html, not both")
        body, html = await _rendered(template, context or {})
    elif context is not None:
        raise InvalidInput("send(context=...) is for a template: give template= too")
    outgoing = _prepared(
        to,
        subject,
        body,
        html=html,
        cc=cc,
        bcc=bcc,
        reply_to=reply_to,
        sender=sender,
        attachments=attachments,
        headers=headers,
        tags=tags,
        mailer=mailer,
    )
    if receipt is not None:
        outgoing = Outgoing(outgoing.message, outgoing.mailer, receipt)
    message = outgoing.message
    if _jobs_on():
        queued_bytes = sum(len(attachment.content) for attachment in message.attachments)
        if queued_bytes > MAX_QUEUED_ATTACHMENT_BYTES:
            raise InvalidInput(
                f"Attachments total {queued_bytes} bytes; a message queued as a job holds at most "
                f"{MAX_QUEUED_ATTACHMENT_BYTES} (10 MiB)"
            )
    ctx = _active_context()
    if ctx is not None:
        ctx.emit(MAIL_EVENT, outgoing)
        return
    try:
        await _hand_over(outgoing)
    except Exception:
        await _settle(outgoing, False)
        raise
    await _settle_delivered(outgoing)


async def _rendered(template: str, context: Mapping[str, Any]) -> tuple[str | None, str]:
    """The text and HTML bodies from `<template>.txt` (when it exists) and `<template>.html` (`ConfigurationError`
    without the `views` feature)."""

    runtime = get_hooks().views
    if runtime is None:
        raise ConfigurationError("send(template=...) needs the 'views' feature: add it to features in config/app.py")
    html = await runtime.templates.render(f"{template}.html", context)
    text_name = f"{template}.txt"
    text = await runtime.templates.render(text_name, context) if runtime.templates.exists(text_name) else None
    return text, html


def check(to: str | Sequence[str], subject: str, body: str | None = None, *, html: str | None = None, mailer: str | None = None) -> None:
    """Raise what `send` with these arguments would raise before emitting or queuing anything (`InvalidInput`
    for a message that cannot be built, `ConfigurationError` for the feature off or an unknown mailer), and
    do nothing else: for a caller that must know every message will be accepted before it writes anything."""
    _prepared(to, subject, body, html=html, mailer=mailer)


async def deliver(message: Message, mailer: str | None) -> Sent:
    """Send `message` through the mailer `mailer` names (the default for None), from its resolved sender:
    the message's own, else the mailer's (a failover's members: each its own, see `FailoverTransport`). Raises a `MailError`; a `ConfigurationError` for an unknown
    mailer or a delivering one with no sender at all (never given one here)."""
    from bast.mail.transports.console import ConsoleTransport
    from bast.mail.transports.failover import FailoverTransport
    from bast.mail.transports.memory import MemoryTransport

    chosen = _installed().get(mailer)
    sender = message.sender if message.sender is not None else chosen.sender
    if sender is None:
        # A failover's members send from their own addresses; console and memory deliver nothing.
        if not isinstance(chosen.transport, ConsoleTransport | MemoryTransport | FailoverTransport):
            raise ConfigurationError(
                f"The {chosen.name!r} mailer has no from address: set MAIL_FROM_ADDRESS or 'from' in config/mail.py"
            )
        sender = ""  # no address is needed: see above
    return await chosen.transport.send(message, sender=sender)


def _prepared(
    to: str | Sequence[str],
    subject: str,
    body: str | None,
    *,
    html: str | None = None,
    cc: Sequence[str] = (),
    bcc: Sequence[str] = (),
    reply_to: Sequence[str] = (),
    sender: str | None = None,
    attachments: Sequence[Attachment] = (),
    headers: Mapping[str, str] | None = None,
    tags: Mapping[str, str] | None = None,
    mailer: str | None = None,
) -> Outgoing:
    """The message to send and the mailer that sends it, or what refuses it: `ConfigurationError` when the
    feature is off or the mailer is unknown, `InvalidInput` when the message cannot be built. The one place
    `send` and `check` validate, so they cannot drift."""
    mailers = _installed()
    message: Message | None = None
    problem = ""
    try:
        message = Message(
            to=(to,) if isinstance(to, str) else tuple(to),
            subject=subject,
            text=body,
            html=html,
            cc=tuple(cc),
            bcc=tuple(bcc),
            reply_to=tuple(reply_to),
            sender=sender,
            attachments=tuple(attachments),
            headers=headers or {},
            tags=tags or {},
        )
    except ValueError as error:
        problem = str(error)
    if message is None:  # raised outside the `except`, so the exception has no __context__ (the message)
        raise InvalidInput(problem)
    chosen = mailers.get(mailer)  # ConfigurationError for an unknown mailer, now rather than after the commit
    return Outgoing(message, chosen.name)


async def _hand_over(outgoing: Outgoing) -> None:
    if _jobs_on():
        from bast.jobs.job import queue_as
        from bast.mail.job import SendMail
        from bast.mail.sealed import seal

        inputs: dict[str, Any] = {"message": seal(outgoing.message.to_json()), "mailer": outgoing.mailer}
        if outgoing.receipt is not None:  # settled where the runner settles the job (`SendMail.settled`)
            inputs["receipt"] = outgoing.receipt.to_json()
        queued = await queue_as(SendMail, inputs, ref_of(system("mail"), None))
        if not queued.queued:  # a random id that already existed: the mail is not queued, so say so
            raise RuntimeError(f"The mail job was not queued: a job with id {queued.job_id} already exists")
    else:
        await deliver(outgoing.message, outgoing.mailer)


_background: set["asyncio.Task[None]"] = set()
"""Background deliveries still running (held here: the event loop keeps only weak references to tasks)."""


async def _deliver(outgoing: Outgoing) -> None:
    """The handler of `MAIL_EVENT`: runs after the commit, so a failure is logged and never raised.
    Without `jobs`, delivery through a provider runs in the background (see the module docstring)."""
    if not _jobs_on() and _waits_on_a_provider(outgoing.mailer):
        if _running_here() < MAX_BACKGROUND_DELIVERIES:
            task = asyncio.create_task(_hand_over_logged(outgoing))
            _background.add(task)
            task.add_done_callback(_background.discard)
            return
        # Back-pressure, never a dropped mail: this request waits on the provider (and its timing shows).
        logger.warning(
            "%d mail deliveries already running in the background (MAX_BACKGROUND_DELIVERIES): "
            "this one is delivered inside its request", MAX_BACKGROUND_DELIVERIES,
        )  # fmt: skip
    await _hand_over_logged(outgoing)


def _running_here() -> int:
    """Background deliveries of this event loop. Tasks of a loop that has since closed (a test's, a script's
    `asyncio.run`) never finish: they are forgotten here, so they never hold a place under the cap."""
    loop = asyncio.get_running_loop()
    for task in [t for t in _background if t.get_loop() is not loop and t.get_loop().is_closed()]:
        _background.discard(task)
    return sum(1 for task in _background if task.get_loop() is loop)


async def _hand_over_logged(outgoing: Outgoing) -> None:
    try:
        await _hand_over(outgoing)
    except Exception:
        message = outgoing.message
        logger.exception(
            "Could not send mail %r to %d recipient(s)", message.subject, len(message.to + message.cc + message.bcc)
        )
        await _settle(outgoing, False)
        return
    await _settle_delivered(outgoing)


async def _settle_delivered(outgoing: Outgoing) -> None:
    """A hand-over that went through: without `jobs` the mail was delivered, so its receipt is settled sent; with
    `jobs` it was queued, and the runner settles it (`SendMail.settled`)."""
    if not _jobs_on():
        await _settle(outgoing, True)


async def _settle(outgoing: Outgoing, sent: bool) -> None:
    if outgoing.receipt is not None:
        await settle(outgoing.receipt, sent)


def _waits_on_a_provider(mailer: str) -> bool:
    """Whether the mailer's transport may wait on something outside this process: all but memory and
    console, and a failover made only of those."""
    try:
        transport = _installed().get(mailer).transport
    except ConfigurationError:
        return False  # delivered inline, where the error is logged as before
    return _is_remote(transport)


def _is_remote(transport: object) -> bool:
    from bast.mail.transports.console import ConsoleTransport
    from bast.mail.transports.failover import FailoverTransport
    from bast.mail.transports.memory import MemoryTransport

    if isinstance(transport, FailoverTransport):
        return any(_is_remote(member) for _, member in transport.transports)
    return not isinstance(transport, ConsoleTransport | MemoryTransport)


def pending_deliveries() -> int:
    """How many mail deliveries are running in the background (always 0 with `jobs`)."""
    return len(_background)


async def flush(timeout: float | None = None) -> None:
    """Wait for the mail deliveries running in the background (mail sent from an action without the `jobs`
    feature), for at most `timeout` seconds (None: as long as they take). Those still running after it are
    left to finish and logged as a count. Their failures are logged where they happen, never raised here.
    A test that sends through a transport of its own (not memory or console) awaits this before it looks."""
    loop = asyncio.get_running_loop()
    running = {task for task in _background if task.get_loop() is loop}  # another loop's tasks cannot be awaited here
    if not running:
        return
    _done, still_running = await asyncio.wait(running, timeout=timeout)
    if still_running:
        logger.warning("%d mail delivery still running after %s s", len(still_running), timeout)


async def flush_on_shutdown() -> None:
    """The `mail` module's shutdown callback: `flush` for up to `SHUTDOWN_FLUSH_TIMEOUT` seconds."""
    await flush(SHUTDOWN_FLUSH_TIMEOUT)


def register_handler() -> None:
    """Send the messages emitted by `send` after commit (the `mail` module's install; idempotent)."""
    register_builtin(MAIL_EVENT, _deliver)


def _installed() -> Mailers:
    mailers = get_hooks().mail
    if mailers is None:
        raise ConfigurationError("Mail is not enabled: add 'mail' to features in config/app.py")
    return mailers


def _jobs_on() -> bool:
    return get_hooks().jobs is not None


def _active_context() -> Context | None:
    try:
        return current_context()
    except MissingContextError:
        return None
