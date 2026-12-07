"""What the two apps of the ladder share: the rungs, the seed layout and the event log.

The ladder is six rungs of one shop API. Each rung turns on one more Bast feature, and its FastAPI
twin does the same extra work, written the way a typical team writes FastAPI:

| rung | Bast features                | endpoints                                                  |
|------|------------------------------|------------------------------------------------------------|
| 1    | none                         | `POST /api/quote`                                          |
| 2    | database                     | `GET /api/orders`, `POST /api/orders/{id}/approve`, public |
| 3    | + auth                       | the same; bearer token, global role `manager` approves     |
| 4    | + organizations              | the same; `X-Organization`, membership roles, clerk scope  |
| 5    | + audit                      | the same; an audit row and the `order.approved` event      |
| 6    | + jobs                       | approve only; it also queues a `notify_customer` job       |

Nothing here imports Bast or FastAPI: the seed script, both apps and the parity test all read it.
"""

import hashlib
import hmac
import re
from collections import deque
from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Final, cast

RUNGS: Final = (1, 2, 3, 4, 5, 6)


def auth_key(app_key: str) -> bytes:
    """The key access tokens are signed with: HMAC-SHA256 of APP_KEY over "bast.auth", as `bast.keys` derives it."""
    return hmac.new(app_key.encode(), b"bast.auth", hashlib.sha256).digest()


FEATURES: Final[dict[int, tuple[str, ...]]] = {
    1: (),
    2: ("database",),
    3: ("database", "auth"),
    4: ("database", "auth", "organizations"),
    5: ("database", "auth", "organizations", "audit"),
    6: ("database", "auth", "organizations", "audit", "jobs"),
}
"""The Bast features of each rung."""

CACHE_VARIANTS: Final = ("off", "on")
"""The cache rung (`bench.ladder.cache_app`, outside the ladder and its gate): rung 4's shop twice, with
`Meta.cached` off and on."""
CACHE_FEATURES: Final = ("database", "auth", "organizations", "cache")
CACHE_TTL: Final = 300
"""Seconds an entry of the cached app lives: longer than a run, so a run's misses are its first requests."""
CACHE_GET_IDS: Final = 99
"""The `get` of the cache rung reads orders 1..CACHE_GET_IDS of the first organization (a hot set)."""

UNIT_PRICE: Final = Decimal("12.50")
"""Rung 1: every symbol costs this much."""

# --- the shop ----------------------------------------------------------------------------------------

STAFF_ROLES: Final = ("owner", "admin", "manager", "clerk")
"""Roles that may list orders."""
MANAGER_ROLE: Final = "manager"
"""The role that approves pending orders."""
CLERK_ROLE: Final = "clerk"
CLERK_SEES_ALL_ROLES: Final = ("owner", "admin", "manager")
"""A clerk who also holds one of these sees every order (rung 4 and up)."""
CLERK_ORDER_LIMIT: Final = Decimal(1000)
"""Rung 4 and up: a clerk sees only orders below this total."""

# --- the seed layout ---------------------------------------------------------------------------------

LIST_ORDERS: Final = 10_000
"""Pending orders 1..LIST_ORDERS belong to the first organization: what the list benchmark pages through."""
APPROVE_FIRST_ID: Final = 1_000_000
APPROVE_ORDERS: Final = 2_000_000
"""Pending orders APPROVE_FIRST_ID.. belong to the second organization: the pool the approve benchmark
picks from at random (an order can only be approved once, so a large pool keeps repeat picks rare)."""
BIG_ORDER_TOTAL: Final = 5000
"""One extra order (id LIST_ORDERS + 1) too large for a clerk to see, for the clerk scope."""

LIST_ORG: Final = 1
APPROVE_ORG: Final = 2
OWNER_ID: Final = 1
MANAGER_ID: Final = 2
CLERK_ID: Final = 3
"""The users: an owner (organization 1), a manager (both organizations) and a clerk (both)."""

SEED_TIME: Final = datetime(2026, 1, 1, tzinfo=UTC)
"""Every seeded row is created and updated at this instant, so both apps list identical rows."""


def tables_of(rung: int) -> tuple[str, ...]:
    """The tables a rung's schema has that the seed fills, parents first."""
    tables = ["customers", "orders"] if rung >= 2 else []
    if rung >= 3:
        tables.insert(0, "users")
    if rung == 3:
        tables.append("user_roles")
    if rung >= 4:
        tables[:0] = ["organizations"]
        tables.append("memberships")
    if rung >= 5:
        tables.append("bast_audit_entries")  # rung 6's queue lives in Redis (or memory): no table
    return tuple(tables)


# --- the order.approved event (rung 5) ---------------------------------------------------------------


class EventLog:
    """What the `order.approved` handler does in both apps: count the event and remember the latest ids.

    Bounded, so a long load run does not grow it; the parity test reads it to compare the apps."""

    def __init__(self) -> None:
        self.count = 0
        self.recent: deque[int] = deque(maxlen=1000)

    def reset(self) -> None:
        self.count = 0
        self.recent.clear()


EVENTS: Final = EventLog()


async def order_approved(order_id: int) -> None:
    """The handler of the `order.approved` event, shared by both apps."""
    EVENTS.count += 1
    EVENTS.recent.append(order_id)


# --- the notify_customer job (rung 6) ----------------------------------------------------------------

NOTIFY_ACTION: Final = "notify_customer"
"""The audit `action` of the job: Bast names an action after its class (`NotifyCustomer`), so the
Celery twin writes this same string."""

NOTIFIED: Final = EventLog()
"""What the job does in both apps (stands in for sending the email, no network)."""


def notify_customer(order_id: int) -> None:
    """The work of the `notify_customer` job, shared by both apps (the Celery task is sync)."""
    NOTIFIED.count += 1
    NOTIFIED.recent.append(order_id)


async def customer_notified(order_id: int) -> None:
    """`notify_customer`, for Bast's async job."""
    notify_customer(order_id)


# --- the audit rows' redaction (the FastAPI twin, rungs 5 and 6) ------------------------------------

REDACTED: Final = "[redacted]"
SENSITIVE: Final = re.compile(
    r"password|passwd|secret|token|authorization|api[_-]?key|credential|cookie|private[_-]?key|session",
    re.IGNORECASE,
)
"""The pattern of `bast.audit`'s redaction, copied (the test compares the two): a baseline must not
depend on the framework it is measured against, and importing `bast.audit` would register Bast's
models in this process. Both twins (the FastAPI app and its Celery worker) use it."""


def redact(value: Any) -> Any:
    """`value` with every value under a sensitive key replaced by "[redacted]" (dicts and lists, recursively)."""
    if isinstance(value, Mapping):
        return {
            str(key): REDACTED if SENSITIVE.search(str(key)) else redact(item)
            for key, item in cast(Mapping[object, object], value).items()
        }
    if isinstance(value, list | tuple):
        return [redact(item) for item in cast(list[object] | tuple[object, ...], value)]
    return value
