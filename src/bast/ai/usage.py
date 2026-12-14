"""Usage records and limits. A stand-in until the real store: it records nothing and limits nothing."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Literal, Protocol

Outcome = Literal["succeeded", "failed", "refused", "cancelled"]


@dataclass(frozen=True)
class UsageRow:
    """One model call attempt that reached a provider: counts, never content."""

    organization_id: int | None
    actor_type: str
    actor_id: str | None
    action: str
    """The context's label: the action or job name."""
    via: str
    purpose: str
    """What asked: "generate", "extract", "embed" (later "stream", "agent", "answer")."""
    named_model: str
    provider: str
    provider_model: str
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    duration_ms: int
    outcome: Outcome
    cost: Decimal | None
    """Tokens × price ÷ 1,000,000, to 6 places; None when the model has no price."""


class UsageStore(Protocol):
    async def record(self, row: UsageRow) -> None: ...

    async def check(self, organization_id: int | None) -> None:
        """Raise `AiLimitReached` when the organization is at its limit."""
        ...

    async def total(self, organization_id: int | None, month: date) -> Decimal: ...

    async def limit_for(self, organization_id: int | None) -> Decimal | None: ...


class NoUsage:
    """Keeps no records and enforces no limit."""

    async def record(self, row: UsageRow) -> None:
        return None

    async def check(self, organization_id: int | None) -> None:
        return None

    async def total(self, organization_id: int | None, month: date) -> Decimal:
        return Decimal(0)

    async def limit_for(self, organization_id: int | None) -> Decimal | None:
        return None
