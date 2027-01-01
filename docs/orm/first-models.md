# Your first models

After this page you have a small app that stores notes in notebooks. You will declare two models, make their tables,
save records, read them back, change one and delete one.

You need Bast installed. See [Installation](../get-started/installation.md). The app uses SQLite, a database that is a
single file, so there is no server to set up.

## Declare the models

Make an empty folder and work inside it. Put the models in `models/notes.py`:

```python title="models/notes.py"
from datetime import date

from bast import Model, field


class Notebook(Model):
    name: str = field(max_length=100, unique=True)


class Note(Model):
    notebook: Notebook
    title: str = field(max_length=200)
    pinned: bool = False
    due: date | None = None
```

Each line with a type is a **field**, and becomes a column of the table:

- `title: str` is text. `field(max_length=200)` gives it a longest length.
- `unique=True` on a notebook's name means that no two notebooks can have the same name.
- `pinned: bool = False` has a default, so you may leave it out.
- `due: date | None = None` may have no value. Without `| None`, a field must have one.
- `notebook: Notebook` links each note to a notebook. The column is called `notebook_id` and holds the notebook's id.

You do not declare `id`, `created_at` or `updated_at`. Every model has them, and Bast fills them in.

## Make the app

The app says where the models are and which database to use:

```python title="app.py"
from bast import Bast, Settings

app = Bast(
    modules=["models"],
    features=["database"],
    settings=Settings(database_url="sqlite+aiosqlite:///notes.db"),
)
```

## Create the tables

A **migration** is a file that changes the database to match your models. Write one, then run it:

```sh
panther migration:create -m "notes"
panther migration:run
```

