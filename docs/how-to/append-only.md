# Keep rows that never change

Some rows are records of what happened: a ledger entry, a stock movement, a signed consent. A mistake in one is
corrected by adding another row, never by editing or deleting it. This page makes a model append-only: a saved row is
never changed or deleted by your app. It says what Bast refuses, how to correct saved rows in a migration when you
must, and what append-only does not stop.

## Before you start

- An app with the `database` feature on.
- On MySQL and MariaDB with binary logging on, which is MySQL's default, creating a trigger needs the server setting
  `log_bin_trust_function_creators=1`, or a migration user with `SUPER`.

## Turn it on for a model

1. **Inherit `AppendOnly` instead of `Model`:**

    ```python
    from decimal import Decimal

    from bast import AppendOnly, Model, field


    class Account(Model):
        name: str = field(max_length=100)


    class LedgerEntry(AppendOnly):
        account: Account = field(on_delete="restrict")
        amount: Decimal
        memo: str = field(max_length=200)

        class Meta:
            expose = ["list", "get", "create"]
    ```

    An abstract base can inherit it too, and every model built on the base is then append-only.

2. **Migrate.** Run `panther migration:create` and `panther migration:run`. The table gets two triggers,
   `ledger_entries_bast_no_update` and `ledger_entries_bast_no_delete`, on every database Bast supports. A model that
   already has a table and rows gets them the same way, and its rows are kept as they are.

3. **Work out every value before the first `save()`.** A second `save()` of the same record is refused, even when
   nothing changed:

    ```python
    from bast import ConfigurationError


    async def pay(account: Account) -> None:
        entry = LedgerEntry(account=account, amount=Decimal("12.50"), memo="Invoice 7")
        await entry.save()

        entry.memo = "Invoice 8"
        try:
            await entry.save()
        except ConfigurationError as error:
            print(error)  # LedgerEntry is append-only: a saved one is never changed or deleted
            entry.memo = "Invoice 7"  # put it back: the change would otherwise be refused again at the commit
    ```

4. **Correct a mistake with a new row.** Here, an entry that takes the wrong one back, then the right one:

    ```python
    async def correct(wrong: LedgerEntry, amount: Decimal) -> None:
        await LedgerEntry(account_id=wrong.account_id, amount=-wrong.amount, memo=f"Reverses {wrong.id}").save()
        await LedgerEntry(account_id=wrong.account_id, amount=amount, memo=f"Corrects {wrong.id}").save()
    ```

## What is refused

**In Python, before any SQL runs**, with a `ConfigurationError`: `save()` of a saved record, `delete()`,
`Model.query().update()`, and any change a commit would write, such as an attribute you set and never saved.

**In the database**, by the triggers: an `UPDATE` or `DELETE` from raw SQL, a script or a database console, and an
upsert that would change a saved row. A trigger's refusal is the database's own error, such as SQLAlchemy's `IntegrityError`.
SQLite also refuses an insert that repeats a saved row's id when it would change nothing, such as
`INSERT ... ON CONFLICT (id) DO NOTHING` and `INSERT OR IGNORE`: a trigger there cannot tell them from one that replaces the row.

**When the class is defined**, with a `ConfigurationError` that names the fix, because it could only fail later:

| On an append-only model | Why | Instead |
|---|---|---|
| `SoftDelete` | A soft delete changes the row | Add a row that cancels it |
| A belongs-to with `on_delete="set_null"` or `"cascade"` | Deleting the target would change or delete the row | `on_delete="restrict"`, or none |
| `update` or `delete` in `Meta.expose` or `Meta.tools` | The action could only fail | `list`, `get` and `create` |
| `updated` or `deleted` in `Meta.subscriptions` | It never happens | `created`; `subscriptions = True` means `created` only |

`set_null` and `cascade` are refused, and not left to the triggers, because MySQL and MariaDB fire no trigger for what a
foreign key does by itself: the row would change or disappear with no error.

