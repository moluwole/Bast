"""`check_email_lower`, the revision rewrite that counts the users rows whose email is not lower-case before an
upgrade adds `ck_users_email_lower` to an existing table (ticket 17tnw2bv189): where it puts its count, and where it
puts none. The rendered count is run end to end in `test_email_lower_migration.py`."""

from typing import Any

import pytest
import sqlalchemy as sa
from alembic.operations import ops

from bast.auth import User
from bast.models import registry
from bast.models.migrate import (
    EmailLowerCheckOp,
    PublicIdRepeatsCheckOp,
    SchemaObjectOp,
    check_email_lower,
    drop_tables_whole,
)

CHECK = "ck_users_email_lower"


def _check(action: str, table: str = "users", name: str = CHECK) -> SchemaObjectOp:
    return SchemaObjectOp(table, "check", name, action, {}, {})


def _script(*upgrade: ops.MigrateOperation) -> ops.MigrationScript:
    return ops.MigrationScript("rev", ops.UpgradeOps(ops=list(upgrade)), ops.DowngradeOps(ops=[_check("drop")]))


def _kinds(script: ops.MigrationScript) -> list[str]:
    return [type(op).__name__ for op in script.upgrade_ops_list[0].ops]


def test_the_count_comes_first_when_the_check_is_added_to_an_existing_table() -> None:
    """First of all: on MySQL and MariaDB each DDL statement commits, so the count precedes every change."""
    script = _script(
        PublicIdRepeatsCheckOp("orders", "uid", first=True),
        ops.ModifyTableOps("users", [ops.AddColumnOp("users", sa.Column("x", sa.Integer))]),
        _check("add"),
    )
    check_email_lower(script)
    upgrade = script.upgrade_ops_list[0].ops
    assert _kinds(script) == ["EmailLowerCheckOp", "PublicIdRepeatsCheckOp", "ModifyTableOps", "SchemaObjectOp"]
    first = upgrade[0]
    assert isinstance(first, EmailLowerCheckOp) and (first.table, first.column) == ("users", "email")
    assert [type(op).__name__ for op in script.downgrade_ops_list[0].ops] == ["SchemaObjectOp"]  # left alone


@pytest.mark.parametrize(
    "upgrade",
    [
        pytest.param(lambda: [ops.CreateTableOp("users", []), _check("add")], id="a new users table has no rows"),
        pytest.param(lambda: [_check("drop")], id="dropping the check"),
        pytest.param(lambda: [_check("add", table="orders", name="ck_orders_email_lower")], id="another table"),
        pytest.param(lambda: [_check("add", name="ck_users_other")], id="another check on users"),
        pytest.param(lambda: list[ops.MigrateOperation](), id="nothing"),
    ],
)
def test_no_count_where_no_existing_row_meets_the_check(upgrade: Any) -> None:
    script = _script(*upgrade())
    before = _kinds(script)
    check_email_lower(script)
    assert _kinds(script) == before


def test_drop_tables_whole_runs_the_count() -> None:
    """Every project's env.py calls `drop_tables_whole`: the step reaches existing projects through it."""
    script = _script(_check("add"))
    drop_tables_whole(script)
    assert _kinds(script)[0] == "EmailLowerCheckOp"


def test_no_count_without_bast_s_user_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """With no `User` declared (an app without `auth` that never imported it), or a model of its own named `User`."""
    monkeypatch.delitem(registry.models, "User")
    script = _script(_check("add"))
    check_email_lower(script)
    assert _kinds(script) == ["SchemaObjectOp"]

    impostor = type("User", (), {"__module__": "myapp.models"})
    monkeypatch.setitem(registry.models, "User", impostor)
    check_email_lower(script)
    assert _kinds(script) == ["SchemaObjectOp"]
    assert registry.models.get("User") is impostor and User.__module__ == "bast.auth.models"
