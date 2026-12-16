# Run a background job

A job is an action that is queued instead of run. A request queues it and answers at once, and a worker
runs it later. This page writes a job, queues it from an action, runs a worker, reads the job's status,
and recovers a job that failed.

## Before you start

- An app with `database`, `auth` and `jobs` on:

    ```python
    # config/app.py
    features = ["database", "auth", "jobs"]
    ```

- Redis 7 (or Valkey 7 or 8), one server, not a cluster, and `pip install -e ".[jobs]"`.
- `REDIS_URL` set. Use a password in a real URL, `redis://:PASSWORD@host:6379/0`:

    ```sh
    # .env
    QUEUE_DRIVER=redis
    REDIS_URL=redis://localhost:6379/0
    ```

    Without `REDIS_URL`, start-up stops with
    `'jobs' needs REDIS_URL (or QUEUE_DRIVER=memory): set it in the environment or .env`.

## Steps

1. **Write the job.** A `Job` is written like an action: a docstring, a `policy` and a typed `handle`.

    ```python
    # actions/summarise.py
    import logging

    from bast import Action, Context, Job

    from models.notes import Note, Notebook

    log = logging.getLogger("notes")


    class SummariseNotebook(Job):
        """Count a notebook's notes and report progress as it goes."""

        policy = "notebooks.summarise"
        timeout = 120  # seconds a run may take (default 300)
        retries = 2    # extra tries after a failure (default 3)

        async def handle(self, ctx: Context, notebook: Notebook) -> None:
            notes = await Note.where(notebook_id=notebook.id).get()
            for done, note in enumerate(notes, start=1):
                await ctx.progress(done, len(notes), f"read {note.title}")
            log.warning("notebook %s has %s notes", notebook.id, len(notes))
    ```

    | Attribute | Default | Meaning |
    |---|---|---|
    | `queue` | `"default"` | the queue it waits in |
    | `retries` | `3` | how many times a failed run is tried again |
    | `backoff` | `5.0` | seconds before the first retry; retry *n* waits `backoff * 2**(n-1)`, at most an hour |
    | `timeout` | `300.0` | seconds a run may take; then it is cancelled and counts as failed |

    A job has no REST or GraphQL route of its own: the only way in is `dispatch`. It needs a registered
    policy like any action, and every attempt is audited.

    The policy name has to be registered, or the app refuses to build (`panther migration:create` fails
    with `Unregistered policies: notebooks.summarise`). Register it next to the notes policies:

    ```python
    # policies/summarise.py
    from typing import Any

    from bast import Actor, policy


    @policy("notebooks.summarise")
    def can_summarise(actor: Actor, record: Any | None = None) -> bool:
        """Anyone who is signed in."""
        return actor.type != "anonymous"
    ```

2. **Queue it from an action.** `dispatch` returns the job's id:

    ```python
    # actions/summarise.py
    class RequestNotebookSummary(Action):
        """Queue a summary of a notebook; the answer comes back at once."""

        policy = "notebooks.summarise"

        async def handle(self, ctx: Context, notebook: Notebook) -> dict[str, str]:
            return {"job_id": await SummariseNotebook.dispatch(notebook_id=notebook.id)}
    ```

    Inside an action, `dispatch` checks the inputs and the job's policy for the caller now, and queues
    the job only after the action commits. If the action rolls back, the job never existed. The job runs
    as the same actor, in the same organization. A delay is `dispatch(notebook_id=1, delay=60)`.
    Called outside any context (a script), the job runs as a system actor named `dispatch`.

3. **Run the app and a worker**, in two terminals with the same environment:

    ```sh
    panther run
    panther worker
    ```

    ```text
    Worker serving default, mail (concurrency 4)
    ```

    A worker serves the `default` and `mail` queues, four jobs at once. `--queue NAME` (repeatable)
    replaces both queues, and `--concurrency N` sets the number of jobs at once (1 to 256).

