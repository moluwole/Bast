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
