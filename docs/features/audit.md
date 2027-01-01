# Audit

The `audit` feature gives you **one audit entry for every mutating action** (create, update, any
custom action), whether it succeeded, was denied, failed or is unknown, with the door (`rest`, `graphql`, `tool`, `job`
or `internal`), the actor and the record, in the `bast_audit_entries` table. Reads are not audited unless
an action asks for it. Turn it on when you need to answer "who did what, and when?".

## Turning it on

```python
# config/app.py
features = ["database", "audit"]
```

Needs: `database`. No extra install; the [settings](#settings) say what is kept of personal data and for how long. Create the table with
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
entries at all, and a request is refused with
[`organization_required`](organizations.md#a-call-that-names-no-organization)):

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
| `inputs` | the action's inputs as JSON, with secrets redacted and [personal data](#personal-data) masked as the app says (emails, by default) |
| `outcome` | `succeeded`, `denied`, `failed` or `unknown` |
| `error` | the exception's class name on `failed`, `denied` and `unknown` (never its message; cut at 200 characters) |
| `credential` | the name of the [personal MCP token](mcp-tokens.md) a call came through, or, for an [OAuth connection](mcp-oauth.md#audit), the client's name and the host of its `client_id`; empty (`NULL`) for every other call |
| `chunks` | for a job attempt that ran a [chunked loop](jobs.md#chunked-commits) (`ctx.chunks`), the number of chunks it committed (`0` if it committed none); empty (`NULL`) for a job that never started one and for every other action |
| `client_address` | the caller's address after `TRUSTED_PROXIES` (`ctx.client_address`): the client behind a trusted proxy, otherwise the peer, kept as `AUDIT_CLIENT_ADDRESS` says: by default only its network (`203.0.113.0` for `203.0.113.7`; see [personal data](#personal-data)). Up to 45 characters. Empty (`NULL`) for a job and for any call with no network caller. Recorded on succeeded, denied, failed and refused-caller entries, and on the entries of a failed action's follow-ups. |
| `created_at`, `updated_at` | when |

What gets an entry:

- **A completed action** is `succeeded`. A policy refusal (at any point) is `denied`. Any other
  exception, a cancellation included, is `failed` with its class name.
- **A call cancelled while it was being committed** is `succeeded` or `failed`, as the database answers. If it does not
  answer within 5 seconds, the entry is `unknown`: the change may or may not be saved. Check the data of these entries
  (`AuditEntry.where(outcome="unknown")`). A database that does not answer may refuse the entry too: Bast then logs an
  error naming the action, the organization and the record. See
  [cancelled during the commit](database.md#cancelled-during-the-commit).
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
- **OAuth connections:** a call made through one stores `Name (host)` in `credential`, such as
  `ChatGPT (chatgpt.com)`; the host is the one of the client's `client_id` URL. See
  [OAuth sign-in for MCP clients](mcp-oauth.md#audit).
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

### Values JSON cannot hold

A database's JSON refuses a few values a caller can send. The entry stores them as text, in `inputs` and in the
[change log](../how-to/change-log.md), so the caller gets the action's own answer and the entry is written on every
database:

| In the inputs | Stored as |
|---|---|
| a NUL character | the six characters `\u0000` |
| half of a surrogate pair on its own (it is not valid Unicode) | its escape, such as `\ud800` |
| a float that is not a number, or is infinite | `"nan"`, `"inf"` or `"-inf"` (`null` inside an untyped set) |
| a whole number past the range of a float (over 308 digits) | its digits, as text (in hexadecimal over 4,300 digits) |
| an input with no JSON form, such as bytes that are not UTF-8, or whose own serializer fails | `"[not JSON]"`, in place of that input |

Dictionary keys are stored the same way. If two keys become the same text, the later one gets a number
(`a\u0000 (2)`), so neither is lost. A caller who types the six characters `\u0000` leaves the same entry as one who
sends a NUL, so the entry alone does not tell you which it was. If your own serializer
turns a dictionary into text, or shortens its keys, a key with half of a surrogate pair may be stored altered.

### Large values

What an entry keeps of each input is limited. **An input of up to 10,000 characters is kept whole.** Of a larger one the
entry keeps at most 10,000 characters, and says what it cut:

| In an input over 10,000 characters | Kept | The mark |
|---|---|---|
| a text or a dictionary key | its first 1,000 characters | `... [100,000 characters]` after them: the full length |
| a list | the items that fit | its last item, such as `"[24,000 more items]"` |
| a dictionary | the keys that fit | a key `"[more]"`, such as `"[more]": "7,000 more keys"` (`"[more] (2)"` when a kept key has that name) |

So a text of 10,000 characters is whole, and one of 10,001 keeps only its first 1,000. Nesting stops at 20 levels in an
input of any size: a list or dictionary deeper than that is `"[nested too deep]"`.

- The limits are fixed: there is no setting for them.
- Each input of an action has its own limit, so a large one takes no room from the others. Inside one input, what comes
  first is kept.
- The size is counted in characters of the input, not in what JSON escaping adds. So an input full of quotes, control
  characters, accented letters or emoji can take up to twelve times as many characters in the database.
- The brackets, commas, colons and quotes around the values of a list or dictionary count. A value
  [stored as text](#values-json-cannot-hold) counts as that text: a NUL is the six characters of `\u0000`.
- Values are redacted, masked and hashed before they are cut, so a cut never leaves part of a digest or of a masked value.
- A mark is plain text, so a caller can send one that looks the same.
- In an entry you build yourself with `bast.hooks.audit_record()`, each input is limited, but not how many there are, nor
  their names. If a caller chooses the keys, pass them under one name, `inputs={"payload": data}`, so they share one limit.
- An audit sink [of your own](#custom-audit-sinks) gets the inputs whole. Only Bast's table is limited.

The [change log](../how-to/change-log.md) follows the same rule. If you need the whole of a large value later, store it
yourself, in a record or a [file](storage.md).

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
`{"email": "a***@example.com", "password": "[redacted]", "name": "Ada", "organization_name": "Acme"}`: the password
as a secret, the email masked as [personal data](#personal-data).

Secrets written inside free-text values are not redacted.

### Personal data

The audit log and the [change log](../how-to/change-log.md) keep personal data only as the app says. Bast's default
is the safer one:

| What | Default | To keep it whole |
|---|---|---|
| Keys masked in `inputs` (and in the change log's `changes` and `metadata`) | `email` and `new_email` (`bast.DEFAULT_AUDIT_REDACTION`) | `Bast(audit_redaction={})` |
| `client_address` (both logs) | its network: IPv4 `/24`, IPv6 `/48` (`AUDIT_CLIENT_ADDRESS=truncate`) | `AUDIT_CLIENT_ADDRESS=keep` |
| The change log's `user_agent` | kept (`AUDIT_USER_AGENT=keep`) | (it is kept) |
| How long entries are kept | 365 days (`AUDIT_RETENTION_DAYS`, `CHANGE_LOG_RETENTION_DAYS`), pruned only by [`panther audit:prune`](#retention-and-pruning) | `0` (for ever) |

Name the keys your app's personal data travels under, and what to do with each:

<!-- skip: next "needs a project with audit on (config/app.py) and a database" -->
```python
# app.py
import bast
from bast import Bast

app = Bast(audit_redaction={**bast.DEFAULT_AUDIT_REDACTION, "phone": "mask", "name": "remove", "tax_id": "hash"})
```

- **`remove`** stores `"[redacted]"`, as for a secret.
- **`mask`** keeps a hint: an email keeps its first character and its domain (`ada@example.com` is
  `a***@example.com`), another text its last two characters (`5551234567` is `***67`, and a text under five
  characters is `***`); a number, a list or an object is `"[redacted]"`. The domain stays whole, so a personal
  domain (`ada@lovelace.family`) still points at one person: use `remove` or `hash` for those. A text with more than 253
  characters after its `@` is no email address, and is masked as another text.
- **`hash`** stores `hmac:` and 32 hex digits, an HMAC-SHA256 keyed from `APP_KEY`: the same value always gives the
  same digest, so you can still find one person's entries without the log holding the value: the digest to search for is
  `bast.hooks.audit_record(..., inputs={"tax_id": value}).inputs["tax_id"]`. A digest is still personal data (pseudonymous, not
  anonymous), and rotating `APP_KEY` changes every digest from then on. `hash` needs `APP_KEY`; start-up refuses it
  without one.
  - Search with that recipe in a process where your app has been built: `audit_record` applies the app's policy
    once `Bast(...)` has installed it, and the default one before.
  - A digest is case-sensitive: lower-case an email (as Bast stores it) before you hash it to search.
  - For a value with few possibilities (a phone number, a national id), anyone holding `APP_KEY` can find it by
    hashing every candidate: use `remove` there if that matters.

An empty value (`None`) stays `None` in every mode: it is no personal data, and a field filled for the first time
must not read as if it had a value before.

A key matches by its exact name in any case (`email`, `Email`), at any depth (`{"members": [{"email": ...}]}`), never
by part of a name: `name` does not match `organization_name`. Your mapping replaces the default; start from
`bast.DEFAULT_AUDIT_REDACTION` to keep masking emails. Secrets are redacted first, and stay `"[redacted]"`.

What is stored changes; what the app sees does not. `ctx.client_address`, the rate limiter and the sign-in lockout
still see the whole address. The policy applies to the entries written from then on: entries already stored are not
rewritten. A personal value inside free text (`note: "call Ada on 555 0100"`) is not seen.

### Retention and pruning

Entries are deleted only when `panther audit:prune` runs: the retention settings are the cut-off it uses, never a
timer. Schedule it, as the database role that **owns** the tables (the role your migrations run as), so the app's own
role keeps `INSERT` and `SELECT` only:

```bash
# crontab: every night at 03:00
0 3 * * * cd /srv/app && DATABASE_URL="$OWNER_DATABASE_URL" panther audit:prune
5 3 * * * cd /srv/app && DATABASE_URL="$OWNER_DATABASE_URL" panther audit:prune --change-log
```

- Without options it deletes the audit log entries older than `AUDIT_RETENTION_DAYS` days (365 by default);
  `--older-than DAYS` overrides it. `--change-log` prunes the change log by `CHANGE_LOG_RETENTION_DAYS` instead.
  A setting of `0` keeps entries for ever: the command then refuses unless you pass `--older-than`.
- `--dry-run` prints how many entries would go and deletes nothing.
- It deletes in batches of 10,000 ids, each in its own transaction. For the change log, each batch drops the
  append-only triggers, deletes and recreates them (Bast's own statements), so the triggers are back after every
  batch and an app's write waits for one batch at most. On MySQL and MariaDB that DDL commits as it runs, so the table
  is unguarded while a batch runs: the command refuses there unless you pass `--yes` (add it to the cron line once you
  accept that).
  Every run there first puts back any trigger a killed run left missing, even with nothing to prune; after a failed
  batch it does the same, and if that fails too it logs that the triggers may be missing (the next run puts them back).
- Each prune that deleted leaves one audit entry of its own: action `audit.prune`, actor `system:audit-prune`, inputs
  `{"table": ..., "older_than": ..., "deleted": ...}`. A prune that fails after some batches committed records what
  they deleted, with outcome `failed` and the error's class, then raises the error (if that entry cannot be written
  either, the count is logged instead).
- Run as the app's `INSERT` and `SELECT` role, the database refuses the delete (or, for the change log, the trigger
  drop), and the command says so.
- An entry goes only if its `created_at` is before the cut-off. The ids bound each batch, so an entry with a newer
  `created_at` stays whatever its id (a server whose clock was set back, rows imported with their own dates).

**Erasing one person** (a right-to-erasure request) is not a command: delete or update their rows as the owner role,
narrowed to their `actor_id` and the `record_id`s of their records, and search `inputs` for their other details.
Entries with a masked email or a shortened address no longer pick out one person (`a***@example.com` matches many),
so an entry with no actor, such as a failed sign-in, may not be found. For
the change log, see [Retention and erasure](../how-to/change-log.md#retention-and-erasure).

### Custom audit sinks

The `audit` feature installs a sink that writes to `bast_audit_entries`. You can replace it, or add
your own, through `bast.hooks`: an `AuditSink` is an object with `async record(entry: AuditRecord)`,
set as `Hooks.audit`. Bast redacts the entry's `inputs` (both kinds above) before it calls the sink,
so a custom sink never receives a hidden field or a secret-named key in clear. The database sink
then only converts the inputs to JSON, with [the values JSON cannot hold](#values-json-cannot-hold) as text; it does
not redact a second time. A custom sink gets those values as they were sent, and
[large values](#large-values) whole. The sink gets a redacted
copy built from plain dicts and lists: a tuple arrives as a list, a mapping subclass as a dict, and
a structure that contains itself shows as `"[circular]"`.

This holds for every entry Bast builds: they all come from one builder, `bast.hooks.audit_record(...)`, which
redacts secrets, applies the app's [personal data](#personal-data) policy and its address mode. If your own code
builds an entry for a sink, build it with `audit_record` too (it takes the `AuditRecord` fields by name), so the
same policy applies; an `AuditRecord(...)` you build by hand is handed over as it is.

## Advanced use

- **Choose what is audited with `mutates`.** An action that only reads should say `mutates = False`;
  it then runs read-only and, by default, writes no entry. Add `audit_reads = True` where a read is
  itself sensitive.
- **Audit your own contexts.** Give a script `bast.context(actor=bast.system("seed"), org=None,
  label="seed")` and its writes are recorded under that label ([scripts and seeds](../how-to/scripts-and-seeds.md)).
- **Filter in SQL.** The table is plain: index it, partition it, or archive old rows with your
  database's own tools. Bast deletes entries only when [`panther audit:prune`](#retention-and-pruning) runs.

## Security considerations

- **The log holds personal data:** actor ids, record ids, the inputs of every write, and the client's network
  (`client_address`). By default emails are masked, the address is cut to its network and entries are kept 365 days,
  pruned when `panther audit:prune` runs. List the other keys your app's personal data travels under
  ([personal data](#personal-data)), restrict who can read the table, and schedule the prune.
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
- No export or viewer; no REST or GraphQL access to the log. Retention is a command you schedule, not a timer.
- A `bast.context()` block records one entry for all its writes, not one per write.

## Common errors

| Message | Cause | Fix |
|---|---|---|
| `'audit' needs 'database': add it to features in config/app.py` | `audit` is on without `database` | add `database` |
| An action fails with the audit write's own error | the database refused the entry (table missing, connection lost) | run `panther migration:create` and `migration:run` after turning `audit` on |
| Every audited request is a `500` after an upgrade; the database says `bast_audit_entries` has no column `chunks`, `credential` or `client_address` | the table predates the column, and every entry writes it | run `panther migration:create` and `migration:run` ([`UPGRADE.md`](https://github.com/moluwole/Bast/blob/main/UPGRADE.md)) |
| `ValueError: Audit error must be an exception class name, not exception text` | code calling `bast.audit.record` (internal) passed text as `error` | pass the class name; you should not need to call it |
| Entries missing for a read | the action is `mutates = False` | set `audit_reads = True` on it |
| `audit_redaction's 'hash' needs APP_KEY (at least 32 bytes)` | a key is hashed and `APP_KEY` is unset or short | set `APP_KEY`, or use `mask` or `remove` |
| `audit_redaction needs the 'audit' feature` | `Bast(audit_redaction=...)` without `audit` | turn `audit` on, or drop the argument |
| `Entries are kept for ever (AUDIT_RETENTION_DAYS=0): pass --older-than DAYS to prune.` | `panther audit:prune` with a retention of `0` | pass `--older-than`, or set the retention |
| `The prune failed (run it as the role that owns the tables ...)` with `permission denied` (or, for `--change-log` on PostgreSQL, `must be owner of relation bast_changes`) | the command ran as the app's `INSERT` and `SELECT` role | run it with `DATABASE_URL` naming the owner role |
| `On MySQL and MariaDB the change log is unguarded while each batch runs ...: pass --yes` | `audit:prune --change-log` on MySQL or MariaDB | pass `--yes` once you accept it |

## Settings

| Setting | Default | Meaning |
|---|---|---|
| `AUDIT_CLIENT_ADDRESS` | `truncate` | What both logs keep of the caller's address: `truncate` (IPv4 `/24`, IPv6 `/48`; a value that is no IP address is not kept), `keep`, or `drop` |
| `AUDIT_USER_AGENT` | `keep` | Whether the change log keeps the caller's `User-Agent`: `keep` or `drop` |
| `AUDIT_RETENTION_DAYS` | `365` | Days an audit log entry is kept, the cut-off of `panther audit:prune`; `0` for ever |
| `CHANGE_LOG_RETENTION_DAYS` | `365` | Days a change log entry is kept, the cut-off of `panther audit:prune --change-log`; `0` for ever |

And in code, `Bast(audit_redaction={...})`: the keys masked, removed or hashed ([personal data](#personal-data)).

## Related

- Reference: [the kernel](../reference/bast.md) (`AuditEntry`, `Action.audit_reads`).
- Concepts: [the action pipeline](../architecture/action-pipeline.md),
  [transactions and events](../architecture/transactions-and-events.md),
  [actions](../actions.md), [events](events.md).
- Guides: [scripts and seeds](../how-to/scripts-and-seeds.md), [protect an action](../how-to/protect-an-action.md),
  [the change log](../how-to/change-log.md).
