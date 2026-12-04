"""The dialect facts live in one dependency-free module, and the helpers built on them."""

import pytest
from alembic.util.exc import CommandError

from bast import _dialects
from bast.database import dialect, engine
from bast.models import fields
from bast.organizations import backfill


def test_dialect_sets_have_one_home() -> None:
    assert dialect.NAIVE_UTC is _dialects.NAIVE_UTC
    assert dialect.NON_TRANSACTIONAL_DDL is _dialects.NON_TRANSACTIONAL_DDL
    assert engine.MYSQL_FAMILY is _dialects.MYSQL_FAMILY
    assert fields.NAIVE_UTC is _dialects.NAIVE_UTC
    assert fields.MYSQL_FAMILY is _dialects.MYSQL_FAMILY


def test_ddl_warning_text_is_generic() -> None:
    assert dialect.ddl_warning("postgresql") is None
    assert dialect.ddl_warning("mariadb") == (
        "WARNING: mariadb commits each DDL statement: if this migration fails part-way, the tables are left "
        "half-migrated and Alembic cannot roll them back. Back up the database first."
    )


def test_unparsable_type_rendering_is_a_command_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(backfill, "render_python_code", lambda *args, **kwargs: "op.something_else()")  # pyright: ignore[reportUnknownLambdaType]
    with pytest.raises(CommandError, match=r"Alembic \d.*op\.something_else"):
        backfill._type_code(fields.ID_TYPE)  # pyright: ignore[reportPrivateUsage]
