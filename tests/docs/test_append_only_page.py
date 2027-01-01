"""The append-only how-to (docs/how-to/append-only.md) says what the code does: its models are declared and its
functions run as printed, and the trigger names it gives are the ones Bast makes."""

import re
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa

from bast._context import context, system
from bast.database import Database
from bast.models import registry
from tests.conftest import ALL_FEATURES

PAGE = Path(__file__).resolve().parents[2] / "docs" / "how-to" / "append-only.md"


def _python_blocks() -> list[str]:
    """The page's untitled Python blocks (a titled one is a migration), each without its list indent."""
    found: list[str] = []
    for indent, body in re.findall(r"^( *)```python\n(.*?)^ *```$", PAGE.read_text(), re.MULTILINE | re.DOTALL):
        found.append("\n".join(line.removeprefix(indent) for line in body.splitlines()))
    return found


@pytest.fixture
def page() -> Iterator[dict[str, Any]]:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]
        names: dict[str, Any] = {"__name__": "append_only_page"}
        for block in _python_blocks():
            exec(compile(block, str(PAGE), "exec"), names)
        for model in ("Account", "LedgerEntry", "StockMovement"):
            names[model].__bast__.global_model = True  # the page's example has no organization
        registry.configure(features=frozenset(ALL_FEATURES))
        yield names


@pytest.fixture
async def db(page: dict[str, Any], database: Database) -> AsyncIterator[Database]:
    yield database


async def test_the_examples_run(page: dict[str, Any], db: Database, capsys: pytest.CaptureFixture[str]) -> None:
    account, entry = page["Account"], page["LedgerEntry"]
    async with context(actor=system("t"), org=None):
        cash = account(name="Cash")
        await cash.save()
        await page["pay"](cash)
    assert "LedgerEntry is append-only: a saved one is never changed or deleted" in capsys.readouterr().out
    async with context(actor=system("t"), org=None):
        await page["correct"](await entry.query().first_or_fail(), page["Decimal"]("15"))
    async with context(actor=system("t"), org=None):
        rows = await entry.query().order_by("id").get()
        assert [row.amount for row in rows] == [page["Decimal"](n) for n in ("12.50", "-12.50", "15")]


def test_the_trigger_names(page: dict[str, Any]) -> None:
    text = PAGE.read_text()
    names = [trigger.name for trigger in page["LedgerEntry"].__bast__.triggers]
    assert len(names) == 2 and all(f"`{name}`" in text for name in names)
    assert sa.inspect(page["LedgerEntry"]).local_table.name == "ledger_entries"


def test_the_hand_written_revision_is_a_whole_one() -> None:
    pattern = r'^```python title="migrations/versions/[^\n]*\n(.*?)^```$'
    [body] = re.findall(pattern, PAGE.read_text(), re.MULTILINE | re.DOTALL)
    names: dict[str, Any] = {}
    exec(compile(body, str(PAGE), "exec"), names)
    assert {"revision", "down_revision", "upgrade", "downgrade", "append_only_lifted"} <= names.keys()