4. **Queue a job and read its status:**

    ```sh
    curl -s -X POST localhost:8000/api/notebooks/1/request-summary -H "Authorization: Bearer $TOKEN"
    ```

    ```json
    {"job_id":"IZqQpU95r2lTEjB6q38cCg"}
    ```

    ```sh
    curl -s -X POST localhost:8000/api/jobs/status -H "Authorization: Bearer $TOKEN" \
      -d '{"job_id":"IZqQpU95r2lTEjB6q38cCg"}'
    ```

    ```json
    {"id":"IZqQpU95r2lTEjB6q38cCg","name":"summarise_notebook","state":"succeeded","attempts":1,"done":14,"total":14,"note":"read Two","error":null,"created_at":"2026-12-05T00:13:03.603530Z","finished_at":"2026-12-05T00:13:03.769334Z"}
    ```

    The worker prints one line when a job finishes:

    ```text
    notebook 1 has 14 notes
    summarise_notebook IZqQpU95r2lTEjB6q38cCg succeeded attempts=1
    ```

    Over GraphQL the same status is `{ jobStatus(jobId: "...") { state attempts done total note error } }`, an
    object you select fields from. The `state` is
    `queued`, `running`, `retrying`, `succeeded`, `failed` or `denied`. A job id that does not exist is `404 not_found`.
    The status stays readable for `JOB_STATUS_RETENTION` seconds after the job finishes.

## When a job fails

A job that raises is retried up to `retries` times with backoff. This job raises on purpose, with
`retries = 1` and `backoff = 1`:

```text
Job check_notebook (id 2HB5dVkkTwxNV5kqAMXscQ) attempt 1 failed: RuntimeError
...
check_notebook 2HB5dVkkTwxNV5kqAMXscQ retrying attempts=1
Job check_notebook (id 2HB5dVkkTwxNV5kqAMXscQ) attempt 2 failed: RuntimeError
...
check_notebook 2HB5dVkkTwxNV5kqAMXscQ failed attempts=2
```

After the last try the job is parked as `failed`. List and re-queue parked jobs:

```sh
panther jobs:failed
```

```text
ID NAME STATE ERROR ATTEMPTS FINISHED
2HB5dVkkTwxNV5kqAMXscQ check_notebook failed RuntimeError 2 2026-12-05T00:13:06Z
```

```sh
panther jobs:retry 2HB5dVkkTwxNV5kqAMXscQ
```

```text
Queued 2HB5dVkkTwxNV5kqAMXscQ again with its attempts reset
```

The status shows the exception's class name as `error`, never its text. Read the worker's log for the
traceback. Jobs are delivered at least once, so a job must be safe to run twice.

## Verify

- `panther worker` prints `Worker serving default, mail (concurrency 4)`.
- The `request-summary` call answers with a `job_id` at once, before the job has run.
- The status reaches `succeeded`, and the worker prints the `succeeded attempts=1` line.

## Troubleshooting

| What you see | Cause and fix |
|---|---|
| The status stays `queued` | No worker is running, or it serves other queues. Start `panther worker`, and check its `--queue` flags |
| `'jobs' needs REDIS_URL ...` at start-up | Set `REDIS_URL`, or `QUEUE_DRIVER=memory` for tests and scripts only |
| `panther worker` refuses to start with the memory driver | The memory queue lives in one process. Use Redis in production |
| `Could not queue job NAME ... ConnectionError` in the log | Redis was down when a committed action tried to queue the job. The action committed and the job is lost. Make the caller able to repeat the request |
| `ImportCustomers.handle cannot take delay: dispatch() uses those names` | A job input may not be named `delay` or `actor` |
| `ConfigurationError: ... is read-only: it cannot queue ..., which mutates` | An action with `mutates = False` cannot queue a job that writes |
| A job ends `failed` with `TimeoutError` | It ran past `timeout`. Raise the limit or split the work |

## Related

- [The jobs feature](../features/jobs.md)
- [Schedule a recurring job](recurring-job.md)
- [Testing jobs, mail and storage](../testing/jobs-mail-storage.md#jobs)
- [How jobs are delivered](../architecture/jobs.md)
