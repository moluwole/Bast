"""The dialect facts live in one dependency-free module, and the helpers built on them."""

import pytest
from alembic.util.exc import CommandError

from bast import _dialects
from bast.database import dialect, engine
from bast.models import fields
from bast.organizations import backfill


def test_dialect_sets_have_one_home() -> None:
    assert dialect.NON_TRANSACTIONAL_DDL is _dialects.NON_TRANSACTIONAL_DDL
    assert engine.MYSQL_FAMILY is _dialects.MYSQL_FAMILY
    assert fields.NAIVE_UTC is _dialects.NAIVE_UTC
    assert fields.MYSQL_FAMILY is _dialects.MYSQL_FAMILY


def test_ddl_warning_text_is_generic() -> None:
    assert dialect._ddl_warning("postgresql") is None
    assert dialect._ddl_warning("mariadb") == (
        "WARNING: mariadb commits each DDL statement: if this migration fails part-way, the tables are left "
        "half-migrated and Alembic cannot roll them back. Back up the database first."
    )


def test_unparsable_type_rendering_is_a_command_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(backfill, "render_python_code", lambda *args, **kwargs: "op.something_else()")  # pyright: ignore[reportUnknownLambdaType]
    with pytest.raises(CommandError, match=r"Alembic \d.*op\.something_else"):
        backfill._type_code(fields.ID_TYPE)  # pyright: ignore[reportPrivateUsage]


def test_for_update_is_the_one_lock_builder_and_can_share_the_key() -> None:
    """Cody minor 4: `for_update(..., key_share=True)` is FOR NO KEY UPDATE on PostgreSQL (a referencing
    insert is not blocked), FOR UPDATE on MySQL and MariaDB, the UPDLOCK hint on SQL Server."""
    import sqlalchemy as sa
    from sqlalchemy.dialects import mssql, mysql, postgresql

    table = sa.Table("t", sa.MetaData(), sa.Column("id", sa.Integer, primary_key=True))
    statement = sa.select(table.c.id)
    shared = dialect.for_update(statement, table, key_share=True)
    plain = dialect.for_update(statement, table)
    assert str(shared.compile(dialect=postgresql.dialect())).endswith("FOR NO KEY UPDATE")
    assert str(plain.compile(dialect=postgresql.dialect())).endswith("FOR UPDATE")
    assert str(shared.compile(dialect=mysql.dialect())).endswith("FOR UPDATE")
    assert "WITH (UPDLOCK, ROWLOCK)" in str(shared.compile(dialect=mssql.dialect()))


def test_the_auth_actions_use_no_private_dialect_names() -> None:
    from pathlib import Path

    source = (Path(dialect.__file__).parents[1] / "auth" / "actions.py").read_text(encoding="utf-8")
    assert "_SQLSERVER_LOCK_HINT" not in source and "reportPrivateUsage" not in source
