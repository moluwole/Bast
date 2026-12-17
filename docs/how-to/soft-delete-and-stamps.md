# Soft delete and stamps

A soft delete marks a row deleted instead of removing it. The row stays in the table, and every read Bast
makes on your behalf skips it. This page turns soft delete on for a model, reads deleted rows back, restores
and force-deletes one, and says what a soft delete does to unique fields, references and search. It also
covers `TestFlag` and the `DELETE_MODE` setting. Stamps, the columns that record who created or changed a row,
are covered in a later section of this page.

## Before you start

- An app with the `database` feature on.
- Import `SoftDelete` and `TestFlag` from `bast`.
- Adding the mixin to a model whose table already has rows needs a migration. See
  [Add it to an existing table](#add-it-to-an-existing-table).

## Turn it on for a model

1. **Inherit `SoftDelete` before `Model`.** The model gets an `is_deleted` column, false for every new row:

    ```python
    from bast import Index, SoftDelete, field


    class Product(SoftDelete):
        name: str = field(max_length=200)
        sku: str = field(max_length=40, unique=True)
    ```

    `is_deleted` is read-only and hidden on every door: a client cannot set it, and never sees it. A deleted row
    is simply not there.

2. **Compose it on an abstract base to share it between models.** `TestFlag` adds a writable `is_test` column,
   false unless you set it. Bast gives `is_test` no behaviour: it is a column your app can filter on. This is
   Mayventory's base:

    ```python
    from bast import Model, SoftDelete, TestFlag


    class Base(SoftDelete, TestFlag, Model, abstract=True):
        pass


    class Order(Base):
        reference: str
    ```

    Both columns are `NOT NULL` with a database default of false.

## Delete, restore and force delete

3. **Call `delete()`, or one of the three explicit methods.** `delete()` follows `DELETE_MODE`. By default
   (`hard`, `bast.settings.DEFAULT_DELETE_MODE`) it removes the row; set `DELETE_MODE=soft` to make it soft-delete
   (see [DELETE_MODE](#delete_mode)). The explicit methods do what they say under either mode:

    ```python
    async def examples(product: Product) -> None:
        await product.delete()        # a hard delete by default; a soft delete under DELETE_MODE=soft
        await product.soft_delete()   # is_deleted = True, saved, whatever DELETE_MODE says
        deleted = await Product.with_deleted().where(id=product.id).first()
        assert deleted is not None
        await deleted.restore()       # is_deleted = False, saved
        await deleted.force_delete()  # the row is removed from the table
    ```

    A `Query` has no `find`: that is a classmethod of the model, and it hides deleted rows. To restore, find the
    row through a query that includes it, as above.

    - `soft_delete()` and `restore()` are ordinary saves. The organization checks and a read-only context's
      refusal apply as for any save.
    - Calling `soft_delete()` on a row that is already deleted, or `restore()` on a live one, does nothing: no
      write and no event. The same goes for a second call.
    - A row that has never been saved cannot be soft-deleted or restored. Bast refuses it.
    - `force_delete()` removes the row and fires `on_delete`, as `delete()` does on a model without the mixin.
    - The record you restore has to be found first, with `with_deleted()` or `only_deleted()`, because a plain
      `find` no longer sees it.

4. **Know the events.** A soft delete sends `deleted` to realtime subscribers, so a live list drops the row. A
   restore sends `created`, so the row comes back. Neither sends `updated`. A `force_delete()` of a live row
   sends `deleted`. A `force_delete()` of a row that was already soft-deleted sends nothing more: its deletion
   was announced when it was flagged. A save of a row that stays deleted sends nothing, because no subscriber
   can see it.

## Read deleted rows

5. **Every scoped read hides deleted rows.** That covers `get`, `find`, lists, `count`, `aggregate` and
   `paginate`, a lookup by public id, and every door: REST, GraphQL, MCP, the WebSocket and internal calls. On a
   door, a deleted row answers not found, the same as a row that never existed. A has-many relation leaves out
   deleted children. [Search](../features/search.md) drops the row's entry on a soft delete and writes it again
   on a restore, and realtime delivery treats a deleted row as gone. The filter applies to system actors too,
   and no policy scope can widen it.

6. **Opt back in with `with_deleted()`, `only_deleted()` or `alive()`.** Each is on the model and on a query:

    ```python
    async def reads() -> None:
        live = await Product.query().get()                       # live rows: the default
        same = await Product.alive().get()                       # the same, said out loud
        everything = await Product.with_deleted().get()          # live and deleted
        trash = await Product.only_deleted().where(name="Mug").get()
        counted = await Product.query().with_deleted().count()   # also on a query, so they chain
        print(len(live), len(same), len(everything), len(trash), counted)
    ```

    `with_deleted()` and `only_deleted()` on a model without `SoftDelete` raise `ConfigurationError` naming the
    model: asking for deleted rows of a model that has none is a mistake. `alive()` there changes nothing.

7. **A belongs-to to a deleted parent loads `None`.** The child's own key is unchanged, and so is the public key
   it shows. The row still points at the parent, so a restore brings the relation back. This is what Bast
   already does for a parent a policy scope hides.

## DELETE_MODE

8. **Choose what `delete()` does.** `DELETE_MODE` is `soft` or `hard`, read from the environment or `.env` like
   every setting. A value other than those two stops the app at start-up. Bast reads it each time `delete()`
   runs, so a test can change it.

    ```python
    from bast import Settings
    from bast.settings import DEFAULT_DELETE_MODE

    assert Settings().delete_mode == DEFAULT_DELETE_MODE  # "hard"
    assert Settings(delete_mode="soft").delete_mode == "soft"
    ```

    - `hard` is the default (`bast.settings.DEFAULT_DELETE_MODE`), so existing apps keep today's behaviour: a plain
      `delete()`, and every door's delete, removes the row, on every model, the built-in `User`, `Organization`
      and `Membership` included. `soft_delete()` and `restore()` still work, and rows they flag stay hidden.
    - Set `DELETE_MODE=soft` to make plain deletes soft on the models that opted in.
    - The delete every door generates calls `delete()`, so it follows the setting on REST, GraphQL, MCP and the
      WebSocket. The answer and the audit entry do not change.
    - A model without `SoftDelete` always hard-deletes, whatever the mode. Setting `soft` while some models have
      no mixin is not an error.

## Unique fields

9. **A plain `unique=True` keeps counting deleted rows.** This holds on all five databases. A deleted product's
   `sku` cannot be used again, and a restore can never collide with a newer row. For `Product` above, creating a
   second product with a deleted one's `sku` fails with the usual unique refusal.

10. **Free the value with a partial unique index.** To let a new row take a deleted row's value, drop
    `unique=True` and declare a unique index over live rows only. On PostgreSQL, SQLite and SQL Server:

    ```python
    from bast import Index, SoftDelete, field


    class Part(SoftDelete):
        sku: str = field(max_length=40)

        class Meta:
            indexes = [
                Index(
                    "sku",
                    unique=True,
                    where={"postgresql": "is_deleted = false", "sqlite": "is_deleted = 0", "mssql": "is_deleted = 0"},
                ),
            ]
    ```

    A deleted part's `sku` can now be used again. If you then restore the old row while a live one holds the
    value, the restore is refused as a unique violation (`InvalidInput`).

    **MySQL and MariaDB have no partial unique index**, and Bast refuses to create the table when one is
    declared. There, a unique value held by a soft-deleted row can never be reused: either delete the row for
    real with `force_delete()`, or leave the field without a unique constraint and check it yourself.

11. **Public ids are never reused.** A public id is unique across the whole table, deleted rows included. On
    every door, a deleted row's public id answers not found.

## References and foreign keys

12. **A new reference to a deleted row is refused.** Writing a reference to a soft-deleted tenant
    target, or through a door that resolves a public id, is refused as for a row that does not exist.

13. **A soft delete does not cascade.** It is an update of the row's own flag. `on_delete` does not fire:
    `SET NULL` references stay set and `CASCADE` children stay. Soft-delete the children yourself if they should
    go too. `force_delete()` fires `on_delete`, as a delete always has.

## Add it to an existing table

14. **Generate a migration.** Adding `SoftDelete` or `TestFlag` to a model that already has a table is an
    ordinary autogenerate: a `NOT NULL` column with a false server default, so every row already there becomes a
    live, real row. Run `panther migration:create` and `panther migration:run` as for any model change. A second
    autogenerate is empty.

## Limits

- **Bast's own integrity reads are not filtered.** The statements that emulate `on_delete` and refuse to delete
  a row that is still referenced see every row, deleted or not, because they must.
- **A plain integer id to a deleted global row is accepted.** App code that writes `category_id = 7` for a
  deleted global `Category` is not refused. Only tenant targets, and doors that resolve a public id, refuse a
  deleted target.
- **A reference written in the same flush that soft-deletes its target is accepted.**
- **A soft delete does not cascade.** See above.
- **There are no restore or force-delete door actions.** The doors expose the generated delete only. Write an
  [action](../actions.md) that calls `restore()` or `force_delete()` where you need one.
- **`is_test` has no behaviour.** It is a column.

## Stamps

Stamps, the `created_by` and `updated_by` columns, are covered in a later section of this page.
