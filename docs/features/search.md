# Search

The `search` feature gives you **full-text search** of your models, on the app's own database. A model says
which of its fields are searched, how much each one weighs, and which fields a search may filter and count by.
`Model.search()` then finds its records by the words in them, ranked, with a snippet around the words that
matched. `search()` does the same across several models at once.

A search is scoped as `list` is: organization first, then the caller's policy scopes. It never shows a record the
caller could not list. The index is kept in step with your writes in the same transaction, so a record is
searchable as soon as it commits, and a rollback takes its entry away with it.

## Turning it on

```python
# config/app.py
features = ["database", "search"]
```

Needs: `database`. No install extra. Then write the migration that creates the search tables, and run it:

```sh
panther search:migration
panther migration:run
```

The search tables are not models, and autogenerate cannot write their full-text indexes, so
[`panther search:migration`](../cli/commands.md#searchmigration) writes their migration for you. Until it has run,
an app on the `database` backend refuses to start: `The search tables are missing: run 'panther search:migration'
then 'panther migration:run'`.

With `search` off, nothing of it is imported: no listener, no table, no query.

## Settings

- `SEARCH_BACKEND`: `database` (the default; the database's own full-text search), `memory` (this process only:
  tests, development; a change is searchable once it commits), or a backend a package installs. It wins over
  `backend` in `config/search.py`. An unknown name stops startup with an error that lists the installed ones.
- `config/search.py` may set `backend` and `language`. `language` is `english` by default; the others are `simple`,
  `danish`, `dutch`, `finnish`, `french`, `german`, `hungarian`, `italian`, `norwegian`, `portuguese`, `romanian`,
  `russian`, `spanish`, `swedish` and `turkish`. Any other name stops startup with an error that lists them.
  [Each database](#per-database) does something different with it.

```python
# config/search.py
backend = "database"
language = "english"
```

## Declaring what is searched

Add `search` to the model's `Meta`:

```python
# models.py
from typing import Literal

from bast import Model, field


class Customer(Model):
    name: str = field(max_length=200)


class Contract(Model):
    title: str = field(max_length=200)
    body: str
    status: Literal["draft", "signed"] = "draft"
    customer: Customer

    class Meta:
        search = {
            "text": {"title": 3, "body": 1},       # the fields searched, with their weights
            "filters": ["status", "customer"],     # exact filters, as list's
            "facets": ["status", "customer"],      # counted per value
        }
```

- `text` names the fields searched: a dict of field to weight, or a list when they all weigh the same
  (`"text": ["title", "body"]`). Each must be a `str` field (`str | None` too). Weights are positive whole numbers,
  at most 4 different ones; a match in a field that weighs more ranks higher.
- `filters` are fields a search may narrow by, exactly as `list` filters by them. A belongs-to relation is named by
  the relation (`customer`) or its column (`customer_id`).
- `facets` are fields a search may count its matches by. A facet is a `Literal`, `bool` or `int` field, or a
  belongs-to relation: fields with few values to group by.

The declaration is checked when the class is defined. A mistake is a `ConfigurationError` that names it:

- A **hidden** field can never be searched, filtered or counted: `'password_hash' is a hidden field, and a hidden
  field can never be searched`.
- A field that is not a `str` cannot be in `text`: `'status' is not a text (str) field`.
- A filter or facet may not be called `q`, `first`, `after`, `facets` or `across_organizations`, the parameters of
  `Model.search`: `'first' shadows a parameter of Model.search (across_organizations, after, facets, first, q); it cannot be a search filter or facet`.
- `Model.search` itself reserves the name `search`: no model can have a field called `search`
  (`Note.search: 'search' is reserved by Bast`).

A model's entries are built when its records are written. After you change a model's `Meta.search`, run
`panther search:reindex`: records saved before keep the entries of the old declaration until you do. The app warns
at startup, naming the command, about a model whose declaration changed and about one never reindexed (on the
`database` backend; another backend keeps no record of the declaration, so it cannot warn).

**Taking a field out of `Meta.search`, or making it `hidden`, does not take its text out of the index.** Until the
reindex runs, the text of that field in every entry built before is still matched, and still quoted in snippets to
anyone who can see the record. When a field leaves search because its text should not be found, run
`panther search:reindex` as you deploy the change, before the app serves searches with it. On a backend other than
`database`, do the same after you add an `organization_id` or a belongs-to `Organization` to a searchable global model, or
turn `organizations` on: a search in one organization does not find an entry built before.

## Searching a model

`Model.search` runs in the current context, like any query, so call it in an action's `handle`, a job, or
`bast.context(...)`:

<!-- skip: next "needs a built app with the search feature on" -->
```python
page = await Contract.search("late fee", status="signed", facets=True)

for hit in page.hits:
    print(hit.record.title, hit.snippet, hit.matches)

page.facets        # {"status": {"signed": 15}, "customer": {"1": 9, "4": 6}}
page.next_cursor   # pass it as after= for the next page; None on the last
```

Its parameters:

| Parameter | Meaning |
|---|---|
| `q` | The search text: 1 to 200 characters (after stripping), at most 32 words and phrases |
| `first` | How many hits per page: `DEFAULT_PAGE_SIZE` when left out, at most `MAX_PAGE_SIZE` |
| `after` | The `next_cursor` of the page before |
| `facets` | `True` for every declared facet, a list of some of them, or `False` (the default) for none |
| `across_organizations` | `True` to search every organization's rows of a global model whose rows belong to one (see [Scoping](#scoping)). `False` by default |
| any other name | A declared filter, such as `status="signed"`. `None` is no filter, as with `list` |

A filter or facet that is not declared, a filter value of the wrong type, or a cursor that is not one, is
`InvalidInput` naming it. With the `search` feature off, or on a model with no `Meta.search`, the call raises
`ConfigurationError`.

`Model.search` checks no policy itself: the action that calls it has its own. What it can find is the set `list`
would show the caller (see [Scoping](#scoping)).

### The search text

The caller's text is never a database's search syntax. Bast reads only words (runs of letters, digits and
underscores with at least one letter or digit: `under_score` is one word, `_` none) and `"quoted phrases"`, and hands
them to the database as bound values:

- **Every word and every phrase must match.** `late fee` finds records with both words, anywhere in the searched
  fields; `"late fee"` finds the two words next to each other, in that order.
- Everything else is a separator, engine operators included: `late AND -fee*` is the three words `late`, `and` and
  `fee`. An unclosed quote is ignored, and its text read as plain words.
- Case does not matter for most letters. The words reach the database as typed, and it folds them the way it folds
  the text it stores, so a word typed as it is written is always found, on every database: `Straße`, `İstanbul`,
  `ﬁnance`. A few letters do not fold alike across case everywhere (see [Per database](#per-database)).
- A text with no word in it (`!!!`, `***`, `_`) is `InvalidInput`: `The search text is not usable: Use at least one
  letter or digit` (details key `q`). So is an empty one, one over 200 characters, or one with over 32 words and
  phrases.

### What a page holds

`Model.search` returns a `SearchPage`:

- `hits`: the matches, best first. **A hit is one record**: a `SearchHit` with the `record`, its `score`, a
  `snippet` and the `matches` in it. The score orders the hits of one search; it means nothing compared across
  searches or databases.
- `snippet` is about 30 words of the record's searched text, around the place with the most matched words, with `…`
  where text was cut. Bast cuts it the same way on every database, from the record's own text. It holds no markup:
  `matches` are the `(start, end)` character offsets of the matched words in it, for you to highlight. `source` is
  `""` and `passage` is `0`: they name the record's own fields.
- A snippet reads only the first **20,000 characters** of each text (what PostgreSQL indexes), and the database
  sends no more of it, so a page of long bodies costs what a page of short ones does. When the words matched lie
  past that point, or the database matched a stem Bast does not see (`fees` for `fee`), the snippet is the text's
  first words, with no `matches`.
- A word that only starts with a query word of 4 or more letters is marked too (`contractor` for `contract`), as
  stemming databases match it. On MySQL, MariaDB and SQL Server, which do not stem, such a mark can fall on a word
  the database did not match; the hit itself is right.
- `facets`: for each facet asked for, how many matched records have each value. They count the results after the
  filters, the same set the hits come from: with `status="signed"`, the `status` facet has only `"signed"`. The
  values are text: `"true"` or `"false"` for a bool, the record's id for a belongs-to, under the relation's name
  (`customer`). Each facet has at most **50 values**, the most frequent first; records with no value are not counted.
- `next_cursor`: the cursor of the next page, or `None` on the last.

**There is no total.** An exact count would cost a second full-text query on every search, so a page tells you
only whether there is more. A search goes at most **1,000 hits** deep: past that there is no next page, and a
cursor further than that is refused.

A cursor belongs to its search. Reused with another text, other filters, other facets or another `across_organizations`, it is `InvalidInput`:
`Invalid cursor: This cursor belongs to a different search` (details key `after`).

## Searching several models

`search()` searches several models in one call and merges their hits:

<!-- skip: next "needs a built app with the search feature on" -->
```python
from bast.search import search

results = await search("late fee", in_=[Contract, Note], limit=10)
for hit in results.hits:
    print(hit.model, hit.record, hit.snippet)
```

Import it from `bast.search`: `bast` does not export it. Each model is searched with `Model.search`, with its own
scoping and ranking, and the lists are merged by **reciprocal rank fusion**: the hit at rank `r` in its model scores
`1 / (60 + r)`, so the best hit of each model comes before the second best of any. Ties go to the model listed first
in `in_`. A `CrossHit` has the `model` (its name), the `record`, the fused `score`, and the `snippet`, `matches`,
`source` and `passage` of its `SearchHit`.

`across_organizations=True` works as on `Model.search`, for the models it concerns.

`limit` is 10 by default and at most `MAX_PAGE_SIZE`. There is no cursor. An empty `in_` or a `limit` out of range
is `InvalidInput`; a model with no `Meta.search` is `ConfigurationError`.

## Scoping

Every search path is built on the model's scoped query, the one `list` uses: the organization first (with
`organizations` on), then every policy list scope, then the search's filters. The hits, the records loaded for them
and the facet counts all come from that same set, so a search never shows, or counts, a record the caller could not
list. A system actor skips the policy scopes, as it does for `list`; it never skips the organization.

**A [global model whose rows belong to an organization](../actions.md#records-that-belong-to-an-organization)** is searched in
the caller's organization too, as its generated `list` is. Rows of no organization are left out, and a call that names no
organization is refused with `organization_required`. Where nothing is refused, the search finds nothing: in a `public`
action, which runs in no organization whoever calls it, in an action with `needs_organization = False`, and in a job or a
script with no organization. To search every organization's rows, say so:

<!-- skip: next "needs a built app with the search feature on" -->
```python
page = await Listing.search("bicycle", published=True, across_organizations=True)
```

Your action then decides who may call it. The policy scopes still apply, and a tenant model stays in its own organization
whatever you pass.

!!! warning "Name each filter yourself"
    Never pass a client's dictionary on as `**filters`: a client could add `across_organizations` to it. Take each filter
    as an input of your action, and pass it by name.

On the `database` backend this is one statement: the scoped query joined to the search entries. A backend other
than `database` keeps its own index: what it finds is loaded again through the scoped query, and a hit the caller
may not see is dropped. A page can then come back shorter than `first`. It carries a cursor only when a further hit
the caller may see was found. A page reads at most **500 candidates** past where it starts (or `first + 1`, for a
larger page), whatever `first` is; past that the page ends, with no cursor, so a search of a word that many hidden
records hold can come back short, or empty, though visible records hold it too.

**On such a backend, the shape of a page can reveal hidden records.** A caller who knows a visible record holds a
word, and sees a page come back short or empty without it, learns that more than 500 records they cannot see hold
the word too and rank above it. A caller who knows many visible records that hold the word, and rank below the
hidden ones (their own notes, say), learns more: hidden candidates use up the 500 a page reads and the 1,000 a search
reads in all, so the number of hits, on one page or on all of them, can give the exact number of hidden records. With
100 such notes and `first=100`, 420 hidden records give 80 hits, 450 give 50 and 470 give 30. The budget does not
depend on `first` up to 499, but raising `MAX_PAGE_SIZE` past 499 lets `first` move it again (a page reads
`first + 1` candidates when that is more). How long the search takes is a second, rougher signal of how many hidden
records it read. This stays inside the caller's organization: the driver reads only its partition or, for a global model
whose rows belong to an organization, only the entries of the caller's.
The `database` backend filters in the database, so its pages never come back short this way. Weigh it before you put a
scoped model on an external backend.

Such a backend's cursor counts the candidates the scopes hid as well as the hits, so it is **sealed** with a key
derived from `APP_KEY` (AES-GCM, with the `cryptography` package): it reads as nothing, and a changed one is refused.
So such a backend needs `APP_KEY` (at least 32 bytes) and the `cryptography` package: the app does not start
without them. Such a backend counts facets in its own index, which holds every record, so a model
that declares both `facets` and a policy scope stops startup on it, and a search asking for its facets is refused
if a scope is registered after startup. A search of a global model whose rows belong to an organization is refused its facets
there too, unless it passes `across_organizations=True` to count every organization's.

A search does work in proportion to what it matches: every matching entry in the caller's scope is ranked before the
page is cut, and each facet asked for runs the match again. Put a [rate limit](rate-limiting.md) on an action that
searches, and a statement timeout on the database, so one broad query cannot hold it.

## Keeping the index in step

On the `database` backend a record's entry is written in the same transaction as the record: when it is created,
updated (only when a searched field changed: a change to other fields writes nothing) or deleted. A rollback takes
the entry away with the record. A record whose searched fields are all empty has no entry, and is never a hit. On
`memory`, the changes reach the index once the context commits.

Bast sees only the writes it makes. **Raw SQL leaves the index stale**: a row your own SQL inserts, changes or
deletes is not searched as it now is. So does an ORM bulk `insert`, `update` or `delete` statement on a searchable
model; Bast logs a warning naming the command. `Query.update()` doesn't: it refuses values a search entry holds
([Updating many rows at once](../orm/bulk-and-locks.md#change-every-match)). After such writes, and after you change a model's `Meta.search`,
rebuild the entries:

```sh
panther search:reindex                     # every searchable model
panther search:reindex Contract            # one model
panther search:reindex Contract --organization 3
```

It runs as the system actor `search:reindex`, 500 records at a time. With the `jobs` feature on Redis it queues the
`search.reindex` job on the `search` queue (run `panther worker --queue search`); otherwise it runs in the command,
with progress lines. See [`search:reindex`](../cli/commands.md#searchreindex).

It is safe to run on a live app. Each batch locks the records it reads until it commits, so an edit made meanwhile
waits for it and then writes its own entry (on SQLite the batch holds the database's write lock instead). On
`memory` with SQLite, an edit that commits between the read and the index can still lose to the older text until the
record is saved again. Each batch is the next 500 records by id (in the one organization, with `--organization`), so a
reindex costs what its records cost. A job that fails and is retried resumes after the last record its committed
batches rebuilt, so records deleted in between make it skip nothing. It rebuilds the records up to the last id
there was when it was queued; a record created after that is indexed as it is saved. On `memory` (an index with no list of what it holds) the reindex first removes each
model's entries up to the highest id there was when it was queued (of its records, or of the entries the index
held), so the entry of a record your own SQL deleted goes too, even the newest or the last one, and one of a record
saved since stays; a retried job does not remove them again.

## Per database

Search runs on each supported database's own full-text search. They differ, and Bast does not hide it:

| | PostgreSQL | MySQL, MariaDB | SQL Server | SQLite |
|---|---|---|---|---|
| Stemming (`fees` finds `fee`) | yes, in `language` | none | none (`language` picks the word breaker) | English only (`porter`) |
| Words never indexed | stopwords | stopwords, and words under 3 characters | none | none |
| A query of only stopwords | no hits | no hits | matches like any word | matches like any word |
| A change is searchable | at commit | at commit | a moment after commit | at commit |

- **PostgreSQL** indexes the first **20,000 characters** of each weight class (the text of the fields that share a
  weight). The entry keeps all of the text, but a word past that point of a very long body is not found. This keeps
  every write under PostgreSQL's 1 MB limit for a search document. `simple` stems nothing and drops no stopwords.
- **MySQL and MariaDB** stem nothing, and never index InnoDB's stopwords (`the`, `of`, `about`, ...) or words under
  3 characters (`innodb_ft_min_token_size`). Such a word never stops a match: `the fee` finds what `fee` finds. A
  query of only such words finds nothing, and never errors. A free-text `str` field (no `max_length`) is a `TEXT`
  column there, which holds 64 KB; the search entries are `LONGTEXT`, so search keeps whatever the record holds.
- **SQL Server** needs its **Full-Text Search** component (`mssql-server-fts` on Linux; Azure SQL has it). Without
  it, startup stops: `SQL Server's Full-Text Search component is not installed`. SQL Server fills its full-text index
  **in the background**: a change is searchable a moment after it commits, not at once. Its index has no stoplist,
  so a stopword matches like any other word.
- **SQLite** uses FTS5, with the `porter` stemmer for English and none for the other languages. It indexes every
  word, stopwords included.
- **A quoted phrase can span two fields** on PostgreSQL, MySQL and MariaDB: with the title `alpha` and the body
  `zebra crossing`, `"alpha zebra"` finds the record (the fields of an entry are searched as one text, a line
  apart). On SQL Server and SQLite it does not. The snippet then marks the phrase's words in one field only.
- **CJK text is not split into words** on any database: Chinese, Japanese and Korean text without spaces is one
  long word to every engine, so `日本語` does not find `日本語のテキスト`.
- **Letters that fold differently across case**: SQL Server does not match `İstanbul` with `istanbul` or
  `ISTANBUL` (nor the reverse), nor `Straße` with `STRAẞE`; PostgreSQL does not match a final sigma with the other
  (`ΣΑΣ` with `σας`). Typed as it is stored, each is found.
- **Full-width Latin letters** (`ａｌｐｈａ`) find `alpha` on MySQL, MariaDB and SQL Server, whose collation or word
  breaker unifies them; not on PostgreSQL 16 or SQLite.

A query of only stopwords never errors, on any database: it finds nothing on PostgreSQL, MySQL and MariaDB, and the
records with those words on SQL Server and SQLite.

Changing `language` changes the index: run `panther search:migration` again (or with `--language NAME`). It writes a
migration that rebuilds only the full-text index in the new language, keeping every entry.

## Testing

On SQL Server a change is searchable a moment after its commit, so a test that writes and then searches waits for
the index first, with `wait_for_full_text` from `bast.testing.database`. It returns at once on every other database:

<!-- skip: next "needs a built app with the search feature on" -->
```python
from bast.testing.database import wait_for_full_text

async with bast.context(actor=bast.system("test"), org=None):
    await Contract(title="Late fee policy", body="A late fee applies.", customer=acme).save()
async with bast.context(actor=bast.system("test"), org=None) as ctx:
    await wait_for_full_text(ctx.session)
    page = await Contract.search("late fee")
```

It raises `AssertionError` when the index is still filling after 30 seconds.

## Backends

A backend other than `database` keeps its own index (see [Scoping](#scoping) for what that changes).

A package adds a backend by naming a driver factory in the `bast.search.drivers` entry-point group (or calling
`bast.search.drivers.register_driver`), and proves it with the driver test suite:

```python
from bast.testing.search import DriverSuite


class TestMyBackend(DriverSuite):
    backend = "mine"
```

The API is in the [search reference](../reference/search.md).
