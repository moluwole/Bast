# Testing models

After this page you can test your models on a real database that is emptied for every test, make the records a test
needs in one line, and run the same tests on the database you use in production.

The page builds one small app and its tests. It needs Bast's test tools: `pip install "bast[sqlite,testing]"`.

## The app

A test needs an app that it can build itself, with a database of its own. So make the app in a function that takes the
settings:

```python title="app.py"
from bast import Bast, Settings


def create_app(settings: Settings | None = None) -> Bast:
    return Bast(modules=["models"], features=["database"], settings=settings)


app = create_app()
```

```python title="models/notes.py"
from bast import Model, field


class Notebook(Model):
    name: str = field(max_length=100, unique=True)


class Note(Model):
    notebook: Notebook
    title: str = field(max_length=200)
    pinned: bool = False
```

## Set up the tests

`panther new` writes these two files for you. In an older project, add them once:

```ini title="pytest.ini"
[pytest]
asyncio_mode = auto
asyncio_default_fixture_loop_scope = function
pythonpath = .
testpaths = tests
```

```python title="tests/conftest.py"
import os

os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///:memory:"
os.environ["APP_KEY"] = "a-key-for-the-tests-of-at-least-32-bytes"
os.environ["APP_ENV"] = "test"

pytest_plugins = ["bast.testing.pytest"]
```

The last line loads Bast's test tools. The lines above it make sure that a test never opens your real database.

## The first test

Ask for `bast_app`, by naming it as a parameter of the test. It gives the test a new app and empty tables. (pytest calls
such a parameter a **fixture**.) Then open a context and use your models as you would
in a script:

```python title="tests/test_notes.py"
import bast
from bast import Bast

from models.notes import Note, Notebook


async def test_a_note_starts_unpinned(bast_app: Bast) -> None:
    async with bast.context(actor=bast.system("test"), org=None):
        home = Notebook(name="Home")
        await home.save()
        await Note(notebook=home, title="Groceries").save()

    async with bast.context(actor=bast.system("test"), org=None):
        note = await Note.where(title="Groceries").first_or_fail()
        assert note.pinned is False
        assert note.notebook_id == home.id
```

```sh
python -m pytest
```

```text title="Output"
...1 passed in ...
```

- **Save in one context, and check in another.** The second one reads what was stored. In the same context you may get
  back the object you still have in memory.
- **Every test starts with empty tables**, and ids start at 1 again. Tests cannot disturb each other.
- **The tables come from your models**, not from your migrations. Test a migration by running it on a copy.
- Import your models at the top of the file, not in a test.

## Make records in one line

Most tests need records they do not care about. A **factory** fills in the fields, and the test names only what
matters:

```python title="tests/factories.py"
from bast.testing import Factory, Sequence, SubFactory

from models.notes import Note, Notebook


class NotebookFactory(Factory[Notebook]):
    name = Sequence(lambda n: f"Notebook {n}")


class NoteFactory(Factory[Note]):
    notebook = SubFactory(NotebookFactory)
    title = Sequence(lambda n: f"Note {n}")
```

`Sequence` counts 1, 2, 3, so that unique names do not clash. `SubFactory` makes the notebook that a note needs.

```python title="tests/test_pinned.py"
import bast
from bast import Bast

from models.notes import Note
from tests.factories import NotebookFactory, NoteFactory


async def test_only_pinned_notes_are_found(bast_app: Bast) -> None:
    work = await NotebookFactory.create(name="Work")
    await NoteFactory.create(notebook=work, title="Plan the week", pinned=True)
    await NoteFactory.create_batch(3, notebook=work)

    async with bast.context(actor=bast.system("test"), org=None):
        pinned = await Note.where(pinned=True).get()
        assert [note.title for note in pinned] == ["Plan the week"]
        assert await Note.where(notebook_id=work.id).count() == 4


def test_a_title_in_memory() -> None:
    note = NoteFactory.build(title="Groceries")
    assert note.title == "Groceries"
```

- `create()` saves a record and gives it back. It opens its own context, so call it outside yours.
- `create_batch(3)` makes three.
- `build()` does not save, so that test needs no database.

[Factories](../testing/factories.md) has every kind of default.

## Test that something is refused

