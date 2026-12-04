"""docs/modules.md names every database URL scheme Bast can load a driver for."""

from pathlib import Path

import pytest

from bast.modules.database import DRIVERS

DOCS = Path(__file__).parent.parent / "docs" / "modules.md"


@pytest.mark.parametrize("scheme", sorted(DRIVERS))
def test_modules_doc_names_every_driver_scheme(scheme: str) -> None:
    assert f"{scheme}://" in DOCS.read_text(encoding="utf-8"), f"docs/modules.md does not show {scheme}://"


@pytest.mark.parametrize("extra", sorted({extra for _, extra in DRIVERS.values()}))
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
