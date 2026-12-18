# Audit

The `audit` feature gives you **one audit entry for every mutating action** (create, update, any
custom action), whether it succeeded, was denied or failed, with the door (`rest`, `graphql`, `tool`, `job`
or `internal`), the actor and the record, in the `bast_audit_entries` table. Reads are not audited unless
an action asks for it. Turn it on when you need to answer "who did what, and when?".

## Turning it on

```python
# config/app.py
features = ["database", "audit"]
```

Needs: `database`. No settings, no extra install. Create the table with
`panther migration:create` and `panther migration:run`. Without the feature, nothing is recorded.

The feature also brings the **change log** (`bast_changes`): one append-only entry per row changed, for the models
that opt in with `ChangeLogged`, written in the change's own transaction, and `record_event()` for business events.
See [Record changes in the change log](../how-to/change-log.md).

## A basic example

No code is needed: every mutating action is audited by the pipeline. After the shop has registered a
user, queued an import and invited someone, the table holds (this is a real run):

```text
id  organization_id  actor_type  actor_id  action                 via   outcome    error
12  1                user        1         create_api_key         rest  succeeded
13                   anonymous             register               rest  failed     InvalidInput
17  1                user        1         invite_member          rest  succeeded
18                   anonymous             login                  rest  succeeded
```

(The failed `register` was a second registration of an address that already existed.)

Read entries from code with the `AuditEntry` model. It is a global model, so `for_current_org()` is
the helper that confines a query to the context's organization (with no organization it returns no
entries at all):

```python
# report.py
import asyncio

import bast

from app import app


async def main() -> None:
    async with bast.context(actor=bast.system("report"), org=1):
        recent = await bast.AuditEntry.for_current_org().order_by("-id").limit(3).get()
        for entry in recent:
            print(entry.id, entry.action, entry.via, entry.outcome, entry.actor_type, entry.actor_id)
    async with bast.context(actor=bast.system("report"), org=None):
        failed = await bast.AuditEntry.where(outcome="failed").get()   # every organization's failures
        print([(entry.action, entry.error) for entry in failed])


asyncio.run(main())
```

This printed `17 invite_member rest succeeded user 1` (and the two before it) and
`[('order_invoice_link', 'NotFound'), ('login', 'Unauthenticated'), ('register', 'InvalidInput')]`
on the shop's database. Bast does not serve the audit log over REST or GraphQL: expose it through an
action of your own, with a policy, if clients need it.

## How it works

An entry has these columns:

