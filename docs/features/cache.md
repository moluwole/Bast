# Cache

The `cache` feature gives you **a cache that keeps one organization's entries apart from another's**. You
store and read values by key, remember the result of a slow computation, count things, and drop entries by
tag. You can also declare that a read action's result is cached, and REST `get` and `list` answers carry
an `ETag` so a client can ask "has it changed?" and get a `304`.

Use it for work that is slow and read often: a report, a total, a lookup against another service. It is not
a database and not a general Redis client. A cached value may be gone at any time, so the code must work
without it.

The point of the feature is the key. A cache you write by hand is easy to get wrong: a key that forgets
the organization shows one customer another customer's data. Here the safe key is the default one. See
[Scopes](#scopes).

## Turning it on

```python
# config/app.py
features = ["database", "auth", "organizations", "cache"]
```

Needs: nothing in `features`. With `CACHE_STORE=redis` (the default) it needs `REDIS_URL` and
`pip install "Bast[cache]"`. With `CACHE_STORE=memory` it needs neither, but each process has its own cache
and its own invalidation ([The memory store](#the-memory-store)).

```sh
export CACHE_STORE=redis
export REDIS_URL=redis://localhost:6379/0
```

Without `REDIS_URL`, start-up stops with `'cache' needs REDIS_URL (or CACHE_STORE=memory): set it in the
environment or .env`. Without the extra, it stops with the usual `needs: pip install 'Bast[cache]'` message.

Set `APP_KEY` (at least 32 bytes). Bast puts a digest of an action's inputs into its cache key, and keys
that digest with a key derived from `APP_KEY`. Without it the digest is unkeyed, the app logs a warning at
start-up, and anyone who can read the store could check a guess against it, a short secret input included.

## A basic example

```python
from bast.cache import cache


async def monthly_total(ctx):
    return await cache.remember(
        "monthly-total",
        lambda: compute_total(ctx),   # runs only on a miss; may be sync or async
        ttl=300,
        tags=("orders",),
    )
```

The first call computes the value and stores it for 300 seconds. Later calls, in the same organization,
return the stored value. When an order is saved in that organization, the entry is dropped and the next call
computes it again ([Tags and invalidation](#tags-and-invalidation)).

`cache` is the object in `bast.cache`. It is not imported from `bast` itself. It needs a context (an action,
a job, or a `bast.context(...)` block): outside one it raises `MissingContextError`.

## The API

Every method is `async`. Keys are non-empty strings of at most 512 characters. A `ttl` is required, in
seconds, and must be above 0: there are no entries that live forever.

| Call | Does | Answers |
|---|---|---|
| `await cache.get(key)` | Reads a value. | The value, or `None` (missing, expired, invalidated, or the store is down). |
| `await cache.set(key, value, ttl=60, tags=())` | Stores a value. | `True` if stored. `False` if it was over the [size cap](#what-can-be-stored) or the store is down. |
| `await cache.delete(key)` | Removes a key. | `True` if it was there. |
| `await cache.remember(key, compute, ttl=60, tags=())` | The stored value, or `compute()`'s, stored. | The value. See [Remember](#remember). |
| `await cache.increment(key, by=1, ttl=60)` | Adds to a counter, atomically. A new counter starts at 0 and expires after `ttl`. | The new count, or `None` if the store is down. |
| `await cache.invalidate("orders", ...)` | Drops every entry with any of these tags. | `True` if the store took it. |

`increment` raises `TypeError` if the key holds something that is not a counter. A counter cannot have tags.

`tags` is a tuple or list of strings and Models (a Model stands for its plural, `orders`). A bare string,
`tags="orders"`, is refused with a `TypeError`: write `tags=("orders",)`. A tag is 1 to 200 characters.

What `get` and `remember` return is always the JSON form of the value, on a miss as on a hit
([below](#what-can-be-stored)).

### Remember

`remember` is the call to use for a computed value. It does three things `get` then `set` does not:

- **One computation at a time.** While one caller computes a missing value, the other callers in the process
  wait for it instead of computing the same thing. If the one computing fails or is cancelled, the first
  waiter takes over.
- **Across processes, with Redis.** The process that starts computing takes a lock in the store. The others
  poll every 50 milliseconds until the value lands or the lock lapses after `CACHE_LOCK_TIMEOUT` (10 seconds
  by default), and then compute it themselves. A lock never makes a call fail: the worst case is that two
  processes compute the same value.
- **Reads the tags before computing.** A write that commits while `compute` runs is not lost: the entry is
  stored stamped with the tag as it was before, so it is already out of date and the next call computes it
  again.

A waiter can receive a value that was started just before a write it saw commit. That value is returned to
it, but never stored over a newer one. If `compute` raises, the error reaches the caller and nothing is stored.

### Named stores

`cache.store("local")` uses the store named `local` instead of the default. The views [compose](#scopes):
`cache.store("local").for_caller()`. An unknown name raises a `ConfigurationError` that lists the defined ones.

## Scopes

A scope decides whose entries a key can reach. Three exist.

| Scope | How you get it | Key belongs to |
|---|---|---|
| organization (the default) | `cache` | the organization of the context. With no organization, one shared "no organization" scope. |
| caller | `cache.for_caller()` | the organization **and** the caller: the actor's type, id and roles. |
| across organizations | `cache.across_organizations()` | nobody in particular: every organization sees the same entry. |

```python
await cache.set("report", data, ttl=60)                      # this organization
await cache.for_caller().set("inbox", data, ttl=60)          # this caller, in this organization
await cache.across_organizations().set("rates", data, ttl=3600)   # every organization
```

Organization 2 never reads an entry organization 1 wrote with `cache`, even with the same key. The scope is
part of the stored key and no key you write can spell another scope's: a key such as `"o:2:report"` is just
a key inside your own scope.

`for_caller()` is for anything that differs by who asks. The caller scope uses the roles too, so a user whose
roles change reads a new entry, not the old one.

`across_organizations()` is the opt-out, and it is spelled out on purpose. Put a call to it in a
code review and it is easy to find with a search. Use it only for data that belongs to no organization: an
exchange rate, a public catalogue. It is also the only scope that works outside a context. A caller scope
cannot also be across organizations, and Bast raises a `ConfigurationError` if you ask for both.

## What can be stored

**Values are JSON.** A value goes through the same conversion Bast uses for REST answers, so what comes back
is the JSON form: a tuple comes back as a list, a `Decimal` as a string, a Model as a
dict. Nothing is pickled: a person who can write to Redis cannot make your app run code by writing a value.

**A Model's hidden fields are never stored.** A Model is stored as its output form, which has no hidden field
([Models](../models.md)), and a model you read back is a plain dict without it. Other
classes are different: a `TypedDict` or a `NamedTuple` is stored with the values it hides or masks, and so are some Pydantic
models and dataclasses. Store only values that may be read. See
[where no type names the class](../limitations.md#where-no-type-names-the-class).

**Secrets are refused.** A `SecretStr` or `SecretBytes` in a value raises a `TypeError` and nothing is
stored. Cache the result of using a secret, not the secret.

**There is a size cap.** A value whose encoded form is over `CACHE_MAX_VALUE_BYTES` (1 MiB by default) is not
stored. `set` answers `False`, `remember` returns the computed value anyway, and a warning is logged with the
size (never the key or the value).

**A key and a tag have limits.** A key over 512 characters or a tag over 200 raises a `ValueError`.

## Tags and invalidation

A tag names what an entry depends on. Invalidating the tag makes every entry that carries it a miss.

### How a model's writes invalidate

With `database` on, the cache watches what each context writes through the ORM. When the context commits,
the tag of every model it wrote is invalidated: `orders` for `Order`. This covers actions, `bast.context(...)`
blocks and jobs, and it happens before the context returns, so whoever wrote reads their own write. A
rollback invalidates nothing. A job's [`ctx.chunks`](jobs.md) loop commits each chunk, and each chunk's
writes are invalidated as it commits, so a later chunk that fails leaves no committed write cached.

- A write to a row of a tenant model drops that organization's entries with the tag.
- A write to a global model, and an ORM bulk `insert`, `update` or `delete` statement (the organizations it
  touched are not known), drop the tag in every organization.
- **Raw SQL is not seen.** Text you run with `text(...)` is not tied to a model. After it, invalidate by hand
  (below). Neither are rows the database changes by itself: an `ON DELETE CASCADE`, or a trigger.

### Tags you add

On an action, `invalidates` names tags to drop in the action's organization once it commits:

```python
class ImportOrders(Action):
    policy = "orders.import"
    invalidates = ("orders", "order-totals")   # strings, or Models for their plural
```

In your own code, `await cache.invalidate("orders")` drops the tag in the current organization, and
`await cache.across_organizations().invalidate("orders")` drops it in every organization.

A model's tag is its plural. String tags share that namespace on purpose: `"orders"` and `Order` are the
same tag.

### Tokens, and entries shared across organizations

Each tag has a random token, and an entry records the tokens of its tags when it is stored. A read is a hit
only if every token is still current. Invalidating a tag replaces its token. Tokens are kept for 30 days;
when one expires the old entries become misses, never stale hits.

Where a token lives is what keeps organizations apart. There are three kinds, written `o:`, `g:` and `a:` in
the stored keys:

| Token | Meaning | Recorded by | Replaced by |
|---|---|---|---|
| `o:{org}` | the tag in one organization | entries in that organization's scope | an invalidation in that organization |
| `g` | the tag, global | every entry (organization and across) | an invalidation across organizations |
| `a` | the tag, in any organization | entries across organizations | an invalidation in any organization |

So a write in organization 1 drops organization 1's entries with that tag, and every entry shared across
organizations with that tag, because that entry may hold organization 1's rows. It leaves organization 2's
own entries alone.

The consequence: **a busy tenant model churns the entries you share across organizations.** If an
`across_organizations()` entry is tagged `orders` and any organization saves an order, the entry is dropped.
Shared entries are best for data that is not tagged with a busy model. A string tag that no model writes
(`"exchange-rates"`, invalidated by hand) does not have this problem.

### `set` with tags

`set(..., tags=...)` stamps the tags as they are **when `set` runs**. It cannot know when you computed the
value. If a write commits while you compute, the value you then `set` is served until its TTL. For a value
computed from tagged data, use `remember`, which reads the tags before it computes.

## Caching an action

Declare `cached` on an action that only reads:

```python
from bast import Action
from bast.cache import Cached


class OrderStats(Action):
    policy = "orders.stats"
    mutates = False
    cached = Cached(ttl=60, tags=(Order, Customer))

    async def handle(self, ctx: Context) -> Stats:
        ...
```

On a call, Bast validates the input, opens the context, loads the records in the caller's organization and
**checks the policy**. Only then does it look in the cache instead of running `handle`. **The policy runs
on every call**, hit or miss: a caller who is refused is refused whatever is stored.

The entry is keyed by the action, its inputs, the organization and the caller (type, id and roles). Two
callers never share an entry, even with the same inputs. That keeps the result correct, and it also means the
hit rate depends on how often the same caller repeats the same call.

| `Cached(...)` | Default | Meaning |
|---|---|---|
| `ttl` | required | Seconds the result is kept. Above 0. |
| `tags` | the action's models | What drops it: strings or Models. By default, the action's resource and its record parameters. A write to them drops the result. |
| `store` | `CACHE_STORE` | A store named in `config/cache.py`. |
| `http_max_age` | `0` | For REST: seconds a client may reuse the answer without asking ([HTTP caching](#http-caching)). |
| `public` | `False` | For REST: let shared caches keep the answer. Only for a `"public"` policy. |

The app stops at start-up, with a `ConfigurationError` that names the action, if `cached` is on a mutating
action (`mutates` is true), on an action that takes an `Upload`, has a `ttl` of 0 or less, or has `public=True`
without a `"public"` policy. Only a successful result is cached. An error never is.

The input is digested into the key, with every field as it was given: a field you hide from output, or a
secret, still tells two calls apart. Only the keyed digest reaches the store.

**Access decided inside `handle` is frozen for the TTL** unless every model it reads to decide is in `tags`.
The policy runs on every call, but a filter your handler applies does not: if `documents.list` shows only the
documents shared with the caller by reading `DocumentShare`, a deleted share bumps `document_shares`, not
`documents`, and the caller keeps the cached list until the TTL. Name both:
`Cached(ttl=300, tags=(Document, DocumentShare))`. Put access decisions in the policy where you can.

### Models: `Meta.cached`

A model's generated `list` and `get` are cached with `Meta.cached`:

```python
class Order(Model):
    ...

    class Meta:
        expose = ["list", "get", "create", "update"]
        cached = Cached(ttl=30)                    # list and get
        # cached = {"list": Cached(ttl=30)}        # or name the operations
```

Only `list` and `get` can be cached, and each must be in `expose`. **Caching `get` rarely pays.** The record
is loaded for the policy before the cache is asked, so a hit on a `get` skips no database read, only the render
of one record, and on Redis it costs a round trip. A `list` hit skips its query. Prefer
`cached = {"list": Cached(ttl=30)}` unless your `get` renders something expensive. Writes to the model drop these entries
without anything more: `orders` is a default tag.

### What a hit returns

What is cached is what the door would have returned, so a hit and a miss look the same.

- **REST and MCP** (`body` form): the rendered body. A hit sends the same bytes.
- **GraphQL and `run_action` from code** (`exact` form): the result, when it holds no records. A typed result (a
  Pydantic model, a dataclass, a `NamedTuple` or a `TypedDict`, generic ones included, also in a list) is stored as JSON only if that JSON reads back
  identical to it ([below](#results-that-cannot-be-stored-exactly)), so a hit is the same value of the same class. A
  result typed `Any` or `dict` comes back as its JSON form: a tuple as a list, a `Decimal` as a string.
- **A record result in GraphQL runs uncached.** GraphQL builds a record's related fields from the live record,
  so a result typed with a Model or a `Page` is not cached there: the action just runs. The same action is
  cached on REST.
- **Any other entry that does not read back as the return type** is a miss, logged at most once a minute: the
  action runs, never fails.

### Results that cannot be stored exactly

On GraphQL and for calls from code, Bast reads the JSON of a typed result back before storing it, without letting any
default fill a gap, and compares the two exactly. If they differ in any way, the result is not stored: the action runs
on every call, and every call gets the real result. REST and MCP cache the same action as usual.

These are never stored there:

- a row with a hidden field (`exclude=True`, or an `exclude_if` that left it out), **even one holding its default**: the
  JSON does not hold the value, and a default may change;
- a row with a secret, a private attribute, or a serializer that masks or leaves out a value;
- a row whose alias or validator makes its JSON read back as something else;
- a row that is a subclass of the declared class;
- a value of a type Bast cannot compare: a datetime in a named time zone (use UTC), your own subclass of `str`, a `deque`
  inside a row;
- a `TypedDict` whose keys were put in another order than the class declares them: build it in that order;
- a value of another type than its field declares: an `int` in a dataclass's `float` field.

The same check covers any other return type with a validator of its own, such as `Annotated[int, AfterValidator(...)]`.
A `cached_property` is worked out again on the row read back and compared, so it must give the same value each time, of a type Bast can compare.

The `bast.cache` logger says so once per action and process, at WARNING, naming the class, the field and the reason, never
a value:

```text
Action members.list: its result cannot be cached for GraphQL or calls from code, so it runs every time:
MemberRow.restricted cannot be read back from its JSON (missing)
```

To cache such an action there, return a class that holds only what clients may see. If you do not need it cached there,
nothing is wrong, but each call still tries: take `cached` off an action no REST or MCP client calls. Once a result was
not stored, identical calls of that action no longer wait for each other; they do again after one is stored.

Two things can still differ on a hit:

- **Which fields were set.** Pydantic remembers the fields given explicitly (`model_fields_set`), and its JSON does not.
  On a hit every field counts as set, so `model_dump(exclude_unset=True)` may return more.
- **Your own code that reads something that changes.** A validator, a serializer or a `__post_init__` that uses the time
  or a setting may answer differently later. Give the same result for the same input.

When a result is not stored, callers already waiting on the same computation in the same process share the one result
object, so do not change it in place.

## HTTP caching

With the `cache` feature on, every `200` answer to a `GET` or `HEAD` on a REST `get` or `list` route carries
an `ETag` and a `Cache-Control`. This is true whether or not the action is `cached`.

```sh
curl -si localhost:8000/api/orders -H "Authorization: Bearer $TOKEN"
# HTTP/1.1 200 OK
# etag: "6b86b273ff34fce19d6b804eff5a3f57"
# cache-control: private, no-cache
# vary: Authorization, X-API-Key, X-Organization

curl -si localhost:8000/api/orders -H "Authorization: Bearer $TOKEN" \
  -H 'If-None-Match: "6b86b273ff34fce19d6b804eff5a3f57"'
# HTTP/1.1 304 Not Modified
```

- **`ETag`** is strong: a digest of the body. `If-None-Match` is compared weakly (`W/` is ignored) and `*`
  matches, as the standard says.
- **`Cache-Control`** is `private, no-cache` by default: a browser may keep the answer but asks every time,
  cheaply, with the `ETag`. `Cached(http_max_age=30)` makes it `private, max-age=30`, and the browser stops
  asking for 30 seconds. `Cached(public=True)` makes it `public`, with `max-age` when `http_max_age` is set.
- **`public` is a promise.** It is allowed only when the policy is `"public"`, and only you know whether the
  answer depends on who asks. Bast marks nothing else public.
- **`Vary`** is `Authorization, X-API-Key` on every answer, and the organization header (`X-Organization`, or
  your `ORGANIZATION_HEADER`) too on every answer that is not `public`. A shared cache never serves an answer
  made for one caller to another; for a `public` action, the anonymous answer is the one shared entry.
- **The policy runs before a `304`.** The `ETag` is compared only after the action produced its body. A
  caller the policy now refuses gets the refusal.
- **A `304`** has the `ETag`, `Cache-Control` and `Vary`, and no body.
- **Errors carry none of these headers**, and neither do writes or a `204`.

`http_max_age` is the one place where an answer can be out of date for a reason the server cannot fix: for
that many seconds the client does not ask. Leave it at `0` unless you accept that.

## Stores

The default store is named by `CACHE_STORE`.

- `redis` uses `REDIS_URL`, and is shared by every process. Keys start with `CACHE_PREFIX` (`bast:cache:`).
- `memory` keeps entries in the process. Use it for tests, development and one worker.

**Give each app and environment its own prefix, or its own Redis database.** Keys in an organization's scope
are `o:{organization}:k:{key}` under the prefix, so two apps (or staging and production) on one Redis with the
default `CACHE_PREFIX` would read each other's values for organizations with the same id. Set `CACHE_PREFIX`
(`myshop:prod:cache:`) or use another database number in the URL.

**Bound its memory.** Every entry has a TTL, but an action is cached per caller and per input, and a value may
be up to `CACHE_MAX_VALUE_BYTES`. `REDIS_URL` is shared with `jobs` and `rate_limits`, so a cache that fills
Redis can fail job enqueues (`noeviction`) or get queued jobs evicted (`allkeys-*`). Give the cache its own
Redis database or instance with `maxmemory` and `maxmemory-policy volatile-lru`: an evicted entry or tag token
is only a miss.

For more than one store, add `config/cache.py`:

```python
# config/cache.py
stores = {
    "main": {"driver": "redis"},                          # REDIS_URL; keys under "bast:cache:main:"
    "sessions": {"driver": "redis", "url": "redis://cache:6379/1", "prefix": "sess:", "timeout": 0.1},
    "local": {"driver": "memory", "max_entries": 1000},
}
```

`CACHE_STORE` then names the default, and must be one of these names: with the file present, the default
`CACHE_STORE=redis` is an error unless a store is called `redis`. Set `CACHE_STORE=main`.

| Option | Driver | Default | Meaning |
|---|---|---|---|
| `driver` | both | none, required | `"redis"` or `"memory"` |
| `url` | redis | `REDIS_URL` | A `redis://` or `rediss://` URL |
| `prefix` | redis | `CACHE_PREFIX` plus the store's name and `:` | The start of every key the store writes |
| `timeout` | redis | `CACHE_TIMEOUT` (0.25) | Seconds a call may take before it counts as a miss |
| `max_entries` | memory | `CACHE_MEMORY_MAX_ENTRIES` (10 000) | Entries kept; past it the least recently used go |

A bad store (an unknown driver or option, a value of the wrong kind, a Redis store with no URL) stops
start-up with a `ConfigurationError` that names the store. It never quotes a value, because a URL may hold a
password.

### The memory store

The memory store works in **one process only**. Entries, and invalidations, are not seen by another process:
two workers each have their own cache, and a write in one does not drop the other's entries. A cache that is
wrong on one worker and right on another is worse than none, so do not use `memory` in a deployment with more
than one process. It does not use a lock across processes either: `remember` there is single-flight within
the process only. It is capped by entries (`CACHE_MEMORY_MAX_ENTRIES`), not bytes: 10,000 entries of up to
`CACHE_MAX_VALUE_BYTES` each can hold a lot of memory, so lower one or the other for large values.

### When a store is in trouble

A store that cannot be reached, times out, or answers with an error is **a miss, never a `500`**:

- `get` answers `None`, `set`, `delete` and `invalidate` answer `False`, `increment` answers `None`, and
  `remember` computes the value and returns it without storing.
- This is logged on the `bast.cache` logger at WARNING, at most once a minute for each store.
- After a connection failure or a timeout, Bast does not try that Redis again for a second, so a hung
  server costs one timeout and not one per call.

**A skipped invalidation is different.** If the store did not take an invalidation, the entries that should
have been dropped are served until their TTL. That is logged at ERROR, at most once a minute for each store,
apart from read misses. Watch for it. Because every entry has a TTL, staleness has an end.

A bug in your code is still an error: a secret, a value JSON cannot hold, or a bad key raises, as it would
with the store up.

## Testing

The `bast.testing` pytest plugin ([Testing](../testing/index.md)) keeps tests off Redis and apart from each
other:

- `bast_settings` sets `cache_store="memory"`.
- If the app has `config/cache.py`, every store in it is a memory store for the test.
- Each test builds its own app, so it starts on an empty cache, and the cache is cleared when the test ends.

The `bast_cache` fixture gives you the app's cache runtime, for looking inside, such as `bast_cache.stores`.
To read and write as the app does, use `bast.cache.cache` inside a context:

```python
import bast
from bast.cache import cache


async def test_the_total_is_remembered(bast_app, bast_cache):
    async with bast.context(actor=bast.system("test"), org=1):
        await cache.set("total", 5, ttl=60)
        assert await cache.get("total") == 5
    async with bast.context(actor=bast.system("test"), org=2):
        assert await cache.get("total") is None   # another organization
```

To test with a store that is the default in `config/cache.py`, override `bast_settings` and set `cache_store`.

## Limits

- **Reads only.** Mutating actions cannot be cached.
- **Raw SQL, cascades and triggers are not seen** by automatic invalidation. Invalidate yourself.
- **Access a handler decides is frozen for the TTL** unless the models it reads to decide are in `tags`.
- **A busy tenant model churns entries shared across organizations.** Any organization's write drops every
  `across_organizations()` entry with that tag.
- **Tags are per model and organization, not per row.** Saving one order drops every entry tagged `orders` in
  that organization.
- **Values are JSON.** A value comes back in its JSON form, not as the Python object you stored (except an
  action result, which is validated back into its return type).
- **GraphQL results that hold records run uncached**, and so does a typed result that
  [cannot be stored exactly](#results-that-cannot-be-stored-exactly), there and from code.
- **The memory store is one process.** Redis is the store for anything that runs more than once.
- **A Redis outage is a miss, and skipped invalidations last until the TTL.**
- **Bast has tested a single Redis or Valkey server.** It has not been tested on Redis Cluster.
- **A cached answer is correct for the policy only because the policy runs first.** Do not move access checks
  into the code your cache wraps.
- **It does not cache in the browser by default.** `http_max_age` is off, and `public` is yours to promise.

## Common errors

| Message | Fix |
|---|---|
| `'cache' needs REDIS_URL (or CACHE_STORE=memory)` | Set `REDIS_URL`, or use the memory store for development |
| `CACHE_STORE=<name> names no store in config/cache.py` | Set `CACHE_STORE` to a name in `stores` |
| `MissingContextError` from `cache` | Use the cache inside an action, a job or a `bast.context(...)` block, or use `across_organizations()` |
| `its result cannot be cached for GraphQL or calls from code` (a warning) | [Results that cannot be stored exactly](#results-that-cannot-be-stored-exactly) |
| `The cache needs the 'cache' feature` | Add `cache` to `features` |
| `only an action that does not write may be cached` | Set `mutates = False`, or drop `cached` |
| `tags must be a tuple or list of tags, not a string` | Write `tags=("orders",)` |

## Settings

| Variable | Default | Meaning |
|---|---|---|
| `CACHE_STORE` | `redis` | The default store: `redis` or `memory`, or a name in `config/cache.py` |
| `CACHE_PREFIX` | `bast:cache:` | The start of every key the Redis store writes |
| `CACHE_MAX_VALUE_BYTES` | `1048576` | The largest value stored, as encoded |
| `CACHE_TIMEOUT` | `0.25` | Seconds a Redis call may take before it is a miss |
| `CACHE_LOCK_TIMEOUT` | `10` | Seconds other processes wait for a `remember` value before computing it |
| `CACHE_MEMORY_MAX_ENTRIES` | `10000` | Entries a memory store keeps |

`REDIS_URL` is shared with `jobs` and `rate_limits`. Every setting is in the [settings
reference](../reference/settings.md#cache).

## Related

- [Organizations](organizations.md): where the organization of a context comes from.
- [Rate limiting](rate-limiting.md): counters in the same Redis, with their own keys.
- [Jobs](jobs.md): writes in a job invalidate tags too.
- [Testing](../testing/index.md): the pytest plugin.
