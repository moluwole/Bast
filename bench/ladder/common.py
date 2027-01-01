"""What the two apps of the ladder share: the rungs, the seed layout and the event log.

The ladder is seven rungs of one shop. Each rung turns on one more Bast feature, and its FastAPI
twin does the same extra work, written the way a typical team writes FastAPI:

| rung | Bast features                | endpoints                                                  |
|------|------------------------------|------------------------------------------------------------|
| 1    | none                         | `POST /api/quote`                                          |
| 2    | database                     | `GET /api/orders`, `POST /api/orders/{id}/approve`, public |
| 3    | + auth                       | the same; bearer token, global role `manager` approves     |
| 4    | + organizations              | the same; `X-Organization`, membership roles, clerk scope  |
| 5    | + audit                      | the same; an audit row and the `order.approved` event      |
| 6    | + jobs                       | approve only; it also queues a `notify_customer` job       |
| 7    | rung 5's + views             | `GET /orders`: a signed-in HTML page of the first 25 orders |

Rung 7 branches off rung 5 (no jobs): the session cookie of a manager in the first organization signs
the page in, and the page lists that organization's orders through the same list action, policy and
clerk scope, rendered by a Jinja2 template (`bench/ladder/templates`, shared by both apps).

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

RUNGS: Final = (1, 2, 3, 4, 5, 6, 7)


def auth_key(app_key: str) -> bytes:
    """The key access tokens are signed with: HMAC-SHA256 of APP_KEY over "bast.auth", as `bast.keys` derives it."""
    return hmac.new(app_key.encode(), b"bast.auth", hashlib.sha256).digest()


PROTECTIONS_OFF: Final = {"AUTH_PROTECTIONS_OFF": "EMAIL_VERIFICATION,LOGIN_LOCKOUT_ATTEMPTS,SESSION_MAX_AGE"}
"""In every benchmark app's environment: the apps run as deployed ones (no `APP_ENV`, so `production`) with `auth`
but without `mail` or `rate_limits`, so they leave email verification, the sign-in lockout and the sign-in cap off,
and say so by name (`AUTH_PROTECTIONS_OFF`, 17tnw2bv6un). Turning them on would change what is measured."""


FEATURES: Final[dict[int, tuple[str, ...]]] = {
    1: (),
    2: ("database",),
    3: ("database", "auth"),
    4: ("database", "auth", "organizations"),
    5: ("database", "auth", "organizations", "audit"),
    6: ("database", "auth", "organizations", "audit", "jobs"),
    7: ("database", "auth", "organizations", "audit", "views"),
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
    if rung >= 7:
        tables.append("browser_sessions")
    return tuple(tables)


# --- the signed-in page (rung 7) ---------------------------------------------------------------------

PAGE_PATH: Final = "/orders"
"""Rung 7's page: the first page of the session organization's orders, as HTML."""
TEMPLATE: Final = "orders.html"
"""The page's template, in `bench/ladder/templates` (it extends `layout.html`); both apps render it."""

MANAGER_SESSION: Final = "ladder_manager_session_00000000000000000000"
CLERK_SESSION: Final = "ladder_clerk_session_0000000000000000000000"
"""The plain session ids (the cookie values) the seed stores the sha256 of: the manager's (what the load
sends) and the clerk's (for the parity test's clerk scope), both in LIST_ORG."""
SESSION_CSRF_SECRET: Final = "ladder_csrf_secret_000000000000000000000000"
"""The seeded sessions' CSRF secret (the page has no form: any value of the right shape)."""
SESSION_DAYS: Final = 3650
"""The seeded sessions expire this many days after the seed (Bast checks the expiry against the clock)."""

# Copied from Bast (the parity test compares them): the twin must not import the framework it is measured against.
SESSION_COOKIE: Final = "__Host-bast_session"
"""`bast.views.cookies.SESSION_COOKIE`: the session cookie's name (`Secure`, so a browser sends it over
https only; the benchmark sends it as a plain header over http)."""
SESSION_ID_SHAPE: Final = re.compile(r"[A-Za-z0-9_-]{43}")
"""The shape of a session id (43 url-safe base64 characters), as `bast.views.cookies` checks it."""
SESSION_IDLE_TIMEOUT: Final = 1800
"""`SESSION_IDLE_TIMEOUT`'s default: seconds a session may go unused."""
SESSION_TOUCH_EVERY: Final = 60
"""`bast.views.cookies.TOUCH_EVERY`: seconds between two writes of a session's last-seen time, at most."""
SIGN_IN_PATH: Final = "/sign-in"
"""`SIGN_IN_PATH`'s default: where an anonymous visitor is sent (with `?next=`)."""
PAGE_CSP: Final = "default-src 'self'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'; object-src 'none'"
"""`VIEWS_CSP`'s default (`bast.settings.DEFAULT_CSP`)."""


def session_hash(session_id: str) -> str:
    """The sha256 hex of a session id: all either app stores of it (`bast.views.cookies.hash_id`)."""
    return hashlib.sha256(session_id.encode()).hexdigest()


def touch_every(idle_timeout: int) -> int:
    """Seconds between two last-seen writes for `idle_timeout` (`SessionRecord.needs_touch`)."""
    return min(SESSION_TOUCH_EVERY, max(1, idle_timeout // 4))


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
