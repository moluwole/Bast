"""The memory transport: keeps every message, for tests."""

from dataclasses import dataclass, field

from bast.mail.message import Message
from bast.mail.transport import MailError, Sent


@dataclass
class MemoryTransport:
    """Records each message with the resolved sender in `sent`. Set `fail_with` to make `send`
    raise that error (and record nothing) to simulate a failing provider."""

    sent: list[tuple[Message, str]] = field(default_factory=lambda: [])
    fail_with: MailError | None = None

    async def send(self, message: Message, *, sender: str) -> Sent:
        if self.fail_with is not None:
            raise self.fail_with
        self.sent.append((message, sender))
        return Sent()

    async def close(self) -> None:
        return None
