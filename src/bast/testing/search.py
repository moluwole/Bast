"""Testing an app's search: waiting for SQL Server's full-text index to take in what was committed."""

import asyncio
from typing import Final

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from bast.database.dialect import dialect_name

FULL_TEXT_TIMEOUT: Final = 10.0
"""How long `wait_for_full_text` waits, in seconds."""


async def wait_for_full_text(session: AsyncSession | AsyncConnection) -> None:
    """On SQL Server, wait until its full-text index has taken in the committed rows (it fills in the
    background, a short while after the commit); on every other database, return at once.

    Raises `AssertionError` when the index is still filling after 10 seconds."""
    if dialect_name(session) != "mssql":
        return
    for _ in range(int(FULL_TEXT_TIMEOUT / 0.1)):
        await asyncio.sleep(0.1)  # change tracking starts after the commit: idle (0) right away is not yet "done"
        status = await session.scalar(text("SELECT FULLTEXTCATALOGPROPERTY('bast_search', 'PopulateStatus')"))
        if status == 0:
            return
    raise AssertionError(f"SQL Server's full-text index was not filled within {FULL_TEXT_TIMEOUT:g} seconds")
