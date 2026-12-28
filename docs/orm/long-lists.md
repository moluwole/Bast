# Long lists

After this page you can read a long list one page at a time, and choose between the two kinds of page Bast has.

`get()` loads every match, which is fine for ten notes and slow for a hundred thousand. Two methods load one page:

| Method | How you ask for the next page | It also tells you | Use it for |
|---|---|---|---|
| `paginate(first, after)` | "the next 25 after this one" | where the next page starts | feeds, "load more", exports, big tables |
| `page(number, size)` | "page 3" | how many records there are in all | screens that show "page 3 of 12" |

## Next page after this one: `paginate()`

```python title="Model"
from bast import Model, field


class Note(Model):
    title: str = field(max_length=200)
```

Rows in `Note`:

| id | title |
|---|---|
| 1 | Groceries |
| 2 | Holiday ideas |
| 3 | Call the bank |
| 4 | Book a table |
| 5 | Plan the week |

Ask for the `first` two:

<!-- statements: 1 -->
```python title="Query"
page = await Note.query().paginate(first=2)
```

```python title="Response"
Page(
    items=[
        Note(id=1, title="Groceries"),
        Note(id=2, title="Holiday ideas"),
    ],
    next_cursor="...",
)
```

`items` are the records. `next_cursor` is a short text that marks where this page stopped. Pass it as `after` to get the
next page:

<!-- statements: 2 -->
```python title="Query"
page = await Note.query().paginate(first=2)
page = await Note.query().paginate(first=2, after=page.next_cursor)
```

```python title="Response"
Page(
    items=[
        Note(id=3, title="Call the bank"),
        Note(id=4, title="Book a table"),
    ],
    next_cursor="...",
)
```

On the last page, `next_cursor` is `None`. To read everything, keep going until then. Only one page is loaded at a time:

<!-- statements: 3 -->
```python title="Query"
titles = []
cursor = None
while True:
    page = await Note.query().paginate(first=2, after=cursor)
    titles += [note.title for note in page.items]
    cursor = page.next_cursor
    if cursor is None:
        break
titles = sorted(titles)
```

```python title="Response"
["Book a table", "Call the bank", "Groceries", "Holiday ideas", "Plan the week"]
```

- Filters and `order_by()` work as usual. Use the same ones for every page. Bast does not always notice
  a change, and you would then get the wrong records.
- `first` is 25 when you leave it out, and never more than 100. A larger number gives you 100. The settings
  `DEFAULT_PAGE_SIZE` and `MAX_PAGE_SIZE` change both.
