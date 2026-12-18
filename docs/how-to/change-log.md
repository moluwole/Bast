# Record changes in the change log

The change log keeps one entry for every row of your chosen models that is created, changed or deleted, and for
every business event your app records. Entries are never changed or deleted. Each says who made the change, through
which door, from which address and browser, and what the row looked like before and after. This page turns it on for
a model, records an event, reads the log, and says what it does not capture.

The change log is part of the `audit` feature, next to the [audit log](../features/audit.md). They answer different
questions:

- The **audit log** (`AuditEntry`) has one entry per action call, written after the call, even one that was denied or
  failed. It answers "who tried to do what".
- The **change log** (`ChangeEntry`) has one entry per row changed, written in the change's own transaction. A
  rolled-back change leaves no entry. It answers "what happened to this row, and who did it".

## Before you start

- An app with the `database` and `audit` features on.
- A migration, once: the `audit` feature adds the `bast_changes` table and two triggers. Run
  `panther migration:create` and `panther migration:run`. On MySQL with binary logging on, the migration needs
  `log_bin_trust_function_creators` set, or a user with `SUPER`, to create the triggers.

## Turn it on for a model

1. **Inherit `ChangeLogged`.** Every flush that writes a row of the model records it, however the change reached the
   session: `save()`, `delete()`, an attribute set and then autoflushed, `session.add`.

    ```python
    from decimal import Decimal

    from bast import ChangeLogged, SoftDelete, field


    class Product(SoftDelete, ChangeLogged):
        name: str = field(max_length=200)
        price: Decimal
        supplier_code: str | None = field(hidden=True, default=None)
    ```

    A model that does not inherit it costs nothing: the flush does not look for changes until a model that logs is
    mapped, and even then no statement runs for a model that does not log. `ChangeLogged` needs the `audit` feature:
    without it the app refuses to start.

2. **Read what each save records.** Each entry's `action` says what happened:

    | `action` | when | `changes` |
    |---|---|---|
    | `created` | a new row is inserted | `after`: every column |
    | `updated` | a saved row's columns change | `before` and `after`: only the columns that changed |
    | `deleted` | a row is removed (`delete()` under `DELETE_MODE=hard`, `force_delete()`) | `before`: every column |
    | `soft_deleted` | `soft_delete()`, or `delete()` under `DELETE_MODE=soft` | the other columns changed with it, usually none |
    | `restored` | `restore()` | the other columns changed with it, usually none |

    A save that changes nothing records nothing. So does a save that changes only `updated_at`: `created_at`,
    `updated_at` and `is_deleted` are never recorded (the flip of `is_deleted` is the action). Soft-deleting a deleted
    row, or restoring a live one, records nothing either.

3. **Know what is masked.** Values are compared first and masked after, so a changed secret still shows as changed:

    - every hidden field of the model (`field(hidden=True)`), whatever it is called, shows as `"[redacted]"`;
    - every key whose name is a secret's (`password`, `token`, `api_key`, `reset_code`, `signature` and the others the
      audit log masks), at any depth of a JSON column, shows as `"[redacted]"`.

    Models cannot declare `SecretStr` or Bast's password field types, so a secret is either hidden or secret-named.

## Record a business event

4. **Call `record_event()` for something that is not a row change**, such as an invitation sent or an export
   started. It writes in the current context's transaction, so it commits or rolls back with your work:

    ```python
    from bast import Context, record_event


    async def invite(ctx: Context, member: Member, email: str) -> None:
        await send_invitation(email)
        await record_event("invite.sent", member, metadata={"email": email})
    ```

    - `action` is 1 to 64 ASCII letters, digits and `_.:-`, starting with a letter. The five automatic names above are
      refused, so no app can forge a row change. Upper-case names such as `INVITE_SENT` are fine.
    - `target` is a saved record, or `None` for an event about no row.
    - `before` and `after` are diffed and masked as for an automatic entry. `metadata` is kept whole, with its
      secret-named keys masked.
    - The entry is recorded in the context's organization. Passing another `organization=` is `PolicyDenied`, and
      `organization=None` records none. A tenant target needs the context's organization and must belong to it.
    - A read-only context (an action with `mutates = False`) refuses it, as it refuses every write.

