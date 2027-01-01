# Background work

!!! note "Where we are in the notes app"
    **Start:** the end of [Teams](organizations.md): `organizations` and `mail` are on, and invitations
    are written to `outbox/`. **End of this page:** the `jobs` feature is on. Pinning a note queues a
    **job** that mails its author a digest of their pinned notes, a separate action queues the same job
    on request and returns its id, and a **worker** process does the slow part. Arriving here first?
    Copy [`examples/notes`](https://github.com/moluwole/Bast/tree/main/examples/notes) and read this
    chapter against it.

!!! tip "A `401` on a call that used to work?"
    Access tokens last 15 minutes. Run the `TOKEN=` and `AUTH=` lines from
    [Teams](organizations.md#name-the-organization-in-every-call) again for a fresh one.

Sending an email takes as long as the mail provider takes. If the request waits for it, a slow
provider is a slow API, and a provider that is down is a failed request. A **job** is an action that
is queued instead of run. The request answers at once, and a **worker**, a separate process, runs the
job later, with retries.

This chapter has three parts: the pieces a job needs, a job of your own, and the event that starts it.

## What a job needs

Jobs need a queue that the app and the worker share. `QUEUE_DRIVER` picks it:

| Driver | Use it for | What runs the jobs |
|---|---|---|
| `redis` (the default) | development and production | `panther worker`, a separate process |
| `memory` | tests and scripts | nothing: only `run_pending()`, from your code |

The notes app uses Redis, as a real app would. Start one with Docker (any Redis 7 or Valkey 7 or 8
server on a single host works):

```sh
docker run -d --name notes-redis -p 6379:6379 redis:7
```

Turn the feature on. The `redis` package comes with the `jobs` extra, so install it
(`pip install -e ".[sqlite,auth,jobs]"` from the Bast checkout) if you have not:

```python
# config/app.py
features: list[str] = ["database", "auth", "organizations", "jobs", "mail"]
```

Without a Redis address the app refuses to start, and says how to fix it:

```text
Error: Importing app module 'app' failed: ConfigurationError: 'jobs' needs REDIS_URL (or QUEUE_DRIVER=memory): set it in the environment or .env
```

```sh
echo 'QUEUE_DRIVER=redis' >> .env
echo 'REDIS_URL=redis://localhost:6379/0' >> .env
```

Turning on `jobs` changes mail too. With `jobs` on, every message is queued as a job on the `mail`
queue and a worker sends it, so the app also needs `APP_KEY` (it already has one): queued mail is
encrypted with it, and queued jobs are signed with it.

## A job that mails a digest

A job is written like an action: a docstring, a `policy`, and a `handle` method. Instead of `Action`
it extends `Job`, and it is queued with `dispatch` instead of being served over REST and GraphQL.
This chapter's code is one new file, `actions/digest.py`. Read it in three parts.

```python title="actions/digest.py"
--8<-- "examples/notes/actions/digest.py"
```

**The job, `MailDigest`.** It runs in a worker, as the person who queued it and in their
organization. It finds the user, reads their pinned notes (the `own_notes_only` scope applies to a
job as it does to any caller), reports progress, and sends the mail with `bast.mail.send`. `timeout`
cancels a run that takes too long, and `retries` tries it again after a failure, waiting a little
longer each time. Delivery is at least once, so a job should be safe to run twice. A digest is.

**The action, `RequestDigest`.** It is an ordinary action that calls `MailDigest.dispatch()` and
returns the job's id. `dispatch` checks the job's policy for the caller now, so an API key is refused
here and not later in a worker. The job is queued only when the action commits.

**The event handler, `queue_digest`.** This is the "pin starts the job" part. `PinNote` emits
`note.pinned` after it commits ([Actions](../actions.md#transactions-and-events)). A handler runs
after the call's context has closed, so it has no caller and no organization. A job queued from a
handler would run as a system actor in no organization, which is not what you want here. The
handler opens a context for the note's author and organization and dispatches inside it. The id and
organization come from the saved note, never from a request, so this is safe. Do the same whenever a
handler queues work on someone's behalf.

Two small edits finish the code. A handler needs the note's organization, so declare the column that
the `organizations` feature already added. Bast generates `organization_id`; declaring it only
lets your code (and your type checker) read it. Add one line to `Note` in `models/notes.py`:

```python
    organization_id: int  # added by the organizations feature; declared so code can read it
```

The tables do not change, so there is nothing to migrate:

```sh
panther migration:create -m check
```

```text
No changes detected
```

Then register the policy for the job and the action. Only people get a digest, because it is mailed
to the account's email address. Add this to `policies/notes.py`, next to `notes.create`:

```python
policy("notes.digest")(is_user)
```

## Run it

You need three things running: Redis, the app, and a worker. Use a second terminal for the worker:

```sh
panther run
```

```sh
panther worker
```

```text
Worker serving default, mail (concurrency 4)
```

A worker serves the `default` queue (your jobs) and the `mail` queue (Bast's mail). It prints one line
for each job it finishes. Create a note in Ada's second notebook, `Home` (a notebook holds only three
pinned notes per author, and Ada has used up `Work`), and pin it:

=== "REST"

    ```sh
    curl -s localhost:8000/api/notes "${AUTH[@]}" -d '{"notebook_id":2,"title":"Fix the tap"}' | jq -c '{id, title}'
    curl -s -X POST localhost:8000/api/notes/6/pin "${AUTH[@]}" | jq -c '{id, title, pinned}'
    ```

    ```json
    {"id":6,"title":"Fix the tap"}
    {"id":6,"title":"Fix the tap","pinned":true}
    ```

=== "GraphQL"

    ```sh
    curl -s localhost:8000/graphql "${AUTH[@]}" \
      -d '{"query":"mutation { createNote(notebookId: 2, title: \"Fix the tap\") { id title } }"}'
    curl -s localhost:8000/graphql "${AUTH[@]}" \
      -d '{"query":"mutation { pinNote(noteId: 6) { id title pinned } }"}'
    ```

    ```json
    {"data":{"createNote":{"id":6,"title":"Fix the tap"}}}
    {"data":{"pinNote":{"id":6,"title":"Fix the tap","pinned":true}}}
    ```

The call answers at once. A moment later the worker prints two lines, the digest job and the mail job
that the digest queued:

```text
mail_digest X75WRv-f11gA81xalAGmcw succeeded attempts=1
mail.send i_raWocxTfdsExubYonN9g succeeded attempts=1
```

And the mail is in `outbox/`:

```text
From: Notes <notes@example.com>
To: ada@example.com
Subject: Your pinned notes

Hello Ada,

- Fix the tap
- Two
- Groceries
- Plan the week
```

Stop the worker, pin a note, and nothing is lost: the job waits in Redis until a worker starts.

## Ask for a digest, and read its status

`RequestDigest` queues the same job on demand and hands back the job's id:

=== "REST"

    ```sh
    curl -s -X POST localhost:8000/api/notes/digest "${AUTH[@]}"
    ```

    ```json
    {"job_id":"cFmPVki1qHq7YJm-BbL-9A"}
    ```

=== "GraphQL"

    ```sh
    curl -s localhost:8000/graphql "${AUTH[@]}" -d '{"query":"mutation { requestDigest }"}'
    ```

    ```json
    {"data":{"requestDigest":{"job_id":"1DEaPmQjxMfi4vapMMGZ5w"}}}
    ```

The `jobs` feature adds a built-in action, `job_status`, that takes the id:

=== "REST"

    ```sh
    curl -s localhost:8000/api/jobs/status "${AUTH[@]}" -d '{"job_id":"cFmPVki1qHq7YJm-BbL-9A"}'
    ```

    ```json
    {"id":"cFmPVki1qHq7YJm-BbL-9A","name":"mail_digest","state":"succeeded","attempts":1,"done":4,"total":4,"note":"digest sent","error":null,"created_at":"2026-12-04T23:50:18.798788Z","finished_at":"2026-12-04T23:50:19.297274Z"}
    ```

=== "GraphQL"

    ```sh
    curl -s localhost:8000/graphql "${AUTH[@]}" \
      -d '{"query":"{ jobStatus(jobId: \"cFmPVki1qHq7YJm-BbL-9A\") { id name state attempts done total note error createdAt finishedAt } }"}'
    ```

    The status is an object type, so you choose its fields. They are the keys of the REST body in camelCase
    (`createdAt`, `finishedAt`).

`state` is `queued`, `running`, `retrying`, `succeeded`, `failed` or `denied`. With no worker
running, a status stays `queued`; once a worker starts, it moves on. `done` and `total` come from the
`ctx.progress(...)` calls in the job. Only the person who queued a job (or an owner or admin of the
organization) can read its status. Everyone else, and an id that does not exist, gets the same
`404 not_found`, so nobody learns which ids exist. Bob asking for Ada's job:

```text
{"error":{"code":"not_found","message":"Not found","details":null}} [404]
```

An API key cannot ask for a digest, because `notes.digest` allows only people:

```text
{"error":{"code":"forbidden","message":"You are not allowed to do this","details":null}} [403]
```

## When a job fails

A job that raises an error is tried again with a growing wait, up to `retries` more times, and then
**parked** as `failed`. A job whose policy refuses it, or whose record is gone, is parked at once,
because trying again cannot help. List parked jobs, and queue one again when the cause is fixed:

```sh
panther jobs:failed
panther jobs:retry JOB_ID
```

```text
No parked jobs
```

A parked job keeps the name of its error class (for example `TimeoutError`) and never its message,
because a message can hold anything the job saw. See [Jobs](../features/jobs.md) for
retries, time limits and what happens when a worker dies mid-job.

!!! warning "Restart the worker when you change the code"
    `panther worker` imports your app once, when it starts. Restart it after you change a job, a
    policy or `config/app.py`, as you restart `panther run`. A worker built from older code can
    refuse jobs that the new app queued.

## What Bast does not do here

- **No `QUEUE_DRIVER=memory` in a running app.** With the memory driver the queue lives inside the
  process that queues. Nothing runs the jobs but `run_pending()`, which you call yourself. It is for
  tests ([Testing](testing.md#jobs-and-mail-without-a-worker)).
- **A Redis outage can lose a job.** If Redis is down at the moment a committed action tries to queue
  its job, the failure is logged and the job is not queued. The action has already committed.
- **At least once, not exactly once.** A job whose worker dies mid-run is delivered again.

## The notes app so far

```text
notes/
├── config/app.py           features = ["database", "auth", "organizations", "jobs", "mail"]
├── models/notes.py         Note declares organization_id
├── actions/digest.py       MailDigest (job), RequestDigest (action), queue_digest (handler)
├── policies/notes.py       notes.digest: people only
└── .env                    QUEUE_DRIVER=redis, REDIS_URL=redis://localhost:6379/0
```

Redis, `panther run` and `panther worker` are all running.

**Next:** [Attachments](attachments.md) turns on `storage`, so a note can carry files.