- `limit()` and `offset()` on the query are ignored.
- Do not read or build a cursor yourself. What is inside may change.
- A cursor holds the values you sort by, and anyone can read them unless the model, or one a sort leads
  to, has a [public id](../models.md#public-ids). So `paginate()` refuses to sort by a
  [`hidden`](reference-fields.md#hidden) field, with `ConfigurationError`. `page()` has no cursor, and accepts one.
- Bast cannot know that your action leaves a field out of its own result. If the field is not `hidden` and you sort by it,
  its value is still in the cursor.
- You can [sort by something related](queries.md#sort-by-something-related), but not by the `Sum` of a `float` field: two
  reads can add floats up to slightly different results. Use a `Decimal` field, or `page()`.
- A total changes when the records it adds up change. If that happens between two pages, a record can be skipped or come
  back twice, as it can when you sort by any field that changes.
- Sort by short text. A cursor for a model with a public id, or one sorted by a link to such a model, is refused above
  4,096 characters.

## Page 3 of 12: `page()`

```python title="Model"
from bast import Model, field


class Note(Model):
    title: str = field(max_length=200)
```

Rows in `Note`:

| id | title |
|---|---|
| 1 | Groceries |
| 2 | Holiday ideas |
| 3 | Call the bank |
| 4 | Book a table |
| 5 | Plan the week |

<!-- statements: 2 -->
```python title="Query"
page = await Note.query().order_by("title").page(number=2, size=2)
```

```python title="Response"
OffsetPage(
    items=[
        Note(id=1, title="Groceries"),
        Note(id=2, title="Holiday ideas"),
    ],
    total_count=5,
    page=2,
    page_size=2,
    has_next_page=True,
)
```

`total_count` counts every match, not only this page. It takes a second statement.

Numbers start at 1. A page after the last one is not an error. It has no items, and the count is still right:

```python title="Query"
page = await Note.query().page(number=9, size=2)
```

```python title="Response"
OffsetPage(items=[], total_count=5, page=9, page_size=2, has_next_page=False)
```

`size` is 25 when you leave it out. More than 100 is refused, not cut down to 100, because the caller works out the page
numbers from the size:

```python title="Query"
page = await Note.query().page(number=1, size=500)
```

```text title="Response"
InvalidInput: page_size must be at most 100 (max_page_size)
```

## Which to choose

| | `paginate()` | `page()` |
|---|---|---|
| Statements | 1 | 2 |
| Cost of a page far into the list | the same as the first | grows, because the database reads every row it skips |
| A record is added or removed while someone reads | nothing is shown twice or missed | the pages shift, so a record can be shown twice or missed |
| Jump to any page | no | yes |
| Total | no | yes |

Use `paginate()` unless people need page numbers or a total.

## Turn a page of records into something else

`map()` gives you the same page with each record replaced by what your function returns. The cursor or the total stays:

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

<!-- statements: 3 -->
```python title="Query"
page = await Note.query().page(number=1, size=2)
notebooks = await Notebook.where(id__in=[note.notebook_id for note in page.items]).get()
names = {notebook.id: notebook.name for notebook in notebooks}
rows = page.map(lambda note: {"title": note.title, "notebook": names[note.notebook_id]})
```

```python title="Response"
OffsetPage(
    items=[
        {"title": "Groceries", "notebook": "Home"},
        {"title": "Plan the week", "notebook": "Work"},
    ],
    total_count=3,
    page=1,
    page_size=2,
    has_next_page=True,
)
```

The function must be a plain one, not an `async def`. Load what the rows need first, in one query, as the notebooks are
here. An action can return such a page: see [A page of rows](../how-to/rest-and-graphql.md#a-page-of-rows).

## Choose how the API pages a list

When a model [exposes](../models.md#exposing-a-model-over-the-api) `list`, that list uses cursors. Set
`Meta.pagination` to use page numbers instead:

```python title="Model"
from bast import Model, field


class Note(Model):
    title: str = field(max_length=200)

    class Meta:
        expose = ["list", "get"]
        pagination = "offset"  # "cursor" is the default
```

REST then takes `GET /api/notes?page=2&page_size=25`, and answers:

```json
{"items": [], "total_count": 60, "page": 2, "page_size": 25, "has_next_page": true}
```

An MCP tool takes `{"page": 2, "page_size": 25}`. GraphQL takes
`notes(page: 2, pageSize: 25) { items { id } totalCount page pageSize hasNextPage }`, and the type is `NoteOffsetPage`.
Its `totalCount` is an `Int`, so it needs fewer than 2,147,483,648 matches.

A model's list pages one way, never both. With `"offset"`, a model that exposes `list` may not have a field called `page`
or `page_size`. With `"cursor"`, it may not have one called `first` or `after`. The app stops with a
`ConfigurationError`.

## Common mistakes

```python title="Model"
from bast import Model, field


class Note(Model):
    title: str = field(max_length=200)
```

Rows in `Note`:

| id | title |
|---|---|
| 1 | Groceries |
| 2 | Holiday ideas |
| 3 | Call the bank |

**Changing the order between pages.** A cursor works only for the filters and the order it was made with. Sometimes Bast can tell, as
here. When it cannot, you get the wrong records and no error:

```python title="Query"
page = await Note.query().paginate(first=2)
page = await Note.query().order_by("title").paginate(first=2, after=page.next_cursor)
```

```text title="Response"
InvalidInput: Invalid cursor
```

**Counting from 0.** The first page is number 1:

```python title="Query"
page = await Note.query().page(number=0)
```

```text title="Response"
InvalidInput: page must be a positive integer
```

**Using `offset()` with a number from a user.** Unlike `page()`, `offset()` accepts any number, and a large one makes
the database read that many rows. Use `page()`.

## Next

- [Counts and totals](totals.md): numbers instead of records.
- [Performance](../architecture/performance.md#paging): what paging costs, measured.
- [REST and GraphQL](../how-to/rest-and-graphql.md): how clients ask for pages.
