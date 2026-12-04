"""docs/modules.md names every database URL scheme Bast can load a driver for."""

from pathlib import Path

import pytest

from bast.modules.database import DRIVERS

DOCS = Path(__file__).parent.parent / "docs" / "modules.md"


def _database_table_rows() -> list[str]:
    """The rows of the table of databases in the `database` section (the one with the `DATABASE_URL` column)."""
    section = DOCS.read_text(encoding="utf-8").split("## `database`", 1)[1].split("\n## ", 1)[0]
    lines = section.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("| Database | `DATABASE_URL`"))
    rows: list[str] = []
    for line in lines[start + 2 :]:
        if not line.startswith("|"):
            break
        rows.append(line)
    return rows


@pytest.mark.parametrize("scheme", sorted(DRIVERS))
def test_modules_doc_names_every_driver_scheme_in_the_database_table(scheme: str) -> None:
    """Inside a row of the table of databases, in its `DATABASE_URL` cell: not just anywhere in the docs (G1)."""
    urls = [row.split("|")[2] for row in _database_table_rows()]
    assert any(f"`{scheme}://" in url for url in urls), f"the database table has no row with {scheme}://"


@pytest.mark.parametrize("extra", sorted({extra for _, extra in DRIVERS.values() if extra is not None}))
def test_modules_doc_names_every_driver_extra(extra: str) -> None:
    assert f'Bast[{extra}]' in DOCS.read_text(encoding="utf-8"), f"docs/modules.md does not show Bast[{extra}]"


def test_modules_doc_lists_every_database_setting() -> None:
    from bast.settings import Settings

    text = DOCS.read_text(encoding="utf-8")
    for name in Settings.model_fields:
        if name.startswith("database_"):
            assert f"| `{name.upper()}` |" in text, f"docs/modules.md has no row for {name.upper()}"


def test_modules_doc_says_bast_sets_and_checks_the_mysql_charset() -> None:
    text = DOCS.read_text(encoding="utf-8")
    assert "Bast does not add or check it" not in text
    assert "gets `charset=utf8mb4`" in text and "refused" in text