## Record who created a row

`CreatedBy` works with `AppendOnly`, and is the stamp to use:

```python
from bast import AppendOnly, CreatedBy, field


class StockMovement(CreatedBy, AppendOnly):
    sku: str = field(max_length=40)
    quantity: int
```

`UserStamps` is accepted too, but its `updated_by` only ever names the user who created the row.

On other models, hard-deleting a user clears the stamp. Clearing it would change a saved row, so here the stamp's
foreign key is `restrict`: **a user who has created a row in an append-only model cannot be hard-deleted.** Deactivate or
[soft-delete](soft-delete-and-stamps.md#the-built-in-models) the user.

To erase a person who asks for it, keep the user row, which the entries still point at, and clear their details on it.
`name` and `email` are required, so replace them with placeholders, and make the email address one nobody else has. That
hides who the person was, but their id still ties their entries together, and other tables can hold their details too:
the [change log](change-log.md#retention-and-erasure), the [audit log](../features/audit.md) and invitations. Clean those as
well. Keep personal details out of the append-only rows themselves, because you cannot clear them there without a
migration.

## Record it in the change log

`class LedgerEntry(ChangeLogged, AppendOnly)` writes one `created` entry for each row to the
[change log](change-log.md). There is never an `updated` or `deleted` one. The entry holds the row's values: when a
migration corrects a row, the entry keeps the old ones.

## Correct saved rows in a migration

Sometimes the rows themselves must change: a text was stored wrongly for years, or a new column needs a value. Do it in a
migration, inside `append_only_lifted`.

`panther migration:create` writes nothing when no model has changed, so add the file yourself in `migrations/versions/`.
Give it a new `revision`, and set `down_revision` to the revision of your latest migration, which is in that file's name:

```python title="migrations/versions/20260301_fix_memos.py"
from alembic import op

from bast import append_only_lifted

revision = "fix_memos"
down_revision = "0c9352cc6c1f"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with append_only_lifted(op.get_bind(), "ledger_entries"):
        op.execute("UPDATE ledger_entries SET memo = 'Invoice 7' WHERE memo = 'Invocie 7'")


def downgrade() -> None:
    pass
```

Then run `panther migration:run`.

`append_only_lifted` drops the table's triggers, runs the block, and puts them back. Give it the table's name, and use SQL in the block: a
model's `save()` and `delete()` still refuse there.

- **Do not commit inside the block.** It would keep the drop of the triggers, so `append_only_lifted` puts them back and
  raises `ConfigurationError`; what you committed stays. To correct many rows in several transactions, open one block in
  each.
- **It needs the role that owns the tables**, the one your migrations run as. An app role with only `INSERT` and `SELECT`
  is refused by the database. See [Database roles](../deployment/configuration.md#database-roles-for-the-change-log).
- **On PostgreSQL, SQLite and SQL Server** an error in the block undoes what the block did and leaves the triggers as they
  were, and no other connection ever sees the table without them. Other connections wait for the table until the migration
  commits, so keep the block short on a busy one.
- **On MySQL and MariaDB** each trigger change commits by itself, so:
    - While the block is open, **other connections can change and delete rows too**. Stop the app's writes first if that
      matters.
    - What the migration wrote before the block is committed when the block starts, and the block's rows are committed
      when it ends. An error in the block undoes the block's rows and puts the triggers back.
    - **If the process dies inside the block**, the table is left without its triggers. Run `panther migration:create`: it
      finds what is missing. Then run `panther migration:run`, which puts it back. The new revision also runs on your
      other servers, which never lost them.
- **On a table without the triggers** it changes nothing, logs a warning and runs the block.

### Add a required column

A new field that existing rows need a value for takes the three steps of
[When one value will not do](../orm/migrations.md#when-one-value-will-not-do): add the column empty, fill it, require it. On
an append-only table, do the last two inside the block. For a `currency: str = field(max_length=3)`:

```python title="In upgrade(), after the line that adds the column with nullable=True"
    with append_only_lifted(op.get_bind(), "ledger_entries"):
        op.execute("UPDATE ledger_entries SET currency = 'NGN'")
        currency = sa.String(length=3)  # and the .with_variant(...) calls after it, copied from that line
        with op.batch_alter_table("ledger_entries") as entries:
            entries.alter_column("currency", existing_type=currency, nullable=False)
```

Add `from bast import append_only_lifted` to the imports at the top of the file, and copy all
of the type from the line that adds the column: a part of it is for MySQL, MariaDB and SQL Server, which would change the
column's text rules without it. On SQLite, keep these lines above the comment
`# Bast: on SQLite, restore the indexes and triggers of ledger_entries`.

**On SQLite, a `batch_alter_table` you write yourself outside the block loses the triggers**, with no error, because it
builds the table again. Put it inside the block. If one was lost, `panther migration:create` finds it missing and writes the
revision that puts it back.

### Rename the table

The triggers are named after the table. After a rename in a migration of your own, the table keeps those with the old name,
and `migration:create` adds a pair with the new one. `append_only_lifted` would then lift only the new pair. So drop the old
ones in the migration that renames the table, before the rename: `ledger_entries_bast_no_update`,
`ledger_entries_bast_no_delete`, on SQLite also `ledger_entries_bast_no_replace`, and on PostgreSQL the function
`ledger_entries_bast_append_only`. Then run `migration:create` for the new pair, and `migration:run`.

**The table is not protected between the two revisions**, nor after you roll both back. Deploy them together, with the app's
writes stopped. If you roll them back for good, put the old name back in the model, delete the two revision files (while they
are there, `migration:create` refuses), then run `migration:create` and `migration:run`.

## When a model stops being append-only

Inherit `Model` again and run `panther migration:create`. The revision drops the two triggers, and a warning says so, because
once it has run anyone can change and delete the rows. Rolling it back puts them back. Only the triggers Bast made are
dropped, never one from your own `Meta.triggers`. To keep one or both, name them in `Meta.external`: with
`external = ["ledger_entries_bast_no_delete"]`, rows can be changed but still not deleted. `append_only_lifted` puts both back, even on a table that kept
one: run `migration:create` and `migration:run` after a migration that uses it there.

## Turning organizations on

`panther organizations:backfill` gives every existing row its organization, append-only rows too. The migration it writes
drops the triggers for that and creates them again. On MySQL and MariaDB each of those steps commits by itself: stop the
app's writes first. If the migration stops with an error there, or its rollback does on SQLite, the table can be left without
its triggers: restore the [backup](add-organizations.md) you took before it.

## What append-only does not stop

Append-only protects rows from your app's mistakes. It does not prove that nobody changed them:

- **Whoever administers the database.** The role that owns the table can drop or disable a trigger, `TRUNCATE` the
  table or drop it, and a PostgreSQL superuser can turn triggers off for its session. Run the app as a role with only
  `SELECT` and `INSERT` on the table, as in
  [Database roles](../deployment/configuration.md#database-roles-for-the-change-log).
- **New rows.** Anyone who can insert can add a false row. Check who may create one in the model's
  [policy](../policies.md).
- **A foreign key you made by hand on MySQL or MariaDB.** One with `ON DELETE CASCADE` or `SET NULL` changes rows without
  firing a trigger.
- **`INSERT OR REPLACE` in raw SQL on SQLite.** One that repeats a saved row's id is refused. One that repeats another unique
  value replaces the saved row.

## See also

- [Soft delete and stamps](soft-delete-and-stamps.md), for rows that can be hidden and brought back.
- [Record changes in the change log](change-log.md), for a history of rows that do change.
- [Indexes, checks and triggers](../features/database.md#indexes-checks-and-triggers), for a trigger of your own.
