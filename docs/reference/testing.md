# Testing

Import these from `bast.testing` (the `testing` extra: `pip install "bast[testing]"`). They are
described, with examples, in [Testing a Bast app](../testing/index.md). The pytest plugin is
`bast.testing.pytest`: load it with `pytest_plugins = ["bast.testing.pytest"]` in a top-level
`conftest.py`. It is not registered for you.

## The client

::: bast.testing.client.TestClient

::: bast.testing.result.Result

::: bast.testing.result.status_for

::: bast.testing.doors.doors_for

`Via` is `Literal["rest", "graphql", "tool", "websocket", "internal"]`, and `ALL_DOORS` is the tuple of all five,
in that order.

## The WebSocket door

`TestClient.websocket()` (above) yields a `RealtimeSocket`. See
[Realtime](../features/realtime.md#testing) for how they are used.

::: bast.testing.websocket.RealtimeSocket

## GraphQL subscriptions

`TestClient.subscribe(document, variables=None, *, operation_name=None)` starts a subscription on a socket of
its own, waits until the server has checked it, and ends it on leaving the block; it yields a
`GraphQLSubscription`. `TestClient.graphql_socket()` opens a `graphql-transport-ws` connection to `/graphql`
for several subscriptions, or (with `authenticate=False`) for a test that sends its own `connection_init` with
`socket.init(payload)`. Both raise `LookupError` when the app has no `realtime` feature or nothing to subscribe
to. See [GraphQL subscriptions](../features/graphql-subscriptions.md#testing) for how they are used.

```python
async with client.as_user(user).subscribe("subscription { orderCreated { id } }") as orders:
    await place_order()
    assert (await orders.next())["data"]["orderCreated"]["id"]
    await orders.no_event()
```

::: bast.testing.websocket.GraphQLSocket

::: bast.testing.websocket.GraphQLSubscription

## Acting as someone

::: bast.testing.acting.TestApiKey

::: bast.testing.acting.Users

::: bast.testing.acting.Orgs

::: bast.testing.acting.ApiKeys

## Factories

::: bast.testing.factories.Factory

::: bast.testing.factories.Sequence

::: bast.testing.factories.SubFactory

::: bast.testing.factories.reset_all_sequences

## Fakes

::: bast.testing.fakes.MailFake

::: bast.testing.fakes.JobsFake

::: bast.testing.fakes.StorageFake

::: bast.testing.fakes.test_storage_config

## Uploads

::: bast.testing.uploads.TestFile

::: bast.testing.uploads.upload_reference

## Audit and events

::: bast.testing.asserts.assert_audited

::: bast.testing.asserts.assert_not_audited

::: bast.testing.asserts.captured_events

::: bast.testing.asserts.CapturedEvents

::: bast.events.observe

## The test database

The functions the plugin uses, for when you do it yourself. Import them from `bast.testing.database`.

::: bast.testing.database.test_database_url

::: bast.testing.database.check_safe_to_empty

::: bast.testing.database.create_tables

::: bast.testing.database.empty_tables

::: bast.testing.database.drop_tables

::: bast.testing.database.worker_database_url

::: bast.testing.database.wait_for_full_text

## The pytest plugin

Import nothing: name it in `conftest.py`.

```python
pytest_plugins = ["bast.testing.pytest"]
```

The ini option is `bast_app_factory` (default `app:create_app`): where the app is built, as
`module:function`. The function takes the settings and answers the app.

| Fixture | Gives |
|---|---|
| `bast_settings` | The `Settings` the app is built with. |
| `bast_app` | The app, on clean tables. |
| `client` | A running `TestClient`. |
| `mail`, `jobs`, `storage` | A `MailFake`, a `JobsFake`, a `StorageFake`. |
| `bast_cache` | The app's cache runtime (`bast_cache.stores`), all memory stores, empty at the start of each test. |
| `events` | A `CapturedEvents`. |
| `bast_app_factory` | The factory path, a string. |

| Environment variable | Meaning |
|---|---|
| `BAST_TEST_DATABASE_URL` | The test database. First choice. |
| `TEST_DATABASE_URL` | The test database, when the first is not set. Otherwise SQLite under `tmp_path`. |
| `BAST_TEST_ALLOW_ANY_DATABASE` | `1` lets the tests empty a server database whose name has no `test` in it. |

## GraphQL helpers

The test client finds an action in the GraphQL schema with these.

::: bast.graphql.root_field

::: bast.graphql.RootField

::: bast.testing.graphql_docs.subscription_document

`bast.graphql.INPUT_KEY` is the field metadata key under which an action's input model records the key
REST accepts for a field, so a field REST takes under an alias is found by that alias in GraphQL too.
