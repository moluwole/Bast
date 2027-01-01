"""Mail receipts: a sender learns a mail's final fate (sent or failed) after the fact.

    await send(invitation.email, subject, text, receipt=Receipt("invitation", invitation.id, invitation.deliveries))

A receipt names a kind, a record and an attempt. Once the mail's fate is final, the handler registered for the
kind (`register_receipt`) runs in a context of its own, as the system actor "mail", in no organization:

- with the `jobs` feature, where the job runner settles the `mail.send` job: `sent=True` when it is acknowledged,
  `sent=False` when it is parked (refused for good, out of retries, expired, or stopped before it ran); a retry
  settles nothing;
- without it, after the delivery (in the background for a provider, at once for the memory and console
  transports): `sent` says whether the transport accepted the message;
- a mail whose hand-over fails (the job cannot be queued) is settled failed.

A mail sent inside an action is settled only once the action has committed; a rolled-back action's mail is never
sent, and its receipt never settled. A receipt can be lost (a worker that dies between the send and the settle, a
background task cut off at shutdown): a sender that relies on one also decides when its absence means failure.

A handler's failure is logged by its type alone and never reaches the mail or the job. A receipt names no
recipient, subject or body: the record it names is the sender's own, read again by the handler.
"""

import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, Final

from bast._context import Context, context, system
from bast.errors import logged

logger = logging.getLogger("bast.mail")

RECEIPT_ACTOR: Final = system("mail")
RECEIPT_LABEL: Final = "mail.receipt"

type ReceiptHandler = Callable[[Context, "Receipt", bool], Awaitable[None]]


@dataclass(frozen=True)
class Receipt:
    """What a settled mail reports back: `kind` (the handler that takes it), `record_id` and `attempt` (which
    delivery of that record the mail was, so a handler can ignore the receipt of an older one)."""

    kind: str
    record_id: int
    attempt: int

    def to_json(self) -> dict[str, Any]:
        return {"kind": self.kind, "record_id": self.record_id, "attempt": self.attempt}

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> "Receipt":
        """The receipt `to_json` made; ValueError for any other shape."""
        kind, record_id, attempt = data.get("kind"), data.get("record_id"), data.get("attempt")
        if not isinstance(kind, str) or not _whole(record_id) or not _whole(attempt):
            raise ValueError("A mail receipt is a kind (text), a record id and an attempt (whole numbers)")
        return cls(kind, record_id, attempt)  # pyright: ignore[reportArgumentType]


def _whole(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


_handlers: dict[str, ReceiptHandler] = {}


def register_receipt(kind: str, handler: ReceiptHandler) -> None:
    """Have `handler(ctx, receipt, sent)` settle the receipts of `kind` (a later registration replaces it)."""
    _handlers[kind] = handler


async def settle(receipt: Receipt, sent: bool) -> None:
    """Run the handler of `receipt`'s kind in a context of its own; log, never raise, what goes wrong."""
    handler = _handlers.get(receipt.kind)
    if handler is None:
        logger.warning("A mail receipt of kind %r has no handler: nothing recorded", receipt.kind)
        return
    try:
        async with context(actor=RECEIPT_ACTOR, org=None, label=RECEIPT_LABEL) as ctx:
            await handler(ctx, receipt, sent)
    except Exception as exc:  # by type only: a handler's message can quote the record
        logger.error(
            "The %r mail receipt for record %d could not be recorded: %s",
            receipt.kind, receipt.record_id, type(exc).__name__, extra=logged(exc),
        )  # fmt: skip


async def settle_json(data: object, sent: bool) -> None:
    """`settle` for a receipt as a job's inputs carry it (`Receipt.to_json`); a malformed one is logged."""
    if data is None:
        return
    receipt: Receipt | None = None
    if isinstance(data, Mapping):
        try:
            receipt = Receipt.from_json(data)  # pyright: ignore[reportUnknownArgumentType]
        except ValueError:
            pass
    if receipt is None:
        logger.error("A mail job's receipt is malformed: nothing recorded")
        return
    await settle(receipt, sent)
