"""ON DELETE on a belongs-to (`field(on_delete="set_null" | "cascade" | "restrict")`).

The belongs-to's foreign key carries the clause (`registry.configure`, with `SQL_ON_DELETE`). Where the
database cannot hold it, the DDL leaves it out: SQL Server refuses two SET NULL or CASCADE keys from one table
to the same table, and any self-reference with one (error 1785), and has no RESTRICT; Oracle has no RESTRICT.
On those, and on SQLite (whose foreign keys Bast does not enforce), Bast runs the action itself when a model is
deleted (`EMULATED_ON_DELETE`), from `ModelInfo.referrers`: every belongs-to with an action that targets it.
"""

import copy
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from sqlalchemy import ForeignKeyConstraint
from sqlalchemy.ext.compiler import compiles

from bast.models.fields import OnDelete

if TYPE_CHECKING:
    from bast.models.base import Model

SQL_ON_DELETE: Final[dict[str, str]] = {"set_null": "SET NULL", "cascade": "CASCADE", "restrict": "RESTRICT"}
"""The foreign key's `ondelete` for each `on_delete` value."""

EMULATED_ON_DELETE: Final = frozenset({"sqlite", "mssql"})
"""The dialects on which the database does not run the action, so Bast runs it in the delete's flush."""


@dataclass(frozen=True)
class Referrer:
    """A belongs-to with an `on_delete` action that points at a model: `model.<column>` references it."""

    model: "type[Model]"
    column: str
    action: OnDelete


def _without_on_delete(element: ForeignKeyConstraint, compiler: Any, **kw: Any) -> str:
    """The constraint compiled with no ON DELETE clause. A copy is compiled: the metadata's own constraint keeps
    its `ondelete`, so autogenerate and the other databases still see it."""
    bare = copy.copy(element)
    bare.ondelete = None
    return compiler.visit_foreign_key_constraint(bare, **kw)


@compiles(ForeignKeyConstraint, "mssql")
def _mssql_foreign_key(element: ForeignKeyConstraint, compiler: Any, **kw: Any) -> str:
    """SQL Server: no ON DELETE at all (NO ACTION); Bast runs the action in the flush."""
    if element.ondelete is None:
        return compiler.visit_foreign_key_constraint(element, **kw)
    return _without_on_delete(element, compiler, **kw)


@compiles(ForeignKeyConstraint, "oracle")
def _oracle_foreign_key(element: ForeignKeyConstraint, compiler: Any, **kw: Any) -> str:
    """Oracle has SET NULL and CASCADE but no RESTRICT: NO ACTION (the default) refuses the delete the same way."""
    if element.ondelete is None or element.ondelete.upper() != "RESTRICT":
        return compiler.visit_foreign_key_constraint(element, **kw)
    return _without_on_delete(element, compiler, **kw)
