# Write scripts and seeds

A script is any Python file that uses your models outside a request: a seed, an import, a one-off
repair. Bast has no unscoped back door to the database. A script opens a context that says who is acting
and in which organization, and everything it does is inside one transaction. This page writes a seed,
runs it, and shows what happens when it fails.

## Before you start

- An app with the `database` feature on and migrations applied (`panther migration:run`).
- The project root as the working directory, where `app.py` lives.
- With `organizations` on, the id of the organization the data belongs to.

## Steps

1. **Write the script.** Import `app` first: building the app connects the database. Then open a
   context with `bast.context`:

    ```python
    # scripts/seed.py
    import asyncio

    import bast

    from app import app  # building the app connects the database
    from models.notes import Note, Notebook


    async def main() -> None:
        async with bast.context(actor=bast.system("seed"), org=1, label="seed notes"):
            notebook = await Notebook.where(name="Work").first()
            if notebook is None:  # safe to run twice
                notebook = Notebook(name="Work")
                await notebook.save()
            if not await Note.where(notebook_id=notebook.id, title="Plan").count():
                await Note(notebook_id=notebook.id, title="Plan").save()
            print("notes in organization 1:", await Note.query().count())
        await app.database.engine.dispose()


    asyncio.run(main())
    ```

    - `actor=bast.system("seed")` is a system actor: it holds every role and skips scopes, which is what a
      seed wants. The name appears in the audit log. It cannot read another organization's rows.
    - `org=1` is the organization. Pass `org=None` when the `organizations` feature is off, or for
      models that are `global_model`. A global row of no organization that
      [links to an organization's records](../models.md#linking-to-an-organizations-records) needs that organization.
    - `label` names the audit entry. It defaults to `"context"`.
    - `await app.database.engine.dispose()` closes the connections so the script exits cleanly.

2. **Run it from the project root**, with the root on the Python path so `import app` works:

    ```sh
    PYTHONPATH=. python scripts/seed.py
    ```

    ```text
    notes in organization 1: 1
    ```

    A second run prints the same number: the script checks before it inserts, so it can run again. Make
    seeds safe to repeat, as here.

3. **Know what the context does.** It opens a database session and a transaction. It commits when the
   `async with` block ends cleanly and rolls back if the block raises:

    ```python
    # scripts/fail.py
    try:
        async with bast.context(actor=bast.system("seed"), org=1, label="bad seed"):
            await Note(notebook_id=1, title="Half").save()
            raise RuntimeError("stop")
    except RuntimeError:
        pass
    ```

    Afterwards the note `Half` is not in the database, and with `audit` on there is an entry
    `bad seed` with the outcome `failed`.

4. **Run an action instead, when the rule matters.** A context writes directly through models, so no
   policy is checked. When a script should obey the same rules as a caller (an import on behalf of a
   user), run the action as that user:

    ```python
    # scripts/pin_as_ada.py
    import asyncio

    import bast
    from bast import Actor, PolicyDenied

    from app import app


    async def main() -> None:
        pin_note = next(spec for spec in app.specs if spec.name == "pin_note")
        ada = Actor("user", "1")
        try:
            note = await bast.run_action(pin_note, {"note_id": 1}, actor=ada, organization_id=1, via="internal")
            print("pinned", note.id)
        except PolicyDenied as exc:
            print("refused:", exc)
        await app.database.engine.dispose()


    asyncio.run(main())
    ```

    ```text
    pinned 1
    ```

    `app.specs` lists every action spec; the name is the class name in snake case (`PinNote` is
    `pin_note`), and a record is passed as `<param>_id`. A policy that refuses raises `PolicyDenied`. A record the
    actor's scopes hide, or that does not exist, raises `NotFound`.

## What a context records

- Events the code emits (`ctx.emit`) are dispatched after the commit. With `defer_events=True` they stay
  in `ctx.pending_events` for you to dispatch. Pass the list to `dispatch` unchanged: it also holds one
  internal `bast.events.queued` entry for each queued handler.
- With `audit` on, a context that **wrote** anything records one audit entry when it ends: the label,
  the actor, the organization, and `succeeded`, `failed` or `unknown`. A context that only read records nothing.
  The second run of the seed above wrote nothing, so it left no entry.
- A job dispatched inside the context runs as the context's actor.

## Verify

```sh
sqlite3 app.db "select action, outcome from bast_audit_entries order by id desc limit 2"
```

```text
bad seed|failed
seed|succeeded
```

Use your own database's client. If the rows are missing, check that `DATABASE_URL` in the script's
environment is the one the app uses.

## Troubleshooting

| What you see | Cause and fix |
|---|---|
| `ModuleNotFoundError: No module named 'app'` | Python put `scripts/` on the path, not the project root. Run with `PYTHONPATH=.` from the root |
| `MissingContextError: No active Bast context` | A model call outside `async with bast.context(...)`. Wrap it |
| The script hangs at the end | The engine is still open. Add `await app.database.engine.dispose()` |
| A query finds no rows you can see in the database | Wrong `org`. A context sees only its organization's rows |
| `DATABASE_URL is not set` | The script ran where `.env` is not found. Run from the project root |

## Related

- [Concepts: outside actions](../concepts.md#outside-actions-bastcontext)
- [Contexts, transactions and errors](../orm/contexts.md)
- [Add organizations to an existing app](add-organizations.md)
- [Calling actions through every door](../testing/http.md#tips): seed through `bast.context` in tests
