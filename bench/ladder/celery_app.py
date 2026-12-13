"""The FastAPI twin's queue at rung 6: Celery on Redis, and the `notify_customer` task.

    REDIS_URL=redis://redis:6379/0 DATABASE_URL=postgresql+asyncpg://... \\
        celery -A bench.ladder.celery_app:celery worker --pool solo --without-heartbeat --without-gossip --without-mingle

(`--pool threads --concurrency 4` for four jobs at a time in one process.) The app is built from
REDIS_URL and DATABASE_URL only when the worker asks for `celery` (or `notify_customer`): importing
this module needs no environment. DATABASE_URL may be the async URL the FastAPI app uses; the
task, sync as Celery tasks typically are, opens it with the sync driver, psycopg2 (`sync_url`).

Configured as Bast's queue behaves (design 0002 rung 6): JSON messages, `task_acks_late` (at least
once), `task_track_started` (Bast keeps a running/succeeded status in Redis), results kept 7 days
(Bast's status retention), and Bast's job retry defaults: 3 retries, `5 * 2**(n-1)` seconds before
retry n, at most an hour, no jitter.

Every attempt does the work Bast's job pipeline does for a job (see `bast.jobs.runner` and
`bast.pipeline.run_action`), no more and no less:

1. look the actor up again, in a read-only transaction of its own: one query for the account and
   its membership in the organization (gone or inactive: denied, "Unauthenticated"; no longer a
   member: denied, "CallerDenied");
2. in the job's transaction, load the order in the organization with the clerk scope (missing:
   failed, "NotFound"), check the job's policy, the manager role (denied, "PolicyDenied"), do the
   work (`common.notify_customer`) and commit;
3. write the attempt's one audit row in its own transaction (action "notify_customer", via "job",
   Bast's outcome and error strings, the job's inputs `{"order_id": ...}`).

A refusal or a missing order is not retried (Bast parks those; Celery has no park: the task returns).
Any other error is audited "failed" with its class name and raised, so Celery retries it.

Not mirrored (Bast's own cost per job, which the twin skips):
- the envelope's HMAC signature, checked before the job runs;
- the database pool's pre-ping (Bast's `DATABASE_POOL_PRE_PING`, on by default): this engine has none;
- the fenced settle of a delivery (stale-delivery checks on the status, retry, park and ack);
- the `AttemptsExhausted` cap on redeliveries (Celery's `max_retries` counts failures only);
- the per-run time limit (`Job.timeout`, 300 s; Celery's solo and threads pools cannot enforce one);
- revalidating the job's inputs against its input model in the worker.

On the producer side, `.delay()` with the Redis result backend is three Redis commands: the LPUSH
of the message, and a SUBSCRIBE and an UNSUBSCRIBE on the task's result channel (the result
backend's producer side). Bast's enqueue is one Lua call. Celery's default is kept on purpose.

Nothing here imports Bast.
"""

import os
from collections.abc import Callable
from functools import cache
from typing import Any, Final, Literal
from weakref import WeakKeyDictionary

from celery import Celery  # pyright: ignore[reportMissingTypeStubs]
from sqlalchemy import Engine, and_, create_engine, make_url, select
from sqlalchemy.orm import Session, sessionmaker

from bench.ladder import common
from bench.ladder.models import AuditEntry, Membership, TenantOrder, User

NOTIFY_TASK: Final = "ladder.notify_customer"
"""The Celery name of the `notify_customer` task."""

RETRIES: Final = 3
BACKOFF: Final = 5
MAX_BACKOFF: Final = 3600
RESULT_EXPIRES: Final = 7 * 24 * 3600
"""Bast's job defaults: `Job.retries`, `Job.backoff`, the runner's MAX_BACKOFF, the status retention."""

_SYNC_DRIVERS: Final = {"postgresql+asyncpg": "postgresql+psycopg2", "sqlite+aiosqlite": "sqlite"}

Outcome = tuple[Literal["succeeded", "denied", "failed"], str | None]
Sessions = sessionmaker[Session]


def sync_url(url: str) -> str:
    """`url` with the sync driver the task uses (asyncpg -> psycopg2, aiosqlite -> sqlite); other drivers unchanged."""
    parsed = make_url(url)
    driver = _SYNC_DRIVERS.get(parsed.drivername)
    if driver is None:
        return url
    return parsed.set(drivername=driver).render_as_string(hide_password=False)


class Database:
    """The task's sync engine, created on the first job (so a process that only queues never opens it)."""

    def __init__(self, url: str) -> None:
        self.url = sync_url(url)
        self._engine: Engine | None = None
        self._sessions: Sessions | None = None

    def sessions(self) -> Sessions:
        if self._sessions is None:
            self._engine = create_engine(self.url)
            self._sessions = sessionmaker(self._engine, expire_on_commit=False)
        return self._sessions

    def dispose(self) -> None:
        if self._engine is not None:
            self._engine.dispose()
        self._engine = self._sessions = None


