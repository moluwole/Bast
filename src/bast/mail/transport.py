"""The public transport interface: one small class that sends a message and reports success, or
a retryable or permanent failure.

A transport is built by a `TransportFactory` from its configuration mapping. Names resolve in
this order: transports registered with `register_transport`, the built-ins (`console`,
`memory`, `smtp`, `mailgun`, `resend`, `ses`), then Python entry points in the group `bast.mail.transports`, so a separate package
can add a transport with no change to Bast.
"""

import importlib.metadata
import re
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Final, Protocol

from bast.errors import ConfigurationError, NotRetryable
from bast.mail.message import Message

ENTRY_POINT_GROUP = "bast.mail.transports"

_IDEMPOTENCY_KEY: Final = re.compile(r"[!-~]{1,256}")
"""Printable ASCII, no space, 1 to 256 characters: what Resend accepts, and safe in any header."""
_idempotency_key: ContextVar[str | None] = ContextVar("bast_mail_idempotency_key", default=None)


def idempotency_key() -> str | None:
    """The key that names this delivery, for a transport whose provider deduplicates on one (Resend's
    `Idempotency-Key` header), else None.

    A queued mail (`SendMail`) sets it to one value per job, the same on every retry: a retry after a
    timeout the provider had in fact accepted is not delivered twice. A message sent directly (no `jobs`
    feature) has none: Bast never retries it."""
    return _idempotency_key.get()


@contextmanager
def using_idempotency_key(key: str) -> Generator[None]:
    """Inside, `idempotency_key()` is `key`. ValueError (never quoting it) unless it is 1 to 256 printable
    ASCII characters without a space."""
    if not _IDEMPOTENCY_KEY.fullmatch(key):
        raise ValueError("An idempotency key must be 1 to 256 printable ASCII characters without a space")
    token = _idempotency_key.set(key)
    try:
        yield
    finally:
        _idempotency_key.reset(token)


@dataclass(frozen=True)
class Sent:
    """A delivered message; `provider_id` is the provider's id for it, when it gives one."""

    provider_id: str | None = None


class MailError(Exception):
    """A transport could not deliver a message. Raise a subclass, never this class."""


class RetryableMailError(MailError):
    """Delivery failed for a reason that may pass: a network error, a timeout, HTTP 429 or 5xx."""


class PermanentMailError(MailError, NotRetryable):
    """Delivery failed and trying again cannot help: a refused recipient or sender, other HTTP 4xx."""


class MailExpired(PermanentMailError):
    """A queued mail older than `MAIL_JOB_MAX_AGE` when a worker took it: parked, never sent."""


class Transport(Protocol):
    """What a mailer sends through: SMTP, Mailgun, Resend, SES, or your own (`panther create:mailer`).

    `send` raises `RetryableMailError` when trying again may help and `PermanentMailError` when not.
    """

    async def send(self, message: Message, *, sender: str) -> Sent:
        """Deliver `message` from `sender` (the resolved from address). Raises a `MailError`."""
        ...

    async def close(self) -> None:
        """Release connections. Safe to call more than once."""
        ...


type TransportFactory = Callable[[Mapping[str, Any]], Transport]

_registered: dict[str, TransportFactory] = {}


def register_transport(name: str, factory: TransportFactory) -> None:
    """Make `transport: "<name>"` build transports with `factory`. Registering a name that is
    already registered or built in replaces it; entry points never shadow a built-in."""
    _registered[name] = factory


def _built_in() -> dict[str, TransportFactory]:
    from bast.mail.transports.console import ConsoleTransport
    from bast.mail.transports.memory import MemoryTransport
    from bast.mail.transports.mailgun import mailgun_factory
    from bast.mail.transports.resend import resend_factory
    from bast.mail.transports.ses import ses_factory
    from bast.mail.transports.smtp import smtp_factory

    return {
        "console": lambda config: ConsoleTransport(),
        "memory": lambda config: MemoryTransport(),
        "smtp": smtp_factory,
        "mailgun": mailgun_factory,
        "resend": resend_factory,
        "ses": ses_factory,
    }


def transport_factory(name: str) -> TransportFactory:
    """The factory for transport `name`; ConfigurationError (naming it) when there is none."""
    if name in _registered:
        return _registered[name]
    built_in = _built_in()
    if name in built_in:
        return built_in[name]  # before entry points: a package cannot shadow a built-in
    entry_points = importlib.metadata.entry_points(group=ENTRY_POINT_GROUP)
    for entry_point in entry_points:
        if entry_point.name == name:
            return entry_point.load()
    available = sorted({*_registered, *built_in, *(e.name for e in entry_points)})
    raise ConfigurationError(f"Unknown mail transport {name!r} (available: {', '.join(available)})")
