# Schedule a recurring job

`panther scheduler` queues a job whenever a cron entry matches, and a worker runs it. This page adds
one entry to `config/schedule.py` and runs the scheduler beside a worker.

## Before you start

- A working job and the setup from [Run a background job](background-job.md): the `jobs` feature,
  Redis and a worker. The scheduler needs `QUEUE_DRIVER=redis` and refuses the memory driver.
- A job whose inputs you can write down in advance. A scheduled job takes the same inputs on every
  fire.

## Steps

1. **Declare the schedule** in `config/schedule.py`, next to `config/app.py`, as a list named
   `schedule`:

    ```python
    # config/schedule.py
    from bast import Schedule, every_minutes

    from actions.summarise import SummariseNotebook

    schedule = [
        Schedule("summarise-work", SummariseNotebook, every_minutes(1), inputs={"notebook_id": 1}, organization=1),
    ]
    ```

    | Field | Meaning |
    |---|---|
    | `name` | unique; lowercase letters, digits, `_`, `.`, `-`, at most 64. Names the entry and its actor |
    | `job` | the `Job` class |
    | `cron` | five fields (minute hour day-of-month month day-of-week) or a helper |
    | `inputs` | the job's inputs, checked when the app starts |
    | `timezone` | an IANA name such as `Europe/London`. Default `UTC` |
    | `organization` | queue the job in this organization (needs `organizations`) |
    | `per_organization` | queue one job in every organization (needs `organizations`) |

    **Set `organization=` when `organizations` is on.** A scheduled job runs in no organization unless
    the entry names one, and with `organizations` on every query on a tenant model then finds nothing: the
    job's `notebook` record parameter would be `NotFound`. `organization=1` queues the job in organization
    1; `per_organization=True` queues one in every organization instead. See
    [Scheduling](../features/scheduling.md#who-runs-it).

    The helpers return a cron string: `every_minutes(n)`, `hourly(minute=0)`, `daily(at="00:00")`,
    `weekly(day, at="00:00")` with `"mon"` to `"sun"`, and `monthly(day=1, at="00:00")`. For example,
    `weekly("mon", "07:00")` is `0 7 * * 1`.

2. **Check it loads.** A bad entry stops the app at start-up, naming the entry. A cron of
   `61 * * * *` gives:

    ```text
    Error: Importing app module 'app' failed: ConfigurationError: config/schedule.py: schedule entry 'summarise-work': cron '61 * * * *' is not valid: invalid minute field '61': '61' is outside 0-59
    ```

3. **Run the scheduler** next to a worker, with the same environment. A worker imports the job file when
   it starts, so restart it after you add or change a job (and restart the scheduler after you change
   `config/schedule.py`):

    ```sh
    panther worker
    panther scheduler
    ```

    ```text
    summarise-work */1 * * * * UTC 2026-12-05T00:14:00Z
    Scheduler serving 1 entry
    queued summarise-work as job AIsWNQiiU5bVEKHcSGuiRG
    queued summarise-work as job xeTxARIe8_t3vUSqG9NALJ
    ```

    On start the scheduler prints one line per entry: the name, its cron, the time zone and the next
    fire in UTC. Then it prints `queued NAME as job ID` for each job as it queues it. It wakes once a
    minute, so the finest granularity is one minute. A worker runs each queued job like any other, and
    the job's status is readable by its id.

4. **Run one scheduler per deployment, or more.** Each fire is claimed in Redis under the entry name
   and the fire's UTC minute, and only the scheduler that wins the claim queues the job. Running two
   schedulers for safety does not run a job twice. The scheduler queues; it does not run jobs. Without
   a worker, queued jobs wait.

## Verify

Within a minute of starting both processes, the worker prints the job's line:

```text
notebook 1 has 2 notes
summarise_notebook sj1JH-4CUivehKrz6WeVdW succeeded attempts=1
```

`panther scheduler` stops cleanly on `SIGTERM` or `SIGINT` (a second signal quits at once).

## Troubleshooting

| What you see | Cause and fix |
|---|---|
| `config/schedule.py has no entries: nothing to schedule` | The `schedule` list is empty or missing |
| `config/schedule.py was not read: ...` | The app gives its `features` in code without a `config_package`, so no schedule is read. Pass `config_package` to `Bast(...)` |
| The scheduler refuses the memory driver | Use `QUEUE_DRIVER=redis` |
| Jobs are queued but never run | No worker is running, or it does not serve the job's queue |
| A job fires an hour off after a clock change | Entries follow their time zone. Daylight saving rules are on the [scheduling page](../features/scheduling.md#daylight-saving) |
| Start-up refuses an entry's `organization` | The id does not exist. The error names the entry and the id |

## Related

- [The scheduling feature](../features/scheduling.md)
- [Run a background job](background-job.md)
- [The jobs feature](../features/jobs.md)