_DATABASES: Final[WeakKeyDictionary[Any, Database]] = WeakKeyDictionary()
"""The database of each Celery app `make_celery` built."""


def make_celery(redis_url: str, database_url: str) -> Any:
    """A Celery app on `redis_url` (broker and result backend) with the `notify_customer` task, whose
    jobs read and write `database_url`. (Typed `Any`: Celery ships no type information.)"""
    app: Any = Celery("ladder", broker=redis_url, backend=redis_url, set_as_current=False)
    app.conf.update(
        task_serializer="json",
        result_serializer="json",
        accept_content=["json"],
        task_acks_late=True,
        task_track_started=True,
        result_expires=RESULT_EXPIRES,
    )
    database = Database(database_url)
    _DATABASES[app] = database

    def notify_customer(order_id: int, user_id: int, organization_id: int) -> None:
        """Tell the customer their order was approved, as the manager who approved it."""
        run_notify(database.sessions(), order_id, user_id, organization_id)

    task: Callable[[Callable[..., None]], object] = app.task(
        name=NOTIFY_TASK,
        shared=False,  # this app's only: a shared task would reach every app built later (with this one's database)
        autoretry_for=(Exception,),
        max_retries=RETRIES,
        retry_backoff=BACKOFF,
        retry_backoff_max=MAX_BACKOFF,
        retry_jitter=False,
    )
    task(notify_customer)
    return app


def dispose(app: Any) -> None:
    """Close the sync engine of a Celery app `make_celery` built (tests)."""
    database = _DATABASES.get(app)
    if database is not None:
        database.dispose()


# --- one attempt ---------------------------------------------------------------------------------------


def run_notify(sessions: Sessions, order_id: int, user_id: int, organization_id: int) -> None:
    """One attempt of the job, audited; an unexpected error is audited "failed" and raised (Celery retries it)."""
    try:
        outcome, error = attempt(sessions, order_id, user_id, organization_id)
    except Exception as exc:
        write_job_audit(sessions, order_id, user_id, organization_id, "failed", type(exc).__name__)
        raise
    write_job_audit(sessions, order_id, user_id, organization_id, outcome, error)


def attempt(sessions: Sessions, order_id: int, user_id: int, organization_id: int) -> Outcome:
    """The attempt's work, up to its audit row: what Bast's runner and pipeline do for a job."""
    # The actor, looked up again: the account and its membership in one query, read-only.
    member = and_(Membership.user_id == User.id, Membership.organization_id == organization_id)
    with sessions() as session:
        found = session.execute(
            select(User.is_active, Membership.role).select_from(User).outerjoin(Membership, member).where(User.id == user_id)
        ).first()
    if found is None or not found.is_active:
        return "denied", "Unauthenticated"
    role: str | None = found.role
    if role is None:
        return "denied", "CallerDenied"
    roles = frozenset({role})

    # The job's transaction: the order in the organization, with the clerk scope; the policy; the work.
    with sessions() as session:
        query = select(TenantOrder).where(TenantOrder.id == order_id, TenantOrder.organization_id == organization_id)
        if common.CLERK_ROLE in roles and not any(r in roles for r in common.CLERK_SEES_ALL_ROLES):
            query = query.where(TenantOrder.total < common.CLERK_ORDER_LIMIT)
        order = session.scalars(query.limit(1)).first()
        if order is None:
            return "failed", "NotFound"  # rolled back on close
        if common.MANAGER_ROLE not in roles:
            return "denied", "PolicyDenied"
        common.notify_customer(order.id)
        session.commit()
    return "succeeded", None


def write_job_audit(
    sessions: Sessions,
    order_id: int,
    user_id: int,
    organization_id: int,
    outcome: str,
    error: str | None,
) -> None:
    """The attempt's one audit row, in its own session and transaction, committed at once."""
    with sessions() as session:
        session.add(
            AuditEntry(
                organization_id=organization_id,
                actor_type="user",
                actor_id=str(user_id),
                action=common.NOTIFY_ACTION,
                via="job",
                record_id=order_id,
                inputs=common.redact({"order_id": order_id}),
                outcome=outcome,
                error=error,
            )
        )
        session.commit()


# --- the worker's app ------------------------------------------------------------------------------------


@cache
def from_env() -> Any:
    """The worker's Celery app, from REDIS_URL and DATABASE_URL (built once)."""
    return make_celery(os.environ["REDIS_URL"], os.environ["DATABASE_URL"])


def __getattr__(name: str) -> Any:
    """`celery` and `notify_customer`, built from the environment on first use (`celery -A ...:celery`)."""
    if name == "celery":
        return from_env()
    if name == "notify_customer":
        return from_env().tasks[NOTIFY_TASK]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
