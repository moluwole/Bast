# Factories

A test that is about pinning a note should not spell out the notebook, the title, the body and the
author of every note it needs. A factory fills in a model's fields with defaults, and the test gives only
the ones it cares about.

`bast.testing` has no data library behind it. A default is a plain value, a counter, or a function you
write. This page assumes the setup from [Testing a Bast app](index.md).

## Declare a factory

Subclass `Factory` for a model, and declare defaults as class attributes:

```python title="examples/notes/tests/test_factories.py"
--8<-- "examples/notes/tests/test_factories.py:factories"
```

(The file starts with `from bast.testing import Factory, Sequence, SubFactory`, and imports the models.)

A default is one of:

| Default | Gives |
|---|---|
| A plain value (`""`, `0`, `Decimal("10.00")`, a list) | A copy of it for each record. |
| `Sequence(lambda n: ...)` | A value computed from `n`: 1 for the first record the factory makes, then 2, 3. Counted per factory class. |
| `SubFactory(OtherFactory, **overrides)` | A related record: a belongs-to relation. `overrides` go to the other factory. |
| A function or lambda | A value computed from the fields resolved so far (a read-only mapping), in the order you declared them. |

A callable class attribute (a lambda, or a function defined elsewhere, as `about` is above) is always
a computed default. Methods you write in the factory body (`def`, `@classmethod`, `@staticmethod`,
`@property`) are helpers, not defaults. A helper named like a field of the model raises `TypeError`.

A name that is neither a field nor a belongs-to relation of the model raises `TypeError`: for the defaults,
when the factory class is declared, and at the call for the overrides. A `SubFactory` on a name that is not a
belongs-to relation does too. That catches a renamed field in the test, not in a confusing failure later. A
factory of `User`, `Organization`, `Membership` or `Invitation` checks its defaults at its first `build` or `create`
instead, because a default may name a field an app's extension adds to that model, which exists only once
the app is configured.

## Build, create, create a batch

```python title="examples/notes/tests/test_factories.py"
--8<-- "examples/notes/tests/test_factories.py:build"
```

- `Factory.build(**overrides)` gives an unsaved record. The defaults are applied, its sub-factories are
  built unsaved too, and the overrides replace the defaults. It needs no database and no app.
- `await Factory.create(org=None, **overrides)` saves the record, as the system actor `"factory"`, in
  organization `org` (an `Organization` or its id). A model that belongs to an organization needs `org=`
  and raises `ValueError` without it. Its sub-factories create their records in the same organization.
- `await Factory.create_batch(n, org=None, **overrides)` creates `n` records, one after another, each
  with its own sub-factory records unless you pass one in.

Overrides are used as given. They may also set `id`, `created_at` and `updated_at`, and fields a model
marks `read_only` (the `author_id` below), which no action input can.

```python title="examples/notes/tests/test_factories.py"
--8<-- "examples/notes/tests/test_factories.py:create"
```

To share one parent, create it and pass it to the batch:

```python title="examples/notes/tests/test_factories.py"
--8<-- "examples/notes/tests/test_factories.py:batch"
```

## Sequences

Each factory counts its own records, and the plugin starts every count over at 1 before each test, so a
test can say `"Note 1"` and mean it. Call `reset_sequences()` on one factory or
`bast.testing.reset_all_sequences()` for all of them, if you use factories without the plugin.

## Related

- [Testing a Bast app](index.md)
- [Auth, policies and tenancy](auth-and-tenancy.md)
- [Testing reference](../reference/testing.md)