Put `pytest.raises` around the **whole context**. The database's refusal ends the context, as [Contexts, transactions
and errors](contexts.md#a-refusal-by-the-database) explains:

```python title="tests/test_refusals.py"
import bast
import pytest
from bast import Bast, InvalidInput

from models.notes import Notebook
from tests.factories import NotebookFactory, NoteFactory


async def test_two_notebooks_cannot_share_a_name(bast_app: Bast) -> None:
    await NotebookFactory.create(name="Home")

    with pytest.raises(InvalidInput):
        async with bast.context(actor=bast.system("test"), org=None):
            await Notebook(name="Home").save()

    async with bast.context(actor=bast.system("test"), org=None):
        assert await Notebook.query().count() == 1


async def test_a_notebook_with_notes_cannot_be_deleted(bast_app: Bast) -> None:
    note = await NoteFactory.create()

    with pytest.raises(InvalidInput):
        async with bast.context(actor=bast.system("test"), org=None):
            notebook = await Notebook.find_or_fail(note.notebook_id)
            await notebook.delete()
```

```sh
python -m pytest
```

```text title="Output"
...5 passed in ...
```

Test the rules that you wrote: your `unique=True`, your `Check`, what happens on delete. You need not test that Bast
can save a record.

## Test that organizations stay apart

If your app has the [`organizations`](../features/organizations.md) feature, this is the test to have. It needs
one more install, `pip install "bast[auth]"`. Turn the feature on:

```python title="app.py"
from bast import Bast, Settings


def create_app(settings: Settings | None = None) -> Bast:
    return Bast(modules=["models"], features=["database", "auth", "organizations"], settings=settings)


app = create_app()
```

Every notebook now belongs to an organization, so give the factory one with `org=`. The `client` fixture makes the
organizations:

```python title="tests/test_isolation.py"
import bast
from bast.testing import TestClient

from models.notes import Notebook
from tests.factories import NotebookFactory


async def test_an_organization_sees_only_its_own_notebooks(client: TestClient) -> None:
    acme = await client.orgs.create("Acme")
    globex = await client.orgs.create("Globex")
    secret = await NotebookFactory.create(org=acme, name="Secret plan")

    async with bast.context(actor=bast.system("test"), org=globex.id):
        assert await Notebook.find(secret.id) is None
        assert await Notebook.query().count() == 0

    async with bast.context(actor=bast.system("test"), org=acme.id):
        assert await Notebook.query().count() == 1
```

```sh
python -m pytest tests/test_isolation.py
```

```text title="Output"
...1 passed in ...
```

The tests above this one now need an organization too. Ask for `client` in place of `bast_app`, make an organization,
and name it each time. The first test becomes:

```python title="tests/test_notes.py"
import bast
from bast.testing import TestClient

from models.notes import Note, Notebook


async def test_a_note_starts_unpinned(client: TestClient) -> None:
    acme = await client.orgs.create("Acme")
    async with bast.context(actor=bast.system("test"), org=acme.id):
        home = Notebook(name="Home")
        await home.save()
        await Note(notebook=home, title="Groceries").save()

    async with bast.context(actor=bast.system("test"), org=acme.id):
        note = await Note.where(title="Groceries").first_or_fail()
        assert note.pinned is False
```

```sh
python -m pytest tests/test_notes.py
```

```text title="Output"
...1 passed in ...
```

A factory takes it as `NoteFactory.create(org=acme)`.

A [scope](hidden-rows.md#records-a-user-may-not-see) applies to users, not to the system. To test one, open the
context as a user: `bast.context(actor=bast.Actor(type="user", id="1"), org=None)`. To test who may call an action,
use [the client](../testing/auth-and-tenancy.md).

## Run the tests on your real database

The tests above run on SQLite, which is quick and needs no server. Before you release, run them on the kind of
database you deploy to. Make an empty database for it and give its address:

```sh
BAST_TEST_DATABASE_URL="postgresql+asyncpg://postgres:secret@localhost/shop_test" python -m pytest
```

!!! warning "This database is emptied"
    The tests delete everything in it. So its name must have the word `test` in it, as `shop_test` does, or Bast
    refuses to start. Never give the address of a database you want to keep.

SQLite cannot show you these:

| | What you only see on your real database |
|---|---|
| **Two at once** | SQLite lets one write at a time. Two requests that change the same record, a deadlock, or `skip_locked` behave otherwise elsewhere |
| **Links between tables** | SQLite does not check that the other record exists. `Note(notebook_id=999)` is stored there, and refused on the others |
| **Long decimals** | SQLite keeps a `Decimal` exact only up to about 15 digits |
| **SQL of your own** | A `Check`, a trigger or a migration with your own SQL may be right on one database and an error on another |
| **Migrations** | How long they take, and what stays when one fails. See [Migrations and databases](migrations.md#when-a-migration-fails-half-way) |

If your tests run by themselves for each change, let them run on both.

## Next

- [Testing a Bast app](../testing/index.md): every fixture, and calling your actions as a client would.
- [Factories](../testing/factories.md) and [auth, policies and tenancy](../testing/auth-and-tenancy.md).
- [Coming from Django](coming-from-django.md), if you know Django's models.
