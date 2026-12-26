# Migrations and databases

After this page you can change a model that is already in use without losing data, and you know what to do when a
change to the database stops half-way.

A **migration** is a file that changes the tables to match your models. Its `upgrade()` makes the change, and its
`downgrade()` takes it back. The files go in `migrations/versions/`. Commit them with your code, so that every copy of
the database gets the same changes in the same order.

The page follows one small app from its first table. Do the steps in order if you want to try them.

## Create, read, run, undo

```python title="app.py"
from bast import Bast, Settings

app = Bast(
    modules=["models"],
    features=["database"],
    settings=Settings(database_url="sqlite+aiosqlite:///notes.db"),
)
```

```python title="models/notes.py"
from bast import Model, field


class Note(Model):
    title: str = field(max_length=200)
```

**1. Create.** Bast compares your models with the database and writes the difference. The database is not changed yet:

```sh
panther migration:create -m "notes"
```

```text title="Output"
Created migrations/versions/..._notes.py
```

**2. Read.** Open the file. Look above all at what it drops. You may change it, as the sections below do.

**3. Run.** This runs every migration the database has not had yet:

```sh
panther migration:run
```

```text title="Output"
Migrated to head
```

**4. Undo**, if you need to. This takes back the latest one:

```sh
panther migration:rollback
```

Undoing the first migration drops the table and all its rows. Run it again to go on:

```sh
panther migration:run
```

The app needs some rows for what follows:

```python title="add_notes.py"
import asyncio

import bast
from app import app  # noqa: F401
from models.notes import Note


async def main() -> None:
    async with bast.context(actor=bast.system("add notes"), org=None):
        await Note(title="Groceries").save()
        await Note(title="Holiday ideas").save()


asyncio.run(main())
```

```sh
python add_notes.py
```

It prints nothing.

!!! warning "Never change a migration that has run elsewhere"
    A database remembers which migrations it has had, not what was in them. If you change one after your server or a
    colleague has run it, they do not get the change. Write a new migration.

## Add a field that may be empty

Add the field, then create and run. The notes already there get no color:

```python title="models/notes.py"
from bast import Model, field


class Note(Model):
    title: str = field(max_length=200)
    color: str | None = field(default=None, max_length=20)
```

```sh
panther migration:create -m "color"
panther migration:run
```

## Add a field that must have a value

The notes already there have no value for a new field that needs one. The default in your model is only for new
records:

```python title="models/notes.py"
from bast import Model, field


class Note(Model):
    title: str = field(max_length=200)
    color: str | None = field(default=None, max_length=20)
    done: bool = False
```

```sh
panther migration:create -m "done"
```

```text title="Output"
WARNING: existing rows need a value for column notes.done: give it a database default or fill it in the revision
```

Say in the migration what they get. Find the new column in `upgrade()` and add a `server_default`:

```diff
- sa.Column('done', sa.Boolean(), nullable=False)
+ sa.Column('done', sa.Boolean(), nullable=False, server_default=sa.false())
```

```sh
panther migration:run
```

For a number, or a `str` with a `max_length`, write the value in quotes: `server_default="0"`.

### When one value will not do

A `server_default` gives every row the same value, and MySQL refuses one for a `str` with no `max_length`. Then take
three steps in the migration: add the column without a value, fill it, and only then require it. Say each note gets a
body, which starts as a copy of its title:

```python title="models/notes.py"
from bast import Model, field


class Note(Model):
    title: str = field(max_length=200)
    color: str | None = field(default=None, max_length=20)
    done: bool = False
    body: str = ""
```

```sh
panther migration:create -m "body"
```

```text title="Output"
WARNING: existing rows need a value for column notes.body: give it a database default or fill it in the revision
```

**1.** In the line that adds the column, let it be empty for now:

```diff
- nullable=False
+ nullable=True
```

**2 and 3.** Fill it and require it. Where the lines go depends on the database you write the migration on:

- **On SQLite**, put them above the comment `# Bast: on SQLite, restore the indexes and triggers of notes`. Below it,
  SQLite would lose the table's triggers and some of its indexes, and not tell you.
- **On any other database**, that comment is not there. Put them at the end of `upgrade()`. Do not run that file on
  SQLite later if the table has triggers or an index on an expression, such as `Lower("title")`: nothing in it restores
  them.

```python title="migrations/versions/..._body.py, above # Bast: on SQLite, restore"
    op.execute("UPDATE notes SET body = title")
    body = (
        sa.Text()
        .with_variant(mysql.TEXT(charset="utf8mb4", collation="utf8mb4_bin"), "mysql", "mariadb")
        .with_variant(sa.NVARCHAR(collation="Latin1_General_100_CS_AS_SC"), "mssql")
    )
    with op.batch_alter_table("notes") as notes:
        notes.alter_column("body", existing_type=body, nullable=False)
```

