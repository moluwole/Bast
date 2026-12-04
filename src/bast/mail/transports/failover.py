"""The failover transport: tries each named mailer's transport in order until one delivers.

Configured as `{"transport": "failover", "mailers": ["mailgun", "smtp"]}` in `config/mail.py`.
"""

from collections.abc import Mapping, Sequence

from bast.mail.message import Message
from bast.mail.transport import MailError, PermanentMailError, RetryableMailError, Sent, Transport


class FailoverTransport:
    """Tries `transports` (name, transport) in order, moving on after any `MailError`.

    When every one failed the error is retryable if any failure was retryable (a later attempt may
    succeed), else permanent. Its message lists the mailer names and error class names only: a
    provider's own text can hold addresses or credentials, so it is neither quoted nor chained.

    `senders` maps a member's name to its own mailer's from address. A message with its own `sender`
    goes from that through every member; otherwise each member sends from its own address (a backup
    provider would refuse the first one's), and the `sender` given to `send` (the failover's own
    from, else MAIL_FROM_ADDRESS) is only the fallback for a member without one."""

    def __init__(
        self, transports: Sequence[tuple[str, Transport]], *, senders: Mapping[str, str | None] | None = None
    ) -> None:
        if not transports:
            raise ValueError("A failover transport needs at least one transport")
        self._transports = tuple(transports)
        self._senders = dict(senders or {})

    @property
    def transports(self) -> tuple[tuple[str, Transport], ...]:
        return self._transports

    def __repr__(self) -> str:
        return f"FailoverTransport(mailers={[name for name, _ in self._transports]!r})"

    async def send(self, message: Message, *, sender: str) -> Sent:
        failures: list[tuple[str, MailError]] = []
        for name, transport in self._transports:
            own = None if message.sender is not None else self._senders.get(name)
            try:
                return await transport.send(message, sender=own or sender)
            except MailError as error:
                failures.append((name, error))
        listed = ", ".join(f"{name}: {type(error).__name__}" for name, error in failures)
        kind = (
            RetryableMailError
            if any(isinstance(error, RetryableMailError) for _, error in failures)
            else PermanentMailError
        )
        raise kind(f"Every mailer failed ({listed})")  # raised outside the except block: nothing chained

    async def close(self) -> None:
        for _, transport in self._transports:
            await transport.close()
