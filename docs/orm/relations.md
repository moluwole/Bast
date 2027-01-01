# Relations

After this page you can link models together, load what a record links to without a query per row, and choose what
happens to linked records when one is deleted.

## Link one model to another

Give a field another model as its type. Each note belongs to one notebook:

```python title="Model"
from bast import Model, field


class Notebook(Model):
    name: str = field(max_length=100)


class Note(Model):
    notebook: Notebook
    title: str = field(max_length=200)
```

Rows in `Notebook`:

| id | name |
|---|---|
| 1 | Home |
| 2 | Work |

Rows in `Note`:

| id | notebook_id | title |
|---|---|---|
| 1 | 1 | Groceries |
| 2 | 2 | Plan the week |
| 3 | 1 | Call the bank |

The table has a `notebook_id` column, with an index. Set the relation with a record, or set the column with an id:

```python title="Query"
work = await Notebook.find_or_fail(2)
note = Note(notebook=work, title="Write the report")
await note.save()
```

```python title="Response"
Note(id=4, notebook_id=2, title="Write the report")
```

```python title="Query"
note = Note(notebook_id=2, title="Write the report")
await note.save()
```

```python title="Response"
Note(id=4, notebook_id=2, title="Write the report")
```

A notebook you have made but not saved yet is saved together with the note.

!!! warning "SQLite does not check that the notebook exists"
    `Note(notebook_id=999, title="...")` is stored on SQLite, and refused with `InvalidInput` on PostgreSQL. Setting the
    relation with a record avoids this.

### Load the record it links to

A query for notes does not load their notebooks. Ask for one with `related()`:

<!-- statements: 2 -->
```python title="Query"
note = await Note.find_or_fail(1)
notebook = await note.related("notebook")
```

```python title="Response"
Notebook(id=1, name="Home")
```

Reading `note.notebook` without loading it is an error, so a query never runs without you asking:

```python title="Query"
note = await Note.find_or_fail(1)
notebook = note.notebook
```

```text title="Response"
RelationNotLoaded: Note.notebook is not loaded; relations load explicitly with `await obj.related("notebook")`, or for a whole list with `.with_related("notebook")` on the query
```

`related()` returns the record. It does not fill in `note.notebook`, so keep what it returns.

When you need only the id, use `note.notebook_id`. It is already there and costs nothing.

### Load them for a whole list

`related()` runs one query each time you call it. In a loop over 100 notes, that is 100 queries. Name the relation in the
query with `with_related()` instead, and read it as an attribute:

<!-- statements: 2 -->
```python title="Query"
notes = await Note.query().with_related("notebook").get()
result = [(note.title, note.notebook.name) for note in notes]
```

```python title="Response"
[("Groceries", "Home"), ("Plan the week", "Work"), ("Call the bank", "Home")]
```

