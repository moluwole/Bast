"""Opt-in model mixins: `SoftDelete`, whose deleted rows every scoped read hides, and `TestFlag`, an `is_test` column.

    class Product(SoftDelete):
        name: str

    await Product.query().get()          # live rows only (the default, `alive()`)
    await Product.with_deleted().get()   # every row
    await Product.only_deleted().get()   # deleted rows only

`delete()` follows `DELETE_MODE` (`get_settings().delete_mode`, read when it runs): `hard`, the default
(`bast.settings.DEFAULT_DELETE_MODE`), hard-deletes and `soft` soft-deletes. `soft_delete()`, `restore()` and
`force_delete()` do what they say whatever the mode:

    await product.soft_delete()                               # is_deleted = True, saved
    await (await Product.with_deleted().where(id=id).first()).restore()   # is_deleted = False, saved
    await product.force_delete()                              # the row is gone; on_delete fires

A soft delete and a restore are saves: the organization checks and a read-only context's refusal apply, and their
realtime event is `deleted` or `created`, never `updated` (`persistence.save`). Search drops the row's entry on a
soft delete and writes it again on a restore. A model's optional `_bast_soft_deleted(ctx)` and `_bast_restored(ctx)` run
with the flip, in one savepoint, when `save()` writes it (`persistence._flip`), and what they write, emit or change
for realtime goes or stays with it; a flip written by an autoflush, a
commit or raw SQL runs neither, and the reads that check the flag still go by it. Soft-deleting a deleted row, or restoring a live one, does nothing:
no write and no event.

The filter is part of the query's scoping (`Query._scoped_conditions`, after the organization filter), so it reaches
`get`, `find`, `count`, `aggregate`, `paginate`, public-id lookups and both relation loaders, for every actor
including a system one, and no policy scope can widen it. A belongs-to whose parent is deleted loads None, while
the child's own key still names the parent.

Both columns are NOT NULL with a false database default, so adding a mixin to a table that has rows migrates them
as live, real rows. Compose them as abstract bases: `class Base(SoftDelete, TestFlag, Model, abstract=True)`.
"""

from typing import TYPE_CHECKING, ClassVar, Self

from bast.models.base import Model
from bast.models.fields import field
from bast.settings import get_settings

if TYPE_CHECKING:
    from bast.models.query import Query

_FALSE: str = "0"
"""A false `server_default` every supported database accepts for a boolean column (PostgreSQL reads '0' as false)."""


class SoftDelete(Model, abstract=True):
    """A model whose deleted rows are hidden from every scoped read (see the module docstring).

    `is_deleted` is read-only on the doors and hidden from their output: there it is always false."""

    is_deleted: bool = field(default=False, read_only=True, hidden=True)

    _bast_server_defaults: ClassVar[dict[str, str]] = {"is_deleted": _FALSE}

    async def delete(self) -> None:
        """Hard-delete this record under `DELETE_MODE=hard` (the default, `DEFAULT_DELETE_MODE`), soft-delete it
        under `soft`."""
        if get_settings().delete_mode == "soft":
            await self.soft_delete()
        else:
            await self.force_delete()

    async def soft_delete(self) -> None:
        """Flag this saved record deleted and save it, whatever `DELETE_MODE` says; nothing when it already is."""
        from bast.models.persistence import set_deleted

        await set_deleted(self, True)

    async def restore(self) -> None:
        """Flag this deleted record live again and save it; nothing when it is live. Find it with `with_deleted()`."""
        from bast.models.persistence import set_deleted

        await set_deleted(self, False)

    async def force_delete(self) -> None:
        """Delete this record's row, whatever `DELETE_MODE` says: `on_delete` fires, as for a model without the mixin."""
        from bast.models.persistence import delete

        await delete(self)

    @classmethod
    def with_deleted(cls) -> "Query[Self]":
        """A query over every row, deleted or not."""
        return cls.query().with_deleted()

    @classmethod
    def only_deleted(cls) -> "Query[Self]":
        """A query over the deleted rows only."""
        return cls.query().only_deleted()

    @classmethod
    def alive(cls) -> "Query[Self]":
        """A query over the live rows: the same as `query()`, said out loud."""
        return cls.query().alive()


class TestFlag(Model, abstract=True):
    """A model with a writable `is_test` flag, false unless set. Bast gives it no behaviour: it is a column."""

    __test__: ClassVar[bool] = False  # not a pytest test class, despite the name

    is_test: bool = False

    _bast_server_defaults: ClassVar[dict[str, str]] = {"is_test": _FALSE}


def is_soft_delete(model: type[Model]) -> bool:
    """Whether `model` inherits `SoftDelete`, so its deleted rows are hidden."""
    return issubclass(model, SoftDelete)
