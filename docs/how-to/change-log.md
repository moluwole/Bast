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
- A migration, once: the `audit` feature adds the `bast_changes` table and its triggers. Run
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

    A model that does not inherit it costs no statement and no per-row work: the flush does not look for changes
    until a model that logs is mapped, and even then it only skips past the rows of models that do not log.
    `ChangeLogged` needs the `audit` feature: without it the app refuses to start.

    A logged save costs one more statement per flush, the `INSERT` of its entries. Saving a row whose old values are
    not in memory (expired after a commit, then set without being read) adds one `SELECT` per model in the flush to
    read them, whatever the number of rows.

2. **Read what each save records.** Each entry's `action` says what happened:

    | `action` | when | `changes` |
    |---|---|---|
    | `created` | a new row is inserted | `after`: every column |
    | `updated` | a saved row's columns change, a belongs-to set to another record included | `before` and `after`: only the columns that changed |
    | `deleted` | a row is removed (`delete()` under `DELETE_MODE=hard`, `force_delete()`) | `before`: every column |
    | `soft_deleted` | `soft_delete()`, or `delete()` under `DELETE_MODE=soft` | the other columns changed with it, usually none |
    | `restored` | `restore()` | the other columns changed with it, usually none |

    A save that changes nothing records nothing. So does a save that changes only `updated_at`: `created_at` and
    `updated_at` are never recorded. Soft-deleting a deleted row, or restoring a live one, records nothing either.

    On a `SoftDelete` model, `is_deleted` is never in `before` or `after` either: the action says it flipped. Don't
    look for it in `changes`; a plain soft delete's `changes` is `{"before": {}, "after": {}}`. A model that is not a
    `SoftDelete` one and has its own `is_deleted` column records it like any other.

    A column set to a SQL expression (`counter.n = Counter.__table__.c.n + 1`) records `"[computed by the database]"`
    as its new value: the flush wrote it, and Bast does not read it back.