This type is the one Bast wrote for `body`. For your own field, copy all of the type from the line that adds the
column. A shorter one can change how your database compares text.

```sh
panther migration:run
```

For a `UUID` that must differ in each row, see
[public ids for an existing table](../project/upgrading.md#public-ids-for-an-existing-table).

## Rename a field without losing its data

Bast cannot know that a new name is an old field. It sees one field gone and another one added:

```python title="models/notes.py"
from bast import Model, field


class Note(Model):
    name: str = field(max_length=200)
    color: str | None = field(default=None, max_length=20)
    done: bool = False
    body: str = ""
```

```sh
panther migration:create -m "rename title"
```

```text title="Output"
WARNING: this migration drops data: column notes.title
Review it before running `panther migration:run`.
WARNING: existing rows need a value for column notes.name: give it a database default or fill it in the revision
```

**Do not run it like this:** it would delete every title. The edit below settles both warnings. Replace both functions
in the file, and rename the column:

<!-- only: sqlite postgresql mysql mariadb -->
```python title="migrations/versions/..._rename_title.py"
def upgrade() -> None:
    op.execute("ALTER TABLE notes RENAME COLUMN title TO name")


def downgrade() -> None:
    op.execute("ALTER TABLE notes RENAME COLUMN name TO title")
```

SQL Server has its own way to write it:

<!-- only: mssql -->
```python title="migrations/versions/..._rename_title.py"
def upgrade() -> None:
    op.execute("EXEC sp_rename 'notes.title', 'name', 'COLUMN'")


def downgrade() -> None:
    op.execute("EXEC sp_rename 'notes.name', 'title', 'COLUMN'")
```

```sh
panther migration:run
```

After an edit like this, create once more. If you got it right, there is nothing left to change, and no file is
written:

```sh
panther migration:create
```

```text title="Output"
No changes detected
```

While you deploy, the old code still asks for `title`, and fails until the new code runs. If your app may not stop,
use two deploys: add `name`, copy the values and write both; then, when no old code is left, drop `title`.

## Add or remove an index or a rule

Change `Meta`, then create and run, as for a field. [Table settings](table-settings.md) explains both:

```python title="models/notes.py"
from bast import Check, Index, Model, field


class Note(Model):
    name: str = field(max_length=200)
    color: str | None = field(default=None, max_length=20)
    done: bool = False
    body: str = ""

    class Meta:
        indexes = [Index("color")]
        checks = [Check("name <> ''", name="name_given")]
```

```sh
panther migration:create -m "index and check"
panther migration:run
```

To remove one, take it out of `Meta` and do the same.

- **A new rule must be true for the rows already there.** If one row breaks it, the migration fails. The same goes for
  `unique=True`. Correct the rows first.
- **An index on a large table takes time to build.** Others may have to wait to write to the table meanwhile.
- If you change only the text of a `Check` and keep its name, Bast does not see it. Give the changed rule a new name.

## Change the data

A migration can also change rows. There is no command for an empty one, so add the statement to a migration you are
writing anyway. Here notes get a priority, and those that are done get the lowest:

```python title="models/notes.py"
from bast import Check, Index, Model, field


class Note(Model):
    name: str = field(max_length=200)
    color: str | None = field(default=None, max_length=20)
    done: bool = False
    body: str = ""
    priority: int | None = None

    class Meta:
        indexes = [Index("color")]
        checks = [Check("name <> ''", name="name_given")]
```

```sh
panther migration:create -m "priority"
```

Leave what Bast wrote as it is, however long, and add one line:

```python title="migrations/versions/..._priority.py, at the end of upgrade()"
    op.execute("UPDATE notes SET priority = 0 WHERE done = '1'")
```

```sh
panther migration:run
```

- Write SQL here, not `Note.query()`. A model is what your code says today. This file will still run in a year, on a
  new database, when the model has changed.
- SQL is not limited to one organization. It changes the rows of all of them.
- To change many rows of a live app slowly, use a [script](../how-to/scripts-and-seeds.md) after the migration.

## When a migration fails half-way

A migration can have several steps. What is left when the second one fails depends on the database:

| Database | The steps before the failure | What to do |
|---|---|---|
| PostgreSQL, SQL Server | are undone | Correct the file and run it again |
| MySQL, MariaDB, SQLite | **stay** | Take them back by hand, correct the file and run it again |

MySQL and MariaDB store each change to a table at once and cannot take it back. Bast warns you of this before each run
on them. On SQLite it gives no warning.

Here is a failure, and the way out of it. The app gets a due date, and the migration has a mistake in its second step
(`nmae`):

```python title="models/notes.py"
from datetime import date

from bast import Check, Index, Model, field


class Note(Model):
    name: str = field(max_length=200)
    color: str | None = field(default=None, max_length=20)
    done: bool = False
    body: str = ""
    priority: int | None = None
    due: date | None = None

    class Meta:
        indexes = [Index("color")]
        checks = [Check("name <> ''", name="name_given")]
```

```sh
panther migration:create -m "due"
```

The line you add has the mistake:

```python title="migrations/versions/..._due.py, at the end of upgrade()"
    op.execute("UPDATE notes SET due = '2027-01-01' WHERE nmae = 'Holiday ideas'")
```

```sh
panther migration:run
```

<!-- only: sqlite postgresql mssql -->
```text title="Error"
Error: Migration failed: ...nmae...
```

On MySQL and MariaDB, the warning comes first:

<!-- only: mysql mariadb -->
```text title="Error"
WARNING: ... commits each DDL statement: if this migration fails part-way, the tables are left half-migrated and Alembic cannot roll them back. Back up the database first.
Error: Migration failed: ...nmae...
```

**On PostgreSQL and SQL Server**, correct `nmae` and run it again. Nothing was kept.

**On MySQL, MariaDB and SQLite**, the `due` column is there, but the database does not count the migration as done. If
you only correct the mistake, the next run stops at the first step, with `Duplicate column name 'due'` (`duplicate
column name: due` on SQLite). So:

**1. Find what was kept.** Look at the table itself, for example with `sqlite3 notes.db ".schema notes"` or `SHOW CREATE
TABLE notes` on MySQL and MariaDB, and compare it with `upgrade()`. Here the new column is there.

- On MySQL and MariaDB, every change to a table above the failed step is kept. So are changes to rows, if a change to a
  table came after them.
- On SQLite, everything after the first change to rows is undone, and that change too.

**2. Take it back**, in the tool you use to talk to your database. For more than one step, begin with the last:

<!-- only: mysql mariadb sqlite -->
```sql
ALTER TABLE notes DROP COLUMN due;
```

**3. Correct the file:**

```diff
- nmae
+ name
```

**4. Run it again:**

```sh
panther migration:run
```

Do not use `migration:rollback` for this. It takes back the last migration that **finished**, which is the one before.

A dropped column or table cannot be taken back this way. Its data is gone, and only a backup has it. So:

- **Back up the database first**, on every database.
- **Try the migration on a copy**, on the same kind of database as your server.
- **Put one change in each migration.** If its only step fails, nothing is half done. Keep a change to rows apart from
  a change to a table where you can.

On SQLite a failed migration can also leave a table called `_alembic_tmp_notes`, and the next run stops with `table
_alembic_tmp_notes already exists`. It is a copy that was not finished. Look that `notes` still has its rows, then
drop the copy: `DROP TABLE _alembic_tmp_notes;`.

## Which database

Your models and queries are the same on each. These are the differences you may notice:

| | PostgreSQL | MySQL, MariaDB | SQL Server | SQLite |
|---|---|---|---|---|
| Good for | any app | any app | any app | trying things out, tests, one small server |
| Writes at the same time | yes | yes | yes | one at a time |
| A failed migration | undone | half stays | undone | half stays |
| A lock covers | the rows | the rows and the gaps between them | the rows | the whole database |
| A link to a record that does not exist | refused | refused | refused | [stored](relations.md) |

- **Develop on the database you deploy to**, at least before a release. SQLite forgives things that the others refuse.
  [Testing models](testing.md#run-the-tests-on-your-real-database) shows how to run your tests on it.
- A migration written on one database also runs on the others, unless you add SQL that only one of them knows. There are
  two exceptions. A changed [`on_delete`](reference-fields.md#on_delete) is left out when you write the migration on SQL
  Server. And undoing the removal of an index or a check works only on the kind of database you wrote it on.
- [Databases](../features/database.md) has the address to use for each, the versions, and every difference.

## The commands

| Command | What it does |
|---|---|
| `panther migration:create -m "..."` | Writes a migration for what changed in your models |
| `panther migration:run` | Runs those the database has not had |
| `panther migration:rollback` | Takes back the latest |
| `panther migration:reset` | Takes back all of them, and with them all data. It asks first |

## Next

- [Testing models](testing.md): try your models on the database you use in production.
- [Table settings](table-settings.md): indexes, rules and table names.
- [Commands](../cli/commands.md): every flag.
