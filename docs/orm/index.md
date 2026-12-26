# Models and data

This section teaches you to store and read data with Bast. You need to know Python. You do not need to know Bast, SQL
or another framework's data layer.

A **model** is a Python class that describes one kind of thing your app stores, such as a note. Bast makes a database
table for it, and gives you methods to save records and find them again. A **record** is one object of that class, and
one row of the table.

Here is a model, a query, and what comes back:

```python title="Model"
from bast import Model, field


class Note(Model):
    title: str = field(max_length=200)
    pinned: bool = False
```

Rows in `Note`:

| id | title | pinned |
|---|---|---|
| 1 | Groceries | True |
| 2 | Holiday ideas | False |

```python title="Query"
notes = await Note.where(pinned=True).get()
```

```python title="Response"
[
    Note(id=1, title="Groceries", pinned=True),
]
```

Most examples in this section have these parts: the model, the rows in its table, the query, and the response. A record
in a response is written with its field values, to show you what is in it. `print(note)` does not look like that: print the
fields you want, such as `note.title`. Every record also has `created_at` and `updated_at`, left out to keep the
examples short.

## One rule to know first

Every query and every save runs inside a **context**, which tells Bast who is asking. In an [action](../actions.md), Bast
has already opened one, so you write the query and nothing else. In a script, you open it yourself with `bast.context`.
Without a context, a query raises `MissingContextError`. [Contexts](first-models.md#contexts) shows both.

## The pages

Read them in order, or go to the one you need.

| Page | After it, you can |
|---|---|
| [Your first models](first-models.md) | make a small app that stores notes, and read them back |
| [Fields](fields.md) | choose the type and the options of each field |
| [Table settings](table-settings.md) | name the table, add indexes, and set rules the database keeps |
| [Saving and deleting](saving.md) | create, change and delete records |
| [Making queries](queries.md) | find records: filter, sort, limit and count them |
| [Lookups](lookups.md) | filter by greater than, one of a list, part of a text, or no value |
| [Long lists](long-lists.md) | read a big table a page at a time |
| [Counts and totals](totals.md) | count, add up and average, for the whole table or per group |
| [Relations](relations.md) | link models together, and load what they link to |
| [Changing many rows, and locks](bulk-and-locks.md) | change many records with one call, and stop two people from changing one at once |
| [Contexts, transactions and errors](contexts.md) | say when a change is stored, what an error undoes, and when you can go on |
| [What a query leaves out](hidden-rows.md) | explain why a query did not return a row that is in the table |
| [Sharing and extending models](extending.md) | give several models the same fields, and add your own to `User` |
| [Migrations and databases](migrations.md) | change a table that is in use without losing data |
| [Testing models](testing.md) | test your models on an empty database, and on the one you use in production |
| [Coming from Django](coming-from-django.md) | write in Bast what you know how to write in Django |

To look something up:

- [Reference: fields and `Meta`](reference-fields.md) lists every field type, field option and table setting.
- [Reference: queries and records](reference-queries.md) lists every lookup and method.

## Next

- [Your first models](first-models.md): make an app and store something in it.
- [Known limitations](../limitations.md): what Bast does not do yet.
