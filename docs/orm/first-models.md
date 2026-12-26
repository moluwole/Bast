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
    name: str = field(max_length=100)


class Note(Model):
    notebook: Notebook
    title: str = field(max_length=200)
    pinned: bool = False
    due: date | None = None
```

Each line with a type is a **field**, and becomes a column of the table:

- `title: str` is text. `field(max_length=200)` gives it a longest length.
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
each time you change a model.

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

`bast.context` tells Bast who is doing the work: here, a script. When the block ends without an error, the changes are
kept. If it raises, none of them are. You need it in a script, but not in an [action](../actions.md), where Bast opens
it for you.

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

## When something goes wrong

| You see | Do this |
|---|---|
| `no such table: notes` | Run `panther migration:create` and `panther migration:run` |
| `MissingContextError: No active Bast context` | Put the code inside `async with bast.context(...)` |
| `A model named 'Note' is already declared` | Two classes have the same name. Rename or remove one |
| Nothing is printed, with a warning that a coroutine `was never awaited` | Add `await` before the call |

## Next

- [Fields](fields.md): every type and option a field can have.
- [Saving and deleting](saving.md): more on writing records.
- [Making queries](queries.md): more on finding them.