3. **Know what is masked.** Values are compared first and masked after, so a changed secret still shows as changed:

    - every hidden field of the model (`field(hidden=True)`), whatever it is called, shows as `"[redacted]"`;
    - every key whose name is a secret's (`password`, `token`, `api_key`, `reset_code`, `signature` and the others the
      audit log masks), at any depth of a JSON column, shows as `"[redacted]"`.

    Models cannot declare `SecretStr` or Bast's password field types, so a secret is either hidden or secret-named.
    Mark a secret column `hidden=True` rather than rely on its name: names catch only what they spell.

    A column's value of up to 10,000 characters is kept whole, down to 20 levels of nesting. A larger one is cut, since an entry can never be shrunk:
    a text keeps its first 1,000 characters and its length (`"Dear... [12,345 characters]"`), and a JSON column keeps
    10,000 characters and says what is left out, as [in the audit log](../features/audit.md#large-values). Values are
    compared whole, so a change past the cut is still recorded, though `before` and `after` may then look the same.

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
      refused, and a `ChangeEntry` built by hand cannot be saved (`ConfigurationError`), so no app can forge a row
      change. Upper-case names such as `INVITE_SENT` are fine.
    - `target` is a saved record, or `None` for an event about no row.
    - `before` and `after` are diffed and masked as for an automatic entry. `metadata` has its
      secret-named keys masked, then the app's personal-data keys ([`audit_redaction`](../features/audit.md#personal-data)):
      `metadata={"email": email}` is stored as `a***@example.com` by default.
    - Each of the three keeps at most 10,000 characters in all, not per key: a larger one is cut as
      [in the audit log](../features/audit.md#large-values).
    - Their values are JSON: strings, numbers, booleans, `None`, lists and dicts with string keys. Dates, times,
      decimals, UUIDs and enums are kept as text, and so is what a database's JSON refuses, such as a NaN (`"nan"`) or a
      NUL character (`\u0000`), as [in the audit log](../features/audit.md#values-json-cannot-hold). Anything else
      (bytes, a set, an object) is `InvalidInput`.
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

    In a context with an organization, `for_record` returns that organization's entries and those of none. A global
    row (a plan, a user) can have events recorded about it by several organizations; each sees its own and none of
    the others'. Entries with no organization are seen by every organization: those of a global `ChangeLogged` row,
    and events recorded with `organization=None`. They show the change to everyone, and the person only to the
    organization they acted in ([Who sees the person](#who-sees-the-person)).

    With no organization, neither ever returns an organization's entries:

    | Called from | `for_record` | `for_current_org` |
    |---|---|---|
    | an action called in an organization | its entries and those of none | its entries |
    | an action called with no organization | refused: [`organization_required`](../features/organizations.md#a-call-that-names-no-organization), or `401` when signed out | refused, the same |
    | a `"public"` action, or one with `needs_organization = False` called with no organization | those of none | nothing |
    | a script, a job or a system actor with no organization | those of none | nothing |

    A tenant model's record has only its organization's entries, so with no organization `for_record` returns nothing
    for it. An app without the `organizations` feature has only entries of none, and
    `for_record` returns them all.

    Use `for_record` and `for_current_org` to show entries to tenant users. `ChangeEntry` is a global model, so
    `ChangeEntry.query()` and `ChangeEntry.where()` read every organization's entries. A script or a support tool that
    wants them all asks for them so:

    ```python
    async def full_history(product: Product) -> list[ChangeEntry]:
        """Every organization's entries: for your own staff only."""
        return await ChangeEntry.where(target_type="products", target_id=product.id).order_by("id").get()
    ```

    Each entry has:

    | Field | What it holds |
    |---|---|
    | `action` | see the table above, or a `record_event` action |
    | `target_type`, `target_id` | the row's table and primary key (empty and `None` for an event with no target) |
    | `organization_id` | a tenant row's organization; `None` for a global row, even when the change was made in an organization |
    | `acting_organization_id` | the organization the actor acted in, for a global row too; `None` when they acted in none |
    | `actor_type`, `actor_id` | the context's actor: `user` and the user's id, `api_key`, `agent`, `system` and its name, or `anonymous` |
    | `via` | the door: `rest`, `graphql`, `tool`, `websocket`, `page`, `job` or `internal` |
    | `changes` | `{"before": ..., "after": ...}`, masked |
    | `metadata` | `record_event`'s metadata, masked; `{}` for an automatic entry |
    | `client_address`, `user_agent` | the caller's address (after `TRUSTED_PROXIES`) and `User-Agent` (up to 256 characters); `None` for a job, a script and an internal call |
    | `created_at` | when the change was flushed |

    `actor_id`, `organization_id` and `acting_organization_id` are plain values with no foreign key: deleting a user or an organization never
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
  `Query.update()` refuses a `ChangeLogged` model, so it can't skip the log ([Updating many rows at
  once](../orm/bulk-and-locks.md#change-every-match)).
- **`on_delete` actions** are not captured: the rows an `ON DELETE CASCADE` or `SET NULL` changes, whether the database
  runs it or Bast emulates it, get no entry. The deleted parent does.
- Bast's own `User`, `Organization`, `Membership` and `Invitation` are not logged yet. An
  [extension](../models.md#adding-fields-to-basts-own-models) that inherits `ChangeLogged` is refused when the app starts.

## When an entry is refused

Bast writes a change's entry just after the change itself, in the same transaction. If the entry is refused, nothing is
written: neither the record nor its entry.

The context is not usable after that, even if you catch the error, as after any
[refusal by the database](../reference/errors.md#a-database-refusal). This differs from a wrong value in the record itself,
which [`save()` refuses](../models.md#what-save-checks) before it writes anything, so you can correct it and save again.

## Append-only, and database roles

Entries are append-only twice. Bast refuses to change or delete a saved entry (`save()`, `delete()`, and an
attribute set by hand and flushed all raise `ConfigurationError`), and two triggers, `bast_changes_no_update` and
`bast_changes_no_delete`, refuse a raw `UPDATE` and `DELETE` on every database. On SQLite a third,
`bast_changes_no_replace`, refuses an `INSERT OR REPLACE` of a saved entry.

That stops the app and its database role, not a database administrator. `TRUNCATE`, `DROP TABLE` and `DROP TRIGGER`
skip the triggers. So in production:

- give the role the app runs as `INSERT` and `SELECT` on `bast_changes`, and nothing else: no `TRIGGER`, `ALTER`,
  `DROP` or `TRUNCATE` on it, which each let a role get past the triggers;
- run migrations as a different role, which owns the table; the runtime role must not own it, because an owner can
  drop its triggers;
- on SQLite there are no roles: whoever can write the database file can change the log, so the file's permissions
  are the boundary.

See [Database roles for the change log](../deployment/configuration.md#database-roles-for-the-change-log) for each
database's grants.

## Who sees the person

Someone in Acme changes a plan that every organization shares. Everyone who may read the plan's history sees the
change; only Acme sees who made it. For a global record, `for_record` returns:

| The change was made by | To the organization they acted in | To anyone else |
|---|---|---|
| a user, an API key or an agent, in an organization | the whole entry | the change, without the person |
| a user, in no organization (your own staff, often) | | the change, without the person |
| a system actor | the whole entry | the change and the system's name, without an address |

An entry recorded in an organization (`organization_id`), such as an event it recorded about the plan, is whole to that
organization and not returned to any other. "Anyone else" is another organization, a public action, and code with no
organization. Without the person means that `actor_id`, `client_address`, `user_agent` and `acting_organization_id` are
`None`.

The model's user stamps (`created_by` and `updated_by`, from
[`CreatedBy` and `UserStamps`](soft-delete-and-stamps.md#stamps)) are left out of `changes` for everyone, in a whole
entry too: the `updated_by_id` in `before` is whoever changed the record last, perhaps in another organization.
`actor_id` says who made the change. An organization's own records (a tenant model) keep their stamps.

The action, the time, the door (`via`), the kind of caller (`actor_type`), the other changed values and the metadata
stay. Bast cannot tell whether those hold a name: list such keys in
[`audit_redaction`](../features/audit.md#personal-data), and leave people out of the `metadata` of an event recorded with
`organization=None`.

Asking does not get round it. In a `for_record` query, a filter on a hidden field, or on `changes`, matches only
entries shown whole. Ordering by one, `aggregate()`, `for_update()` and the other ways to run the query are a
`ConfigurationError`. `ChangeEntry.where()` hides nothing and takes them all, so an action that returns its entries
sends the person too.

An app without the `organizations` feature hides nothing: there is no other organization.

## Retention and erasure

The change log keeps personal data. A `created` or `deleted` entry holds every column of the row that is not hidden
(names, emails, addresses), and every entry holds the caller's address and `User-Agent`. By default Bast masks the
`email` and `new_email` keys (`a***@example.com`), keeps only the address's network and keeps the `User-Agent`; the
app's role cannot delete any of it, so plan for it before you turn the log on:

- **Keep out what you must not keep.** List the keys of your personal columns in `Bast(audit_redaction={...})`, to
  remove, mask or hash them ([personal data](../features/audit.md#personal-data)): the entry still records that
  the value changed. `AUDIT_CLIENT_ADDRESS` and `AUDIT_USER_AGENT` decide the caller's address and agent. Mark a
  column `hidden=True` if no client should read it either.
- **Prune old entries with `panther audit:prune --change-log`**, scheduled as the role that owns `bast_changes`
  (the role migrations run as). It deletes the entries older than `CHANGE_LOG_RETENTION_DAYS` (365 by default; `0`
  keeps them for ever), dropping and recreating the append-only triggers in each batch's transaction with Bast's own
  statements. Nothing is pruned until it runs. See
  [retention and pruning](../features/audit.md#retention-and-pruning). To trim by hand instead (to copy entries out
  first, for an archive), do the same as the owner role, in one transaction:

    ```sql
    BEGIN;
    DROP TRIGGER bast_changes_no_delete ON bast_changes;   -- PostgreSQL; the trigger names are the same everywhere
    DELETE FROM bast_changes WHERE created_at < now() - interval '2 years';
    CREATE TRIGGER bast_changes_no_delete BEFORE DELETE ON bast_changes
        FOR EACH ROW EXECUTE FUNCTION bast_changes_append_only();
    COMMIT;
    ```

    Copy the `CREATE TRIGGER` statement for your database from `bast.change_log.APPEND_ONLY`, so it is the one Bast
    made. `TRUNCATE` (or dropping a partition) empties the table without touching the triggers.
- **Erase one person.** For an erasure request, do the same with a `DELETE` (or an `UPDATE` of the `changes`, with
  `bast_changes_no_update` dropped too) narrowed to that person's rows: their `actor_id`, and the entries whose
  `target_type` and `target_id` are their rows. Their data can also sit in other rows' entries (an email in an
  order's `changes`, a name in an event's `metadata`): search `changes` and `metadata` for it too.
- **On MySQL and MariaDB**, `DROP TRIGGER` and `CREATE TRIGGER` commit as they run, so the steps are not one
  transaction there: stop the app's writes first, or accept that the table is unguarded between them.

A database administrator can do all of this; the triggers stop the app, not them. `panther audit:prune` records each
prune in the audit log (`audit.prune`); record a trim by hand, and who did it, outside the log.

## See also

- [The audit log](../features/audit.md), one entry per action call.
- [Keep rows that never change](append-only.md): make a model of your own append-only.
- [Soft delete and stamps](soft-delete-and-stamps.md).
- Reference: [the kernel](../reference/bast.md) (`ChangeLogged`, `ChangeEntry`, `record_event`, `Context.user_agent`).