| Column | Holds |
|---|---|
| `organization_id` | the organization the action acted in (empty for actions with none, such as login) |
| `actor_type`, `actor_id` | who: `user`, `api_key`, `system` or `anonymous`, and the id |
| `action` | the action's name, such as `invite_member` |
| `via` | the door: `rest`, `graphql`, `tool` ([MCP](mcp.md)), `websocket` ([Realtime](realtime.md)), `job` or `internal` (a `bast.context()` block) |
| `record_id` | the id of the first record parameter, or of the record the action returned |
| `inputs` | the action's inputs as JSON, with secrets redacted |
| `outcome` | `succeeded`, `denied` or `failed` |
| `error` | the exception's class name on `failed` and `denied` (never its message; cut at 200 characters) |
| `credential` | the name of the [personal MCP token](mcp-tokens.md) a call came through; empty (`NULL`) for every other call |
| `chunks` | for a job attempt that ran a [chunked loop](jobs.md#chunked-commits) (`ctx.chunks`), the number of chunks it committed (`0` if it committed none); empty (`NULL`) for a job that never started one and for every other action |
| `client_address` | the caller's address after `TRUSTED_PROXIES` (`ctx.client_address`): the client behind a trusted proxy, otherwise the peer. Up to 45 characters. Empty (`NULL`) for a job and for any call with no network caller. Recorded on succeeded, denied, failed and refused-caller entries, and on the entries of a failed action's follow-ups. |
| `created_at`, `updated_at` | when |

What gets an entry:

- **A completed action** is `succeeded`. A policy refusal (at any point) is `denied`. Any other
  exception, a cancellation included, is `failed` with its class name.
- **A request refused while the caller was being resolved** (a bad token, naming an organization the
  caller is not in) to a mutating action is `denied`, with the organization from the header in `inputs`.
- **Not audited:** invalid input and a record that is not found while loading (nothing was attempted
  yet), and reads. A read-only action (`mutates = False`) is audited only if it sets `audit_reads = True`
  (the shop's `OrderInvoiceLink` does: handing out access to a file is worth a record):

  ```python title="examples/shop/actions.py"
  --8<-- "examples/shop/actions.py:storage-invoice-link"
  ```

  A read-only action that tries to write is refused and audited as `failed` even without `audit_reads`.
- **Jobs:** every attempt writes an entry, `via` `job`, whose actor is whoever queued it (or the system
  actor of a [scheduled](scheduling.md) entry). An attempt of a job that commits
  [in chunks](jobs.md#chunked-commits) is still one entry, written when the attempt ends, with the
  chunks it committed in `chunks`. Its outcome is that of the attempt: a `failed` entry can sit beside
  rows that its committed chunks wrote and that stay written.
- **`bast.context(...)` blocks** (scripts, seeds, event handlers) write one entry, named by the block's
  `label`, if anything was written inside; a block that only reads records nothing.
- **Personal MCP tokens:** a call made with one stores the token's name in `credential`, so you can tell
  which AI client acted, including for public actions. A refused call records the name once the token's
  secret matched (an expired token, an inactive user, the wrong organization header, a user who is not a
  member); a refusal where no token matched (an unknown token, a wrong secret) records none. Revoking a token
  deletes it, but its name stays in the entries it already wrote. See
  [Personal MCP tokens](mcp-tokens.md#audit).

The entry is written **after** the action's transaction has ended, in a transaction of its own that
commits at once, so a `denied` or `failed` entry survives the rollback of the action it describes.
Events are dispatched only after a successful action has been audited. A failed audit write raises: it
is never swallowed, so an action does not quietly go unrecorded.

### Redacted from the stored inputs

Bast redacts the inputs before the entry reaches any audit sink, not inside the database sink, so
the rules below apply to every entry whichever sink receives it. The value becomes `"[redacted]"`;
the key stays:

- any key whose name contains password, passwd, secret, token, authorization, `api_key`
  (`api-key`, `apikey`), credential, cookie, `private_key` (`private-key`, `privatekey`) or
  session, in any case;
- every `field(hidden=True)` of the action's models (its resource, its record parameters, and any
  model whose `input_model()`, or a subclass of it, it takes), whatever the field is called: as an
  argument, inside a model input, or nested in a list, dict, type alias, TypedDict or dataclass.
  Any key with that name is redacted at any depth. A hidden field is redacted whether or not it is
  read-only. `read_only=False` is needed only for a generated create or update, or `Model.input_model()`,
  to accept the value, not for redaction.
  Hidden fields are found from the declared parameter types, so a model validated only inside a
  custom validator is not covered.
- every action input typed `SecretStr`, `SecretBytes` or `Secret[...]` (a `type` alias of one
  included), found the same way and redacted by name at any depth. A job's entries also redact a
  secret object passed in an untyped place (a `SecretStr` in a `dict[str, Any]`): the worker records
  the job's stored copy, redacted where each secret sat when it was queued.

The real `register` entry above stored
`{"email": "ada@example.com", "password": "[redacted]", "name": "Ada", "organization_name": "Acme"}`.

Secrets written inside free-text values are not redacted.

### Custom audit sinks

The `audit` feature installs a sink that writes to `bast_audit_entries`. You can replace it, or add
your own, through `bast.hooks`: an `AuditSink` is an object with `async record(entry: AuditRecord)`,
set as `Hooks.audit`. Bast redacts the entry's `inputs` (both kinds above) before it calls the sink,
so a custom sink never receives a hidden field or a secret-named key in clear. The database sink
then only converts the inputs to JSON; it does not redact a second time. The sink gets a redacted
copy built from plain dicts and lists: a tuple arrives as a list, a mapping subclass as a dict, and
a structure that contains itself shows as `"[circular]"`.

This holds for every entry Bast builds. If your own code builds an `AuditRecord` and hands it to a
sink, Bast is not in that path: redact the inputs yourself, by key name and by hidden field, before
you hand the record to the sink.

## Advanced use

- **Choose what is audited with `mutates`.** An action that only reads should say `mutates = False`;
  it then runs read-only and, by default, writes no entry. Add `audit_reads = True` where a read is
  itself sensitive.
- **Audit your own contexts.** Give a script `bast.context(actor=bast.system("seed"), org=None,
  label="seed")` and its writes are recorded under that label ([scripts and seeds](../how-to/scripts-and-seeds.md)).
- **Filter in SQL.** The table is plain: index it, partition it, or archive old rows with your
  database's own tools. Bast never deletes entries.

## Security considerations

- **The log holds personal data:** actor ids, record ids, the inputs of every write, and the client's IP address
  (`client_address`). Restrict who
  can read the table, and decide how long to keep it.
- **Redaction is by key name, and happens before any sink.** A secret passed under an ordinary key
  (`note`, `body`) or inside a free-text string is stored as written. Name secret fields
  `password`, `token` and so on, or mark them `field(hidden=True)`: that is redacted whether or not
  the field is read-only.
- **Errors are class names only.** The `error` column never holds an exception's text, since a message
  can carry anything the action saw.
- **Entries are not signed or write-once.** Anyone with write access to the database can change them.
  Give the application's user no `UPDATE` or `DELETE` on `bast_audit_entries` if you need that.
- **Password reset and queued mail are not stored in the log:** mail jobs are not audited
  (`mutates = False`), because an entry would hold reset tokens ([mail](mail.md)).

## Limitations

- Only database-backed: the `audit` feature needs `database`, and entries go to one table.
- Mutating actions only, by default. Changes made through raw SQL or outside Bast are not seen.
- No before-and-after values: an entry records the inputs and the outcome, not the row's old and new
  contents.
- No retention, export or viewer; no REST or GraphQL access to the log.
- A `bast.context()` block records one entry for all its writes, not one per write.

## Common errors

| Message | Cause | Fix |
|---|---|---|
| `'audit' needs 'database': add it to features in config/app.py` | `audit` is on without `database` | add `database` |
| An action fails with the audit write's own error | the database refused the entry (table missing, connection lost) | run `panther migration:create` and `migration:run` after turning `audit` on |
| Every audited request is a `500` after an upgrade; the database says `bast_audit_entries` has no column `chunks`, `credential` or `client_address` | the table predates the column, and every entry writes it | run `panther migration:create` and `migration:run` ([`UPGRADE.md`](https://github.com/moluwole/Bast/blob/main/UPGRADE.md)) |
| `ValueError: Audit error must be an exception class name, not exception text` | code calling `bast.audit.record` (internal) passed text as `error` | pass the class name; you should not need to call it |
| Entries missing for a read | the action is `mutates = False` | set `audit_reads = True` on it |

## Settings

None.

## Related

- Reference: [the kernel](../reference/bast.md) (`AuditEntry`, `Action.audit_reads`).
- Concepts: [the action pipeline](../architecture/action-pipeline.md),
  [transactions and events](../architecture/transactions-and-events.md),
  [actions](../actions.md), [events](events.md).
- Guides: [scripts and seeds](../how-to/scripts-and-seeds.md), [protect an action](../how-to/protect-an-action.md),
  [the change log](../how-to/change-log.md).
