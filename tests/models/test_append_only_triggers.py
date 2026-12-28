"""The triggers Bast writes for an append-only model (`bast.models.append_only`, 17tnw2bwru7): their names, which stay
within every database's limit and apart from an app's own, and their SQL, quoted for each database."""

import pytest

from bast.models.append_only import append_only_triggers
from bast.models.table_schema import DATABASES, statements


def _sql(table: str, database: str) -> str:
    return "\n".join(
        statement
        for trigger in append_only_triggers(table)
        for part in (trigger.create, trigger.drop)
        for statement in statements("test", part, "sql")[database]
    )


def test_names() -> None:
    assert [trigger.name for trigger in append_only_triggers("entries")] == [
        "entries_bast_no_update",
        "entries_bast_no_delete",
    ]


def test_the_change_log_keeps_its_names() -> None:
    assert [trigger.name for trigger in append_only_triggers("bast_changes")] == [
        "bast_changes_no_update",
        "bast_changes_no_delete",
    ]
    assert 'FUNCTION "bast_changes_append_only"()' in _sql("bast_changes", "postgresql")
    assert "bast_changes_no_replace" in _sql("bast_changes", "sqlite")


@pytest.mark.parametrize("table", ["t" * 63, "é" * 40, "consent_records_of_the_customers_of_a_clinic_and_more"])
def test_a_long_table_gets_names_every_database_keeps(table: str) -> None:
    names = [trigger.name for trigger in append_only_triggers(table)]
    assert len(set(names)) == 2
    assert all(len(name.encode()) <= 63 for name in names)  # PostgreSQL counts bytes, and would cut it
    assert names == [trigger.name for trigger in append_only_triggers(table)]


def test_long_tables_that_differ_at_the_end_get_their_own_names() -> None:
    first, second = append_only_triggers("t" * 60 + "a"), append_only_triggers("t" * 60 + "b")
    assert {trigger.name for trigger in first}.isdisjoint(trigger.name for trigger in second)


def test_every_database_has_its_sql() -> None:
    for trigger in append_only_triggers("entries"):
        assert set(statements("test", trigger.create, "create")) == set(DATABASES)
        assert set(statements("test", trigger.drop, "drop")) == set(DATABASES)


@pytest.mark.parametrize("database", DATABASES)
def test_creating_one_that_is_there_replaces_it(database: str) -> None:
    for trigger in append_only_triggers("entries"):
        first = statements("test", trigger.create, "create")[database][0]
        assert first.startswith("DROP TRIGGER IF EXISTS") and trigger.name in first


@pytest.mark.parametrize(
    ("database", "quoted"),
    [("postgresql", '"it""s"'), ("sqlite", '"it""s"'), ("mysql", '`it"s`'), ("mariadb", '`it"s`'), ("mssql", '[it"s]')],
)
def test_the_table_is_quoted(database: str, quoted: str) -> None:
    assert f"ON {quoted}" in _sql('it"s', database)


def test_a_quote_and_a_percent_sign_in_the_message() -> None:
    assert "'100%% it''s is append-only (% refused)'" in _sql("100% it's", "postgresql")
    assert "'100% it''s is append-only'" in _sql("100% it's", "sqlite")
