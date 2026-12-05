"""docs/features/database.md names every database URL scheme Bast can load a driver for."""

from pathlib import Path

import pytest

from bast.modules.database import DRIVERS

DOCS = Path(__file__).parent.parent / "docs" / "features" / "database.md"
AUTH_DOCS = DOCS.with_name("auth.md")


def _database_table_rows() -> list[str]:
    """The rows of the table of databases in the "Supported databases" section (the one with the `DATABASE_URL` column)."""
    section = DOCS.read_text(encoding="utf-8").split("\n## Supported databases", 1)[1].split("\n## ", 1)[0]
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
    assert f'Bast[{extra}]' in DOCS.read_text(encoding="utf-8"), f"docs/features/database.md does not show Bast[{extra}]"


def test_modules_doc_lists_every_database_setting() -> None:
    from bast.settings import Settings

    text = DOCS.read_text(encoding="utf-8")
    for name in Settings.model_fields:
        if name.startswith("database_"):
            assert f"| `{name.upper()}` |" in text, f"docs/features/database.md has no row for {name.upper()}"


def test_modules_doc_says_bast_sets_and_checks_the_mysql_charset() -> None:
    text = DOCS.read_text(encoding="utf-8")
    assert "Bast does not add or check it" not in text
    assert "gets `charset=utf8mb4`" in text and "refused" in text


def test_modules_doc_counts_its_supported_databases_as_its_table_marks_them() -> None:
    """Cody nit: the table marks five rows supported (MySQL and MariaDB separately); the prose says four."""
    supported = [row for row in _database_table_rows() if row.rstrip(" |").split("|")[-1].strip().startswith("supported")]
    assert len(supported) == 5
    text = " ".join(DOCS.read_text(encoding="utf-8").split())
    assert "Four are **supported**" not in text
    assert "Four databases (MySQL and MariaDB counted as one) are **supported**" in text


def test_modules_doc_upgrade_note_names_every_new_column_and_what_null_means() -> None:
    """Shadow N-2, Cody minor 2: the upgrade note for session generations (it lives on the auth page)."""
    text = " ".join(AUTH_DOCS.read_text(encoding="utf-8").split())
    note = text.split("A project made before these columns existed", 1)[1].split("What a sign-out does", 1)[0]
    for column in ("`users.session_generation`", "`refresh_tokens.generation`", "`refresh_tokens.revoked_reason`"):
        assert column in note, column
    assert "Refresh and Logout fail" in note
    assert "counts as generation 0" in note and "counts as rotated" in note


DEPLOYING = DOCS.parent.parent / "deploying.md"


def test_deploying_doc_covers_lock_timeout_rcsi_and_the_ddl_warning() -> None:
    """Cody minor 3."""
    text = DEPLOYING.read_text(encoding="utf-8")
    settings = text.split("## Settings", 1)[1].split("\n## ", 1)[0]
    assert "| `DATABASE_LOCK_TIMEOUT` |" in settings
    checklist = text.split("## Before you go live", 1)[1]
    lines = [" ".join(item.split()) for item in checklist.split("\n- [ ]")[1:]]  # an item may wrap
    assert any("DATABASE_LOCK_TIMEOUT" in line for line in lines)
    assert any("READ_COMMITTED_SNAPSHOT ON" in line for line in lines)
    assert any("migration:run" in line and "MySQL" in line and "MariaDB" in line and "transactional" in line for line in lines)


def test_deploying_doc_shows_the_lock_timeout_warning_panther_run_logs() -> None:
    """The shown `panther run` output is a real run's: on PostgreSQL with the setting unset, the warning comes first."""
    text = DEPLOYING.read_text(encoding="utf-8")
    shown = text.split("## The app", 1)[1].split("```text", 1)[1].split("```", 1)[0]
    assert "DATABASE_LOCK_TIMEOUT is not set: on PostgreSQL a statement waits for a lock with no limit" in shown
    assert "[INFO] Listening at: http://0.0.0.0:8000" in shown
    assert "when `DATABASE_LOCK_TIMEOUT` is unset" in text.split("## The app", 1)[1].split("### What to put in front", 1)[0]
