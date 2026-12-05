"""A development mail transport: it writes each message to a file in a folder instead of sending it."""

import asyncio
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from bast.mail import Message, Sent, Transport


class FileTransport:
    """Writes one text file per message into `directory`."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory

    async def send(self, message: Message, *, sender: str) -> Sent:
        await asyncio.to_thread(self._write, message, sender)
        return Sent()

    def _write(self, message: Message, sender: str) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        text = f"From: {sender}\nTo: {', '.join(message.to)}\nSubject: {message.subject}\n\n{message.text or ''}\n"
        (self.directory / f"{time.time_ns()}.txt").write_text(text, encoding="utf-8")

    async def close(self) -> None:
        return None


def make_file_transport(options: Mapping[str, Any]) -> Transport:
    """Build the transport from the mailer's entry in config/mail.py."""
    return FileTransport(Path(str(options.get("directory", "outbox"))))
