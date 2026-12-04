"""The console transport: delivers nothing (development, tests)."""

import logging
from dataclasses import dataclass, field
from typing import Final

from bast.mail.message import Message
from bast.mail.transport import Sent

logger = logging.getLogger("bast.mail")

OUTBOX_LIMIT: Final = 100


@dataclass
class ConsoleTransport:
    """Keeps the `OUTBOX_LIMIT` (100) most recent messages in `outbox` and logs only their
    recipients and subject, never a body (bodies carry reset and invitation tokens). The first
    message sent warns that mail is not being delivered."""

    outbox: list[Message] = field(default_factory=lambda: [])
    senders: list[str] = field(default_factory=lambda: [])  # senders[i] is the resolved from address of outbox[i]
    _warned: bool = field(default=False, repr=False)

    async def send(self, message: Message, *, sender: str) -> Sent:
        if not self._warned:
            self._warned = True
            logger.warning(
                "Mail is not being delivered: the console mail transport only records messages "
                "(configure a real transport, e.g. MAIL_MAILER=smtp, to send them)"
            )
        self.outbox.append(message)
        self.senders.append(sender)
        del self.outbox[:-OUTBOX_LIMIT]
        del self.senders[:-OUTBOX_LIMIT]  # bounded: a long-running process must not hoard tokens
        logger.info("Mail to %s: %s", ", ".join(message.to), message.subject)
        return Sent()

    async def close(self) -> None:
        return None