The first command compares your models with the database and writes a file under `migrations/versions/`. The second runs
it. The database is now a file called `notes.db`, with a `notebooks` table and a `notes` table. Do the same two steps
each time you change a model. [Add a field later](#add-a-field-later) shows the one case that needs more.

## Save records

Create an object, then `await` its `save()`:

```python title="add_notes.py"
import asyncio

import bast
from app import app  # building the app connects the database
from models.notes import Note, Notebook


async def main() -> None:
    async with bast.context(actor=bast.system("script"), org=None):
        home = Notebook(name="Home")
        await home.save()

        groceries = Note(notebook=home, title="Groceries", pinned=True)
        await groceries.save()
        ideas = Note(notebook=home, title="Holiday ideas")
        await ideas.save()

        print(home.id, home.name)
        print(groceries.id, groceries.title, groceries.notebook_id)
        print(ideas.id, ideas.title, ideas.pinned)


asyncio.run(main())
```

Run `python add_notes.py`:

```text title="Output"
1 Home
1 Groceries 1
2 Holiday ideas False
```

A record has no `id` until it is saved. `save()` adds the row, and the database gives it one.

Everything happens inside `bast.context`. [Contexts](#contexts) below says what that is for.

## Read them back

```python title="read_notes.py"
import asyncio

import bast
from app import app
from models.notes import Note


async def main() -> None:
    async with bast.context(actor=bast.system("script"), org=None):
        for note in await Note.query().get():
            print(note.id, note.title)

        pinned = await Note.where(pinned=True).get()
        print("Pinned:", [note.title for note in pinned])

        total = await Note.query().count()
        print("Total:", total)


asyncio.run(main())
```

Run `python read_notes.py`:

```text title="Output"
1 Groceries
2 Holiday ideas
Pinned: ['Groceries']
Total: 2
```

Print the fields you want to see. `print(note)` shows only something like `<models.notes.Note object at 0x10cefa030>`.

`Note.query()` means every note, and `Note.where(...)` means the notes that match. Neither reads anything until you
`await` a method such as `get()` or `count()`.

## Change one and delete one

```python title="change_notes.py"
import asyncio

import bast
from app import app
from models.notes import Note


async def main() -> None:
    async with bast.context(actor=bast.system("script"), org=None):
        note = await Note.find_or_fail(1)
        note.title = "Weekly shop"
        await note.save()

        ideas = await Note.where(title="Holiday ideas").first_or_fail()
        await ideas.delete()

        for note in await Note.query().get():
            print(note.id, note.title)


asyncio.run(main())
```

Run `python change_notes.py`:

```text title="Output"
1 Weekly shop
```

## Add a field later

You can add a field that may have no value, such as `color: str | None = None`, with the same two commands.

A field that must have a value needs one more step. The rows already in the table have no value for it, and a default in
Python is only for new records. Say you add `done: bool = False` to `Note`. `panther migration:create` warns you:

```text
WARNING: existing rows need a value for column notes.done: give it a database default or fill it in the revision
```

Before you run the migration, open the new file in `migrations/versions/` and add a `server_default`, the value for the
rows already there:

```diff
- batch_op.add_column(sa.Column('done', sa.Boolean(), nullable=False))
+ batch_op.add_column(sa.Column('done', sa.Boolean(), nullable=False, server_default=sa.false()))
```

For a number or a text, write the value as a string: `server_default="0"`. Then run `panther migration:run`.

If you ran it without this change, it failed with `Cannot add a NOT NULL column`, and nothing was changed. Edit the file
and run it again.

## Contexts

Every query and every save runs inside a **context**. It tells Bast who is asking, and for which organization, so that
Bast can decide which rows they may see. It also keeps your changes together: when the context ends without an error,
they are all stored, and if your code raises, none of them are.

Where the context comes from depends on where your code is.

### In a script

You open it yourself, as the three scripts above do:

- `actor` is who is asking. `bast.system("script")` is a trusted actor for your own scripts: the
  [scopes](../policies.md#scopes) that hide rows from a user do not apply to it.
- `org` is the organization to read from and write to, or `None` in an app without organizations.

!!! warning "Do not use `bast.system` to answer a user's request"
    A system actor skips the [scopes](../policies.md#scopes) that hide rows from a user, and has every role. Opening one in
    an action would show that user rows they may not see. Use the context Bast has opened.

### In an action

An [action](../actions.md) is one thing your API can do. Bast opens the context before it calls `handle`, with the user
who made the request, so you write the query and nothing else:

```python title="actions/pinned_notes.py"
from bast import Action, Context

from models.notes import Note


class PinnedNotes(Action):
    """The pinned notes."""

    policy = "public"
    mutates = False

    async def handle(self, ctx: Context) -> list[Note]:
        return await Note.where(pinned=True).limit(100).get()
```

Tell the app where to find it, by adding `actions` to `modules`:

```python title="app.py"
from bast import Bast, Settings

app = Bast(
    modules=["models", "actions"],
    features=["database"],
    settings=Settings(database_url="sqlite+aiosqlite:///notes.db"),
)
```

Start the app with `panther run`. In another terminal, call the action with
`curl -X POST localhost:8000/api/pinned-notes`. The records come back as JSON:

```http title="Request"
POST /api/pinned-notes
```

```json title="Answer"
[
  {
    "id": 1,
    "notebook_id": 1,
    "title": "Weekly shop",
    "pinned": true,
    "due": null,
    "created_at": "2026-03-01T09:00:00Z",
    "updated_at": "2026-03-01T09:05:00Z"
  }
]
```

- `policy = "public"` lets anyone call it, signed in or not. It is here to keep the example short.
  [Policies](../policies.md) shows how to choose who may.
- `mutates = False` says that the action only reads.
- The answer has every field that is not hidden, so also those you have added since, such as `done`.
- `limit(100)` caps the answer, so that nobody can make the server load a whole table.

### Anywhere else

A query outside a context raises an error:

```text
MissingContextError: No active Bast context; wrap the call in `async with context(...)`
```

The other pages of this section show only the query. Write it in an action, or inside `bast.context` in a script.

## Catch an error

A refused save raises `InvalidInput`. When it was the database that refused, the context cannot be used after that, so put
the `try` around the whole `async with`, not inside it. There is a notebook called "Home" already, and names are unique:

```python title="add_home_again.py"
import asyncio

import bast
from app import app
from bast import InvalidInput
from models.notes import Notebook


async def main() -> None:
    try:
        async with bast.context(actor=bast.system("script"), org=None):
            await Notebook(name="Home").save()
    except InvalidInput as error:
        print("Not saved:", error)


asyncio.run(main())
```

```text title="Output"
Not saved: This Notebook conflicts with existing data or is missing a required value
```

In an action, do not catch it. Bast stores nothing and gives the client a `422` answer.

## When something goes wrong

| You see | Do this |
|---|---|
| `no such table: notes` | Run `panther migration:create` and `panther migration:run` |
| `MissingContextError: No active Bast context` | Put the code inside `async with bast.context(...)` |
| `A model named 'Note' is already declared` | Two classes have the same name. Rename or remove one |
| `<coroutine object Query.get ...>`, or a warning that a coroutine `was never awaited` | Add `await` before the call |
| `This Notebook conflicts with existing data` when you run `add_notes.py` again | "Home" is saved already. To start again, delete `notes.db` and run `panther migration:run` |
| `Cannot add a NOT NULL column` | Give the rows already there a value: [Add a field later](#add-a-field-later) |

## Next

- [Fields](fields.md): every type and option a field can have.
- [Saving and deleting](saving.md): more on writing records.
- [Making queries](queries.md): more on finding them.
