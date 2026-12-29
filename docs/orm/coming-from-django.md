# Coming from Django

After this page you can write in Bast what you know how to write in Django, and you know the five places where the two
differ most.

This page was checked against the documentation of **Django 6.1**, in December 2026. A later Django may differ.

## One model in both

```python title="Django"
from django.db import models


class Notebook(models.Model):
    name = models.CharField(max_length=100, unique=True)


class Note(models.Model):
    notebook = models.ForeignKey(Notebook, on_delete=models.PROTECT)
    title = models.CharField(max_length=200)
    pinned = models.BooleanField(default=False)
    due = models.DateField(null=True, blank=True)
```

```python title="Model"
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

Rows in `Notebook`:

| id | name |
|---|---|
| 1 | Home |

Rows in `Note`:

| id | notebook_id | title | pinned | due |
|---|---|---|---|---|
| 1 | 1 | Groceries | True | None |
| 2 | 1 | Holiday ideas | False | None |

The type is the field. `| None` is `null=True`, and `= False` is the default. `created_at` and `updated_at` are there
without asking.

The same query in both:

```python title="Django"
notes = list(Note.objects.filter(pinned=True).order_by("-id")[:10])
```

```python title="Query"
notes = await Note.where(pinned=True).order_by("-id").limit(10).get()
```

```python title="Response"
[
    Note(id=1, notebook_id=1, title="Groceries", pinned=True, due=None),
]
```

## The five differences

### 1. A query runs only when you await it

A Django queryset runs by itself when you loop over it. A Bast query never does. End it with a call that runs it, such
as `get()`, and put `await` in front:

```python title="Query"
titles = [note.title for note in Note.where(pinned=True)]
```

```text title="Response"
TypeError: 'Query' object is not iterable
```

There is one form of each call, not two: `first()` in Bast is always awaited, where Django has `first()` and
`afirst()`.

### 2. A query needs a context, and a context is a transaction

In Django, each query is stored at once unless you open `atomic()`. In Bast every query is in a
[context](contexts.md), and a context is one transaction. An action has one already. So an action is stored completely
or not at all, without `atomic()`.

The context also says who is asking and for which organization, and Bast filters each query by it. In Django you write
that filter yourself, in a manager for example. See [What a query leaves out](hidden-rows.md).

### 3. A relation never loads by itself

`note.notebook` runs a query in Django the first time you read it. In Bast it is an error:

```python title="Query"
note = await Note.find_or_fail(1)
notebook = note.notebook
```

```text title="Response"
RelationNotLoaded: Note.notebook is not loaded; relations load explicitly with `await obj.related("notebook")`, or for a whole list with `.with_related("notebook")` on the query
```

Ask for it with `related()`:

```python title="Query"
note = await Note.find_or_fail(1)
notebook = await note.related("notebook")
```

```python title="Response"
Notebook(id=1, name="Home")
```

For a list, `with_related()` does the work of both `select_related()` and `prefetch_related()`:

<!-- statements: 2 -->
```python title="Query"
notes = await Note.query().order_by("id").with_related("notebook").get()
names = [note.notebook.name for note in notes]
```

```python title="Response"
["Home", "Home"]
```

See [Load them for a whole list](relations.md#load-them-for-a-whole-list).

### 4. `save()` checks the values

Django's `save()` does not call `full_clean()`, so a value outside the choices can be stored unless a form or your
code checks it first. Bast's `save()` checks each value it writes, and refuses a wrong one with `InvalidInput`:

```python title="Query"
await Note(notebook_id=1, title="A title that is far too long. " * 10).save()
```

```text title="Response"
InvalidInput: This Note has an invalid value: title
```

### 5. A filter on another model is a query of that model

`filter(notebook__name="Home")` reaches into another model with two underscores in Django. In Bast you pass a query of
the other model:

<!-- statements: 1 -->
```python title="Query"
notes = await Note.where(notebook=Notebook.where(name="Home")).order_by("id").get()
```

```python title="Response"
[
    Note(id=1, notebook_id=1, title="Groceries", pinned=True, due=None),
    Note(id=2, notebook_id=1, title="Holiday ideas", pinned=False, due=None),
]
```

## Find the call you know

### Models

| Django | Bast |
|---|---|
| `CharField(max_length=200)` | `str = field(max_length=200)` |
| `TextField()` | `str` |
| `IntegerField()`, `BigIntegerField()` | `int`, which holds 64 bits |
| `DecimalField(max_digits=10, decimal_places=2)` | `Decimal = field(max_digits=10, decimal_places=2)` |
| `BooleanField(default=False)` | `bool = False` |
| `DateTimeField()`, `DateField()`, `UUIDField()` | `datetime`, `date`, `UUID` |
| `JSONField()` | `dict[str, Any]` |
| `null=True` | `\| None` |
| `choices=...` | `Literal["draft", "final"]` |
| `auto_now_add=True`, `auto_now=True` | `created_at`, `updated_at`: every model has them |
| `ForeignKey(Notebook, on_delete=PROTECT)` | `notebook: Notebook` |
| `on_delete=CASCADE`, `on_delete=SET_NULL` | `field(on_delete="cascade")`, `field(on_delete="set_null")` |
| `related_name="notes"` | `notes: HasMany["Note"]` on `Notebook` |
| `Meta.db_table`, `Meta.indexes`, `Meta.constraints` | `Meta.table`, `Meta.indexes`, `Meta.checks` |
| `UniqueConstraint(fields=["a", "b"], name="...")` | `Index("a", "b", unique=True)` |
| `Meta.abstract = True` | `class Named(Model, abstract=True)` |
| A custom user model | [Fields added to `User`](extending.md#add-fields-to-user) |

In Django you must choose an `on_delete`. In Bast you may leave it out, and then a record that others point at cannot
be deleted.

### Queries

Put `await` in front of each Bast call here that ends in `get()`, `first()`, `count()` and so on.

| Django | Bast |
|---|---|
| `Note.objects.all()` | `Note.query().get()` |
| `Note.objects.filter(pinned=True)` | `Note.where(pinned=True).get()` |
| `Note.objects.get(pk=1)` | `Note.find_or_fail(1)`: raises `NotFound`, a `404` |
| `Note.objects.filter(pk=1).first()` | `Note.find(1)`: `None` when there is none |
| `order_by("-due", "id")` | the same |
| `order_by("notebook__name")` | [`order_by(Related("notebook", "name"))`](queries.md#sort-by-something-related), with `from bast import Related` |
| `annotate(n=Count("notes")).order_by("-n")` | [`order_by(-Related("notes", Count()))`](queries.md#sort-by-a-count-or-a-sum): it sorts, and does not add `n` to the records |
| `select_related("notebook")`, `prefetch_related("notes")` | [`with_related("notebook")`](relations.md#load-them-for-a-whole-list), `with_related("notes")`: dots, not two underscores, lead further, and a list holds at most 100 records for each parent |
| `[20:30]` | `.offset(20).limit(10)` |
| `Paginator` | [`page()`](long-lists.md#page-3-of-12-page), or [`paginate()`](long-lists.md#next-page-after-this-one-paginate) for long lists |
| `.count()` | the same |
| `.exists()` | `.first()`, and compare with `None` |
| `Q(a=1) \| Q(b=2)` | the same, with `from bast import Q` |
| `__gt`, `__gte`, `__lt`, `__lte`, `__in`, `__isnull` | the same |
| `__icontains` | `__contains`: it ignores upper and lower case |
| `aggregate(Sum("price"))` | the same, with a name: `aggregate(total=Sum("price"))`, and `from bast.models.aggregate import Sum` |
| `values("status").annotate(n=Count("id"))` | [`aggregate(by=...)`](totals.md#one-total-per-group) |
| `select_for_update()` | [`for_update()`](bulk-and-locks.md#take-turns-with-a-lock) |

### Saving

| Django | Bast |
|---|---|
| `Note.objects.create(title="Tea")` | `note = Note(title="Tea")`, then `await note.save()` |
| `note.save()`, `note.delete()` | `await note.save()`, `await note.delete()` |
| `filter(...).update(done=True)` | `await Note.where(...).update(done=True)` |
| `transaction.atomic()` | the context |
| `transaction.on_commit(send)` | [`ctx.emit(...)`](contexts.md#do-something-after-the-work-is-stored) |
| `makemigrations`, `migrate` | `panther migration:create`, `panther migration:run` |
| `TestCase` | a test that asks for [`bast_app`](testing.md#the-first-test) |

!!! warning "Set a field on a loaded record, and it is stored"
    In Django a change is lost if you do not call `save()`. In Bast a change to a record you loaded is written when
    the context ends, with or without `save()`. See [Change a record](saving.md#change-a-record).

## What Bast does not have

| Django | In Bast |
|---|---|
| `F("stock") - 1` | [Lock the record, change it, save it](bulk-and-locks.md#take-turns-with-a-lock) |
| `exclude()`, `~Q()` | Ask for what you do want: `pinned=False`, or `status__in=[...]` |
| `get_or_create()`, `update_or_create()` | [Look, then save](contexts.md#look-before-you-save) |
| `bulk_create()` | Save each one in a loop. It is one statement for each |
| `filter(...).delete()` | Load the records and delete each one |
| `ManyToManyField` | [A model for the link](relations.md#many-to-many) |
| `values()`, `only()`, `defer()` | A query loads whole records |
| Savepoints: an `atomic()` in an `atomic()` | [`ctx.session.begin_nested()`](contexts.md#try-something-and-go-on-if-it-is-refused) |
| `pre_save`, `post_save` signals | [Events](contexts.md#do-something-after-the-work-is-stored) that you raise yourself |
| Custom managers | A function that returns a query. For access rules, a [scope](hidden-rows.md#records-a-user-may-not-see) |
| Inheriting from a model with a table, proxy models | [Abstract models](extending.md#give-several-models-the-same-fields) only |
| `startswith`, `regex`, `year` and other lookups | [The lookups Bast has](lookups.md) |
| `RunPython` in a migration | [SQL in the migration](migrations.md#change-the-data) |

Two of them, side by side. "One less than now":

```python title="Model"
from bast import Model, field


class Product(Model):
    name: str = field(max_length=100, unique=True)
    stock: int = 0
```

Rows in `Product`:

| id | name | stock |
|---|---|---|
| 1 | Mug | 5 |

```python title="Django"
Product.objects.filter(pk=1).update(stock=F("stock") - 1)
```

```python title="Query"
product = await Product.where(id=1).for_update().first_or_fail()
product.stock -= 1
await product.save()
```

```python title="Response"
Product(id=1, name="Mug", stock=4)
```

"Find it, or make it":

```python title="Django"
product, created = Product.objects.get_or_create(name="Mug")
```

```python title="Query"
product = await Product.where(name="Mug").first()
if product is None:
    product = Product(name="Mug")
    await product.save()
```

```python title="Response"
Product(id=1, name="Mug", stock=5)
```

If two requests do this at the same moment, one of them is refused, as `name` is unique. Its client can try again.

## Next

- [Your first models](first-models.md): the whole path from a model to an answer, in one small app.
- [Queries](queries.md), [Saving and deleting](saving.md) and [Relations](relations.md) in full.
- [Every query call](reference-queries.md) and [every field](reference-fields.md), to look things up.
