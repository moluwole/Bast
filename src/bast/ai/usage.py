"""Usage records and limits. A stand-in until the real store: it records nothing and limits nothing."""

from collections.abc import Mapping
from datetime import date
from decimal import Decimal
from typing import Any, Protocol


class UsageStore(Protocol):
    async def record(self, row: Mapping[str, Any]) -> None: ...

    async def check(self, organization_id: str | None) -> None:
        """Raise when the organization is over its limit."""
        ...

    async def total(self, organization_id: str | None, month: date) -> Decimal: ...

    async def limit_for(self, organization_id: str | None) -> Decimal | None: ...


class NoUsage:
    """Keeps no records and enforces no limit."""

    async def record(self, row: Mapping[str, Any]) -> None:
        return None

    async def check(self, organization_id: str | None) -> None:
        return None

    async def total(self, organization_id: str | None, month: date) -> Decimal:
        return Decimal(0)

    async def limit_for(self, organization_id: str | None) -> Decimal | None:
        return None