## Read the log

5. **Query `ChangeEntry` like any global model**, in a context:

    ```python
    from bast import ChangeEntry


    async def history(product: Product) -> list[ChangeEntry]:
        return await ChangeEntry.for_record(product).get()          # oldest first


    async def recent() -> list[ChangeEntry]:
        return await ChangeEntry.for_current_org().order_by("-id").limit(20).get()
    ```

    Each entry has:

    | Field | What it holds |
    |---|---|
    | `action` | see the table above, or a `record_event` action |
    | `target_type`, `target_id` | the row's table and primary key (empty and `None` for an event with no target) |
    | `organization_id` | a tenant row's organization; `None` for a global row, even when the change was made in an organization |
    | `actor_type`, `actor_id` | the context's actor: `user` and the user's id, `api_key`, `agent`, `system` and its name, or `anonymous` |
    | `via` | the door: `rest`, `graphql`, `tool`, `websocket`, `page`, `job` or `internal` |
    | `changes` | `{"before": ..., "after": ...}`, masked |
    | `metadata` | `record_event`'s metadata, masked; `{}` for an automatic entry |
    | `client_address`, `user_agent` | the caller's address (after `TRUSTED_PROXIES`) and `User-Agent` (up to 256 characters); `None` for a job, a script and an internal call |
    | `created_at` | when the change was flushed |

    `actor_id` and `organization_id` are plain values with no foreign key: deleting a user or an organization never
    touches its entries, and is never held back by them.

6. **Log lines, too.** Every entry also writes one line on the `bast.changes` logger at `INFO`, with the action and
   the ids only, never a value:

    ```text
    change action=updated target_type=products target_id=7 organization_id=3 actor_type=user actor_id=12
    ```

    The line is written when the entry is, so it can outlive a change whose transaction rolls back later. The table
    is the record; the log line is a trace.

## Who is recorded

The actor recorded is the context that runs the flush, the same rule the [stamps](soft-delete-and-stamps.md) follow.
A child context that shares its parent's session and flushes a change the parent left pending records the child's
actor. A write to a `ChangeLogged` model outside any context is refused with `MissingContextError`, so every entry
names a real actor: run scripts and seeds in a `bast.context()`.

## What is not captured

The change log sees what goes through Bast's ORM flush, and nothing else:

- **Raw SQL** (`session.execute(update(...))`, `text(...)`) and **bulk statements** are not captured.
- **`on_delete` actions** are not captured: the rows an `ON DELETE CASCADE` or `SET NULL` changes, whether the database
  runs it or Bast emulates it, get no entry. The deleted parent does.
- Bast's own `User`, `Organization` and `Membership` are not logged yet.

## Append-only, and database roles

Entries are append-only twice. Bast refuses to change or delete a saved entry (`save()`, `delete()`, and an
attribute set by hand and flushed all raise `ConfigurationError`), and two triggers, `bast_changes_no_update` and
`bast_changes_no_delete`, refuse a raw `UPDATE` and `DELETE` on every database.

That stops the app and its database role, not a database administrator. `TRUNCATE`, `DROP TABLE` and `DROP TRIGGER`
skip the triggers. So in production:

- give the role the app runs as `INSERT` and `SELECT` on `bast_changes`, and nothing else;
- run migrations as a different role, which owns the table; the runtime role must not own it, because an owner can
  drop its triggers;
- on SQLite there are no roles: whoever can write the database file can change the log, so the file's permissions
  are the boundary.

See [Database roles for the change log](../deployment/configuration.md#database-roles-for-the-change-log).

## See also

- [The audit log](../features/audit.md), one entry per action call.
- [Soft delete and stamps](soft-delete-and-stamps.md).
- Reference: [the kernel](../reference/bast.md) (`ChangeLogged`, `ChangeEntry`, `record_event`, `Context.user_agent`).