It is two statements for three notes, and still two for a page of 100. For [the other side](#the-other-side-hasmany), such
as the notes of each notebook, it loads at most `MAX_PAGE_SIZE` (100) records for each parent.

It works with `get()`, `first()`, `first_or_fail()`, `paginate()` and `page()`. Name several relations in one call or in
several; they add up.

It gives what `related()` gives, with one exception, about records such as a `Membership` that name another organization:
the [reference](reference-queries.md#querywith_related) describes it.

GraphQL needs none of this: it loads related records the same way when a client asks for `notes { notebook { name } }` and
`Notebook` exposes `get` or `list`.

### When you change a link you loaded

Set `notebook_id` to another id, and the note forgets the notebook it had. Reading it is an error again, so you never read
the old one by mistake:

```python title="Query"
note = await Note.query().with_related("notebook").first_or_fail()
note.notebook_id = 2
await note.save()
notebook = note.notebook
```

```text title="Response"
RelationNotLoaded: Note.notebook is no longer loaded: its link was changed, or the record was used in a later context. Load it again with `await obj.related("notebook")`, or for a whole list with `.with_related("notebook")` on the query
```

Set the relation to a record instead, and both agree after `save()`:

```python title="Query"
note = await Note.query().with_related("notebook").first_or_fail()
note.notebook = await Notebook.find_or_fail(2)
await note.save()
result = (note.notebook_id, note.notebook.name)
```

```python title="Response"
(2, "Work")
```

Any other change made after the query does not show in what was loaded: run the query again to see it.

### When you save it in a later context

A script or a test can read a record in one [context](contexts.md) and save it in another. The record then forgets what
`with_related()` loaded:

```python title="Query"
from bast import context, system

async with context(actor=system("import"), org=None):
    note = await Note.query().with_related("notebook").first_or_fail()

async with context(actor=system("import"), org=None):
    note.title = "Food"
    await note.save()

notebook = note.notebook
```

```text title="Response"
RelationNotLoaded: Note.notebook is no longer loaded: ...
```

To use it there, load it again: `await note.related("notebook")` gives the notebook as this context reads it.

It is the same when you assign `note` to another record and save that one, and for a loaded list. `note.notebook_id` stays,
and a change you made to the loaded notebook without saving it is not written.

A record that you assigned yourself, with `note.notebook = notebook`, is not forgotten: it is saved with the note.

## The other side: `HasMany`

To go from a notebook to its notes, declare a `HasMany`. It adds no column. Bast finds the field on `Note` that points
back, so there must be exactly one:

```python title="Model"
from bast import HasMany, Model, field


class Notebook(Model):
    name: str = field(max_length=100)
    notes: HasMany["Note"]


class Note(Model):
    notebook: Notebook
    title: str = field(max_length=200)
```

Rows in `Notebook`:

| id | name |
|---|---|
| 1 | Home |

Rows in `Note`:

| id | notebook_id | title |
|---|---|---|
| 1 | 1 | Groceries |
| 2 | 1 | Call the bank |

`"Note"` is in quotes because the class is declared further down. From Python 3.14 the quotes are optional.

<!-- statements: 2 -->
```python title="Query"
home = await Notebook.find_or_fail(1)
notes = await home.related("notes")
```

```python title="Response"
[
    Note(id=1, notebook_id=1, title="Groceries"),
    Note(id=2, notebook_id=1, title="Call the bank"),
]
```

For several notebooks at once, name the relation in the query:

<!-- statements: 2 -->
```python title="Query"
notebooks = await Notebook.query().with_related("notes").get()
result = [(notebook.name, len(notebook.notes)) for notebook in notebooks]
```

```python title="Response"
[("Home", 2)]
```

!!! warning "Both give at most 100 records of a list"
    `related()` and `with_related()` give each notebook its first `MAX_PAGE_SIZE` (100) notes, in the order of their ids, and
    do not say that there are more. When there can be more, or when you want to
    filter or sort, use a query: `Note.where(notebook_id=home.id)`, with [`paginate()`](long-lists.md) for a long list. To
    count them, use [a total](totals.md#totals-per-related-record), not `len()`.

`notebook.notes` is for reading. To add a note, save one with its `notebook_id` set. `notebook.notes.append(...)` saves
nothing, and a type checker such as Pyright or mypy reports it.

## A link that may be empty

Add `| None`. This note may be in no notebook:

```python title="Model"
from bast import Model, field


class Notebook(Model):
    name: str = field(max_length=100)


class Note(Model):
    notebook: Notebook | None
    title: str = field(max_length=200)
```

Rows in `Notebook`:

| id | name |
|---|---|
| 1 | Home |

Rows in `Note`:

| id | notebook_id | title |
|---|---|---|
| 1 | 1 | Groceries |
| 2 | None | Holiday ideas |

```python title="Query"
notes = await Note.where(notebook_id=None).get()
```

```python title="Response"
[
    Note(id=2, notebook_id=None, title="Holiday ideas"),
]
```

`related("notebook")` returns `None` for this note, and so does `note.notebook` after `with_related("notebook")`.

`None` can also mean that there is a notebook this user [may not see](hidden-rows.md), or that is soft-deleted.
`note.notebook_id` still has its id then. Setting `note.notebook = None` and saving clears the link in both cases.
If you then set `note.notebook_id` before you save, that id is saved: the last one you set counts.

## A link to the same model

Write the class's own name in quotes. A notebook can be inside another:

```python title="Model"
from bast import HasMany, Model, field


class Notebook(Model):
    name: str = field(max_length=100)
    parent: "Notebook | None"
    children: HasMany["Notebook"]
```

Rows in `Notebook`:

| id | name | parent_id |
|---|---|---|
| 1 | Home | None |
| 2 | Recipes | 1 |
| 3 | Repairs | 1 |

```python title="Query"
home = await Notebook.find_or_fail(1)
inside = await home.related("children")
```

```python title="Response"
[
    Notebook(id=2, name="Recipes", parent_id=1),
    Notebook(id=3, name="Repairs", parent_id=1),
]
```

## Many to many

A note can have many tags, and a tag many notes. Bast has no special field for this. Declare a third model that links
the two:

```python title="Model"
from bast import HasMany, Index, Model, field


class Note(Model):
    title: str = field(max_length=200)
    tag_links: HasMany["NoteTag"]


class Tag(Model):
    name: str = field(max_length=50, unique=True)
    note_links: HasMany["NoteTag"]


class NoteTag(Model):
    note: Note = field(on_delete="cascade")
    tag: Tag = field(on_delete="cascade")

    class Meta:
        indexes = [Index("note_id", "tag_id", unique=True)]
```

Rows in `Note`:

| id | title |
|---|---|
| 1 | Groceries |
| 2 | Holiday ideas |
| 3 | Call the bank |

Rows in `Tag`:

| id | name |
|---|---|
| 1 | urgent |
| 2 | family |

Rows in `NoteTag`:

| id | note_id | tag_id |
|---|---|---|
| 1 | 1 | 2 |
| 2 | 2 | 2 |
| 3 | 3 | 1 |

The index stops the same tag from being put on a note twice, and `on_delete="cascade"` removes the link when the note or
the tag is deleted. To add a tag, save a link:

```python title="Query"
link = NoteTag(note_id=1, tag_id=1)
await link.save()
```

```python title="Response"
NoteTag(id=4, note_id=1, tag_id=1)
```

To find the notes with a tag, filter through both relations. Read it from the outside in: notes with a link to a tag
called family. It is one statement:

<!-- statements: 1 -->
```python title="Query"
family = Tag.where(name="family")
notes = await Note.where(tag_links=NoteTag.where(tag=family)).order_by("id").get()
```

```python title="Response"
[
    Note(id=1, title="Groceries"),
    Note(id=2, title="Holiday ideas"),
]
```

To find the tags on a note, go the other way:

<!-- statements: 1 -->
```python title="Query"
tags = await Tag.where(note_links=NoteTag.where(note_id=1)).get()
```

```python title="Response"
[
    Tag(id=2, name="family"),
]
```

To show the tags of every note in a list, load both relations. A dot leads from one to the next:

<!-- statements: 3 -->
```python title="Query"
notes = await Note.query().with_related("tag_links.tag").get()
result = {note.title: [link.tag.name for link in note.tag_links] for note in notes}
```

```python title="Response"
{"Groceries": ["family"], "Holiday ideas": ["family"], "Call the bank": ["urgent"]}
```

To take a tag off a note, delete the link. The note and the tag stay:

```python title="Query"
link = await NoteTag.where(note_id=1, tag_id=2).first_or_fail()
await link.delete()
left = await NoteTag.query().get()
```

```python title="Response"
[
    NoteTag(id=2, note_id=2, tag_id=2),
    NoteTag(id=3, note_id=3, tag_id=1),
]
```

## Delete a record others point at

By default, Bast refuses to delete a record while others point at it:

```python title="Model"
from bast import Model, field


class Notebook(Model):
    name: str = field(max_length=100)


class Note(Model):
    notebook: Notebook
    title: str = field(max_length=200)
```

Rows in `Notebook`:

| id | name |
|---|---|
| 1 | Home |

Rows in `Note`:

| id | notebook_id | title |
|---|---|---|
| 1 | 1 | Groceries |

```python title="Query"
home = await Notebook.find_or_fail(1)
await home.delete()
```

```text title="Response"
InvalidInput: This Notebook is still referenced by other records
```

Choose something else with `on_delete` on the field that points:

| `on_delete=` | When the notebook is deleted |
|---|---|
| not set, or `"restrict"` | Refused while a note is in it |
| `"cascade"` | Its notes are deleted too |
| `"set_null"` | Its notes stay, with no notebook. The link must allow `None` |

### Delete them too: `"cascade"`

```python title="Model"
from bast import Model, field


class Notebook(Model):
    name: str = field(max_length=100)


class Note(Model):
    notebook: Notebook = field(on_delete="cascade")
    title: str = field(max_length=200)
```

Rows in `Notebook`:

| id | name |
|---|---|
| 1 | Home |
| 2 | Work |

Rows in `Note`:

| id | notebook_id | title |
|---|---|---|
| 1 | 1 | Groceries |
| 2 | 2 | Plan the week |

```python title="Query"
home = await Notebook.find_or_fail(1)
await home.delete()
```

```python title="Response"
None
```

Rows in `Note` now:

| id | notebook_id | title |
|---|---|---|
| 2 | 2 | Plan the week |

### Keep them: `"set_null"`

```python title="Model"
from bast import Model, field


class Notebook(Model):
    name: str = field(max_length=100)


class Note(Model):
    notebook: Notebook | None = field(on_delete="set_null")
    title: str = field(max_length=200)
```

Rows in `Notebook`:

| id | name |
|---|---|
| 1 | Home |

Rows in `Note`:

| id | notebook_id | title |
|---|---|---|
| 1 | 1 | Groceries |

```python title="Query"
home = await Notebook.find_or_fail(1)
await home.delete()
```

```python title="Response"
None
```

Rows in `Note` now:

| id | notebook_id | title |
|---|---|---|
| 1 | None | Groceries |

The records changed this way get no audit entry and send no event. Only the one you deleted does. When that matters,
load them and change each one yourself before you delete.

[`on_delete` in detail](reference-fields.md#on_delete) has the rest: what each database does, organizations, and changing
it later.

## Common mistakes

**`"set_null"` on a link that must have a value.** Add `| None`:

```python title="Model"
from bast import Model, field


class Notebook(Model):
    name: str = field(max_length=100)


class Note(Model):
    notebook: Notebook = field(on_delete="set_null")
```

```text title="Error"
ConfigurationError: Note.notebook: on_delete='set_null' needs an optional belongs-to, which the reference can be cleared to: annotate it `Notebook | None`
```

**A `HasMany` with nothing pointing back.** The other model needs one field with this model as its type:

```python title="Model"
from bast import HasMany, Model, field


class Notebook(Model):
    notes: HasMany["Note"]


class Note(Model):
    title: str = field(max_length=200)
```

```text title="Error"
ConfigurationError: Notebook.notes: HasMany['Note'] needs exactly one belongs-to Notebook on Note (found none)
```

With two fields that point back, Bast cannot choose either. Leave the `HasMany` out, and use a query on the column you
mean.

**Filtering through a relation.** `Note.where(notebook__name="Home")` is an error. Pass a query of the other model:
`Note.where(notebook=Notebook.where(name="Home"))`. See [Filter by a relation](queries.md#filter-by-a-relation).

## Next

- [Reference: queries and records](reference-queries.md): every method in one place.
- [Linking to an organization's records](extending.md#link-a-member-to-some-of-an-organizations-records): when the app has
  organizations.
- [Soft delete](../how-to/soft-delete-and-stamps.md): hide records instead of deleting them.
