"""The subscriptions rung: how many events a second one Bast process delivers to N GraphQL subscribers, and how
long an event takes to reach the last of them; and the paths around it: refused receiver groups, the per-event
`busy` bound, slow consumers at the default send queue, and a soak with churn.

    python -m bench.ladder.subscriptions --subscribers 200 --publishes 100 --runs 3
        [--event created|updated|deleted|json] [--selection flat|relation] [--callers N] [--refused-groups N]
        [--open-loop [--max-in-flight 64]] [--burst 16] [--client-processes N] [--no-realtime]
        [--url ws://host:port/graphql] [--out bench/ladder/results-subscriptions.json --label NAME]
    python -m bench.ladder.subscriptions --busy 3 --subscribers 50 [--callers N]
    python -m bench.ladder.subscriptions --slow-consumers 10 --subscribers 100 [--slow-publishes 20000]
        [--in-flight 8]
    python -m bench.ladder.subscriptions --soak 600 --subscribers 100 [--churn 5] [--rate 20] [--callers N]

Without `--url` it starts the rung's app (`bench.ladder.subscriptions_app`, SQLite) under Granian with one
worker on a free local port, as the realtime rung does, and stops it after. Needs `pip install -e ".[dev]"`
(Granian, the `websockets` and `httpx` clients). The load client runs in this process (its fan-out
subscribers, with `--client-processes N`, in N processes of their own), so on one machine it competes with the
server for CPU: the numbers depend on the machine and on what else runs on it, are comparable
only from run to run on the same quiet machine, and are not a gate. With `--url` the server must be this app (a
`Tick` model with a `board`, `bump` and `bench_stats` actions, realtime door), and `--callers` must be 1, with
no `--refused-groups`.

Each run starts a fresh server (a fresh database); the report gives every run, with the load average before and
after it, and the median of each measure. With `--out` and `--label` the report is stored under
`configurations.<label>` of that file, beside the others. Read the numbers as:

- **Latency is end to end.** For each publish: from just before the publishing request is sent until the last
  of the N subscribers has received the event (`e2e_p50_ms`, `e2e_p95_ms`, `e2e_p99_ms`), on this machine's
  one clock. The median of each measure comes with its `range` over the runs.
- **Closed loop.** One publisher sends a request and waits for the answer before the next: the rate is what the
  server delivered at that pace, not a ceiling.
- **Open loop** (`--open-loop`, not with `deleted`). The same publishes with 1, 2, 4, ... in flight, until the
  delivered rate stops rising (two steps in a row under 5% above the best), `--max-in-flight`, or a step in
  which the server closes subscribers (`closed_subscribers` on that step, `stopped_by_closes`; the steps past it
  would run on fewer). The best rate of a step that closed no one is the ceiling, reported with the in-flight
  count and latency it was reached at.
- **Burst** (`--burst IN_FLIGHT`, not with `deleted`). After the closed loop (and the open loop, if asked for),
  one round of `--publishes` at IN_FLIGHT in flight: the subscribers the server closed in it
  (`closed_subscribers`) and its close decisions by code, and what the round cost each side: the CPU seconds of
  the server's processes, of each client process holding subscribers (`client_cpu_s`) and of this one
  (`publisher_cpu_s`; with one process the same), each also as a share of the round's wall time (1.0 is one
  core busy all the round; the server's can pass 1.0, as Granian writes from threads of its own), and each
  client process's longest event-loop stall (`client_loop_lag_max_ms`: how late a 10 ms sleep woke at worst;
  a process stalled that long read none of its sockets). A client process near 1.0, or stalled for about as
  long as the server's send queue lasts (256 frames at the round's per-socket rate), explains closes from the
  client's side. And the most bytes one socket of each client process had waiting unread in the kernel
  (`client_unread_max_bytes`, read every 50 ms with FIONREAD, beside `client_receive_buffer_bytes`): the
  server's writes stall, and its send queue fills to a 1013, only once a socket's receive buffer is full, so a
  socket near its buffer was not read fast enough, and closes while every socket stays near 0 are the server's.
  A client process runs the stall and unread measures over every round (it cannot tell the burst from the
  others), about 1% more work in its loop; this process runs them over the burst only.
- **Client processes** (`--client-processes N`, the fan-out only, not with `deleted`). The fan-out's sockets are
  dealt round-robin to N processes (`python -c`, commands and answers as JSON lines on their stdin and
  stdout; socket i signs in as it would in one process); this process publishes, keeps the refused sockets
  and the realtime phase, and merges what each received and when. Latency stays on one clock:
  `time.perf_counter` is machine-wide, which each process's is checked to be at its start.
- **The event** (`--event`). `created`: `POST /api/ticks`, subscribed with `tickCreated`. `updated`:
  `PATCH /api/ticks/<id>` over a pool of `UPDATE_POOL` ticks in turn, subscribed with `tickUpdated` (every
  record; the pool keeps two updates of one record from waiting together, which the server folds into one).
  `deleted`: `DELETE /api/ticks/<id>`; `tickDeleted(id)` names one record and ends after it, and a socket may
  start 20 subscriptions at once and 5 a second after, so the deletes go in batches of `DELETE_BATCH`: create
  the batch, every socket subscribes to each record of it (one record at a time, waiting until the server
  holds them: each check reads the record, and a burst can outwait the 5 s bound on a check's turn; one
  refused `busy` that way is subscribed again after the `retryAfter` it gave, counted in `subscribe_retries`),
  delete them one at a time, wait for the subscribe allowance to refill. `json`: the `ping` action emits a declared JSON
  event, subscribed with `ticksPinged`, its policy checked per receiver group.
- **What each event costs.** After the commit the server publishes; for a record event it re-reads the record
  once for each receiver group (distinct caller: actor and organization) among the subscribers, through their
  list scopes and `get` policy, and renders the query for each group and document. `--selection relation` adds
  the tick's `board` to the selection: one relation load per receiver group per event. `--callers N` spreads
  the sockets round-robin over N signed-in users, so N receiver groups; with 1 (the default) every socket is
  anonymous, one group, the cheapest case. `--refused-groups N` (`created` and `updated`) adds N sockets, each
  signed in as a user whom `ticks.get` refuses: N more re-reads per event that find nothing to deliver. They
  must receive nothing (`refused.received`).
- **The cheapest transport.** The server runs the memory broker, one worker, and the default send queue (256
  frames a connection; `--send-queue N` sets `REALTIME_SEND_QUEUE`, and the report records it); the per-caller and pending-handshake limits
  are lifted, because every socket comes from 127.0.0.1, and a socket may hold `DELETE_BATCH` subscriptions.
- **The server's footprint.** With a local server, its processes' peak resident memory and CPU seconds.
- **Retries.** SQLite takes one writer at a time: a publishing request answered 503 (its lock wait ran out) is
  sent again, 50 ms later, and counted (`busy_retries`); its event's latency includes the wait.
- **Unexpected closes** (a socket the server closed) are counted and that subscriber stops taking part; the run
  goes on. It should be 0.

Phases of the fan-out (the default mode):

1. **subscribe**: open `--subscribers` graphql-transport-ws sockets (`--open-concurrency` handshakes in flight),
   `connection_init` (with a caller's token when `--callers` > 1), subscribe, then publish warm-up events until
   every subscriber has received one (there is no acknowledgement of a subscription, so this is how the client
   knows they are all registered). Sockets that receive nothing (refused, `deleted`) are counted registered
   from the server's own count (`bench_stats`).
2. **fan-out**: `--publishes` events, one in flight (closed loop), then, with `--open-loop`, the saturation
   steps above.
3. **realtime phase** (skipped with `--no-realtime`): the same number of sockets on the realtime door
   subscribe to one record and `bump` it `--publishes` times over the socket (an action that saves an
   existing record and `publish_record`s); each receiver reads the record again as itself. It is not a
   like-for-like comparison with the GraphQL phase: it is shown for scale only.

The other modes, one each:

- **`--busy CYCLES`**: the event's run outlasts its 5 s bound. Every socket subscribes to `tickCreated` with the
  tick's `board`; after a warm-up on the ordinary board, one tick is created on the slow board, whose `get`
  policy takes 6 s: every subscription must end with `error`, code `busy`, about 5 s later
  (`to_busy_p50_ms`, `to_busy_max_ms`), and every socket must stay open. A tenth as many healthy sockets
  subscribe to the ordinary board's ticks without the relation; a second into each stall a tick is created on
  that board, and the time until every healthy socket has it is `healthy_during_stall_ms`; a REST request
  sent at the same moment shows the process still answers (`probe_ms`, one per cycle). Then the sockets
  subscribe again, for the next cycle. After the run the server must hold nothing more than before (`after`).
- **`--slow-consumers N`**: N more sockets (with a 4 KiB receive buffer) subscribe and never read, while the
  subscribers read as usual and `--slow-publishes` ticks are created (`--in-flight` at a time). Each run has a
  control arm on a server of its own, the same without the N slow sockets, in alternating order, so what the
  slow sockets cost the healthy ones shows as the difference (delivery latency and the server's CPU per
  event, `server_cpu_us_per_event`). `publishes_until_all_closed` is the number of creates after which the
  server had decided every close, read after each batch of 100 creates, so it is exact only to a batch. Counted: the
  server's close decisions by code (`server_close_decisions`: each connection once, from `bench_stats`; all
  N must be 1013), and the close code each slow socket finds when it finally reads (1013, or none when the
  server gave up writing the close frame to a client that does not read). The idle timeout is an hour for
  every mode, since a socket that never reads never answers the server's ping and would be closed 4408 at
  60 s. The healthy subscribers' delivery is measured as in the closed loop, per batch of 100 creates as well
  (`per_round`, with the server's CPU so far), so that `while_open` compares the two arms over the creates the
  slow sockets were open for (the slow arm's `publishes_until_all_closed`). After each arm the server must hold
  nothing more than before (`after`).
- **`--soak SECONDS`**: `--subscribers` sockets over `--callers` callers; every second `--churn` of them are
  closed (every other one by dropping the TCP connection with no close frame, `aborted`) and as many opened
  and subscribed, `--churn` others end their subscription and subscribe again on the same socket, and one
  socket is dropped right after it subscribes (`died_subscribing`), while `--rate` ticks a second are created
  (the achieved rates are reported). Every 10 s the server's connections, subscriptions, Hub keys, asyncio
  tasks, open file descriptors and resident memory are sampled. At the end every socket is closed and the
  server must hold no connection, subscription or Hub key, and no more than `TASK_SLACK` tasks and `FD_SLACK`
  descriptors over its counts before the first socket (`after`; a subscription's task that outlived its
  connection shows there). The memory's trend (`rss_trend`) is a least-squares slope over the samples after
  the first five minutes (or the first half of a shorter run), with its standard error and the upper end of a 95%
  interval (Student's t; approximate, since samples 10 s apart are correlated), in MiB a minute; a sample is taken every 10 s, so a run shorter than a few minutes says little.

The busy, slow-consumer and soak modes list what went wrong in `failures`, and the command exits 1 when a run
has any (after storing the report); the fan-out exits 1 on an incomplete round, an unexpected close or an
event a refused socket received.
"""

import argparse
import asyncio
import contextlib
import itertools
import json
import os
import platform
import random
import signal
import socket
import statistics
import subprocess
import sys
import tempfile
import time
from collections import Counter
from collections.abc import AsyncGenerator, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, cast

from bench.ladder.common import PROTECTIONS_OFF
from bench.ladder.realtime import _percentile, _usage  # pyright: ignore[reportPrivateUsage]  # the realtime rung's helpers

ROOT: Final = Path(__file__).resolve().parents[2]
SUBPROTOCOL: Final = "graphql-transport-ws"
EVENTS: Final = ("created", "updated", "deleted", "json")
SELECTIONS: Final = {
    "flat": "{ id n }",
    "relation": "{ id n board { id name } }",
}
FIELDS: Final = {"created": "tickCreated", "updated": "tickUpdated", "deleted": "tickDeleted", "json": "ticksPinged"}
BOARD_ID: Final = 1
SLOW_BOARD_ID: Final = 2
UPDATE_POOL: Final = 256
"""Ticks the `updated` event updates in turn."""
DELETE_BATCH: Final = 20
"""Records a socket subscribes to at once for `deleted`: the realtime door's subscribe burst."""
SUBSCRIBE_REFILL: Final = DELETE_BATCH / 5.0 + 0.5
"""Seconds for a socket's subscribe allowance (5 a second) to refill after a batch, with a margin."""
DEFAULT_SEND_QUEUE: Final = 256
"""`REALTIME_SEND_QUEUE`'s default, which the slow-consumer mode keeps."""
SLOW_RECEIVE_BUFFER: Final = 4096
"""The slow sockets' SO_RCVBUF: small, so the server's writes back up soon."""
ROUND_TIMEOUT: Final = 120.0
"""Seconds a round of publishes may take to reach every subscriber before it is reported incomplete."""
NOTE: Final = (
    "Machine-dependent numbers: the load client and the server share this machine's CPU, so they are a floor for "
    "the server, comparable only run to run on the same quiet machine. Not a gate. Latency is end to end: from "
    "before the publishing request until the last of the N subscribers receives the event. The realtime phase "
    "is not like-for-like (it publishes over the socket on an existing record; the GraphQL phase creates over "
    "REST with a commit)."
)

_closed: list[int] = [0]
"""Sockets the server closed during the current run (`measure` resets it)."""


def query(event: str, selection: str = "flat") -> str:
    """The subscription document for `event` (`deleted` takes `$id`; `json` has no selection)."""
    if event == "json":
        return "subscription { ticksPinged }"
    if event == "deleted":
        return "subscription ($id: Int!) { tickDeleted(id: $id) }"
    return f"subscription {{ {FIELDS[event]} {SELECTIONS[selection]} }}"


def _ms(values: list[float]) -> dict[str, float]:
    return {
        "e2e_p50_ms": round(_percentile(values, 0.50) * 1000, 2),
        "e2e_p95_ms": round(_percentile(values, 0.95) * 1000, 2),
        "e2e_p99_ms": round(_percentile(values, 0.99) * 1000, 2),
    }


@dataclass(frozen=True)
class Server:
    """A running server: its GraphQL URL, its pid (None for `--url`), and the callers' and refused users' tokens."""

    url: str
    pid: int | None
    tokens: list[str]
    refused_tokens: list[str]


@asynccontextmanager
async def _server(callers: int = 1, refused: int = 0, send_queue: int | None = None) -> AsyncGenerator[Server]:
    """A local server on a fresh database, with `callers` signed-in users (none for 1: anonymous) and `refused`
    more whom `ticks.get` refuses; `send_queue` None keeps the default `REALTIME_SEND_QUEUE`."""
    from websockets.exceptions import ConnectionClosed, InvalidHandshake

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    users = callers if callers > 1 else 0
    with tempfile.TemporaryDirectory(prefix="bast-bench-subscriptions-") as directory:
        env = {
            **os.environ,
            "PYTHONPATH": str(ROOT),
            **PROTECTIONS_OFF,
            "APP_KEY": "bench-subscriptions-key-at-least-32-bytes-long",
            "DATABASE_URL": f"sqlite+aiosqlite:///{directory}/bench.db",
            "REALTIME_BROKER": "memory",
            "REALTIME_MAX_CONNECTIONS_PER_USER": "1000000",  # anonymous sockets all count against 127.0.0.1
            "REALTIME_MAX_PENDING_PER_ADDRESS": "1000000",  # every handshake comes from 127.0.0.1 at once
            "REALTIME_MAX_PENDING": "1000000",
            "GRAPHQL_MAX_SUBSCRIPTIONS": str(DELETE_BATCH),
            "REALTIME_IDLE_TIMEOUT": "3600",  # a socket that never reads (slow consumers) never answers a ping
            "BENCH_REFUSED_FROM": str(users + 1),
        }
        if send_queue is not None:
            env["REALTIME_SEND_QUEUE"] = str(send_queue)
        else:
            env.pop("REALTIME_SEND_QUEUE", None)
        setup = subprocess.run(
            [sys.executable, "-m", "bench.ladder.subscriptions_app", "--callers", str(users), "--refused", str(refused)],
            cwd=ROOT, env=env, check=True, capture_output=True, text=True,
        )
        made = json.loads(setup.stdout.strip().splitlines()[-1])
        process = subprocess.Popen(
            [sys.executable, "-m", "granian", "--interface", "asgi", "--factory", "--host", "127.0.0.1",
             "--port", str(port), "--workers", "1", "--backlog", "4096", "bench.ladder.subscriptions_app:create_app"],
            cwd=ROOT, env=env,
        )
        url = f"ws://127.0.0.1:{port}/graphql"
        try:
            deadline = time.monotonic() + 60
            while True:  # the main process listens before its worker serves: wait for a whole handshake and ack
                if process.poll() is not None:
                    raise RuntimeError(f"Granian exited with code {process.returncode}")
                try:
                    await (await _open(url)).close()
                    break
                except (OSError, RuntimeError, TimeoutError, InvalidHandshake, ConnectionClosed):
                    if time.monotonic() > deadline:
                        raise TimeoutError("Granian did not serve within 60 s") from None
                    await asyncio.sleep(0.2)
            yield Server(url, process.pid, made["tokens"], made["refused_tokens"])
        finally:
            process.send_signal(signal.SIGTERM)
            try:
                process.wait(timeout=20)
            except subprocess.TimeoutExpired:
                process.kill()


async def _open(url: str, token: str | None = None, *, slow: bool = False) -> Any:
    """A graphql-transport-ws socket past `connection_ack`. `slow`: a small receive buffer, and the client stops
    reading from the network once one message is waiting (a consumer that never reads)."""
    from websockets.asyncio.client import connect

    options: dict[str, Any] = {"max_queue": None}
    if slow:
        host, port = url.removeprefix("ws://").split("/", 1)[0].rsplit(":", 1)
        raw = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        raw.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, SLOW_RECEIVE_BUFFER)
        raw.setblocking(False)
        await asyncio.get_running_loop().sock_connect(raw, (host, int(port)))
        options = {"max_queue": 1, "sock": raw}
    ws = await connect(url, subprotocols=[SUBPROTOCOL], open_timeout=60, ping_interval=None, **options)  # pyright: ignore[reportArgumentType]
    payload = {"token": token} if token is not None else {}
    await ws.send(json.dumps({"type": "connection_init", "payload": payload}))
    try:
        ack = json.loads(await ws.recv())
        if ack.get("type") != "connection_ack":
            raise RuntimeError(f"connection refused: {ack}")
    except BaseException:
        await ws.close()
        raise
    return ws


async def _open_realtime(url: str, token: str | None = None) -> Any:
    from websockets.asyncio.client import connect

    ws = await connect(url, max_queue=None, open_timeout=60, ping_interval=None)
    await ws.send('{"type":"auth"}')
    ready = json.loads(await ws.recv())
    if ready.get("type") != "ready":
        raise RuntimeError(f"auth refused: {ready}")
    return ws


async def _open_all(opener: Any, url: str, count: int, concurrency: int, tokens: list[str]) -> tuple[list[Any], float]:
    """`count` sockets; socket i signs in with `tokens[i % len(tokens)]`, or anonymously with no tokens."""
    gate = asyncio.Semaphore(concurrency)

    async def one(index: int) -> Any:
        async with gate:
            try:
                return await opener(url, tokens[index % len(tokens)] if tokens else None)
            except OSError as exc:
                if exc.errno == 24:  # EMFILE
                    raise SystemExit(
                        f"Out of file descriptors opening {count} sockets: raise the limit (ulimit -n {count * 2 + 256}) "
                        "and run again"
                    ) from None
                raise

    started = time.perf_counter()
    sockets = await asyncio.gather(*(one(index) for index in range(count)))
    return list(sockets), time.perf_counter() - started


def _base(url: str) -> str:
    return url.replace("ws://", "http://", 1).replace("wss://", "https://", 1).removesuffix("/graphql")


async def stats(http: Any) -> dict[str, Any]:
    """What the server holds (`bench_stats`): connections, Hub keys, streams, ready streams, tasks, close
    decisions by code, its send queue and idle timeout."""
    answer = await http.post("/api/bench-stats", json={})
    answer.raise_for_status()
    return answer.json()


async def wait_ready(http: Any, expected: int, timeout: float = 120.0, fanout: "_Fanout | None" = None) -> None:
    """Until the server holds at least `expected` subscriptions past their subscribe check; the failure of one of
    `fanout`'s receivers (a subscription refused, say) at once."""
    deadline = time.monotonic() + timeout
    while (await stats(http))["ready"] < expected:
        if fanout is not None:
            fanout.raise_failure()
        if time.monotonic() > deadline:
            raise TimeoutError(f"the server did not hold {expected} ready subscriptions within {timeout} s")
        await asyncio.sleep(0.05)


class _Fanout:
    """One fan-out phase: a receiver per socket, a publisher, and the clock. Publishes go in rounds; a round
    ends when every live subscriber has received every one of its publishes (or after `ROUND_TIMEOUT`)."""

    def __init__(self, sockets: list[Any]) -> None:
        self.sockets = sockets
        self.alive = len(sockets)
        self.sent: dict[int, float] = {}
        self.last: dict[int, float] = {}
        self.warm: list[asyncio.Event] = [asyncio.Event() for _ in sockets]
        self.round: set[int] = set()
        self.received = 0
        self.receipts = Counter[int]()
        """How many sockets received each event number while its round was being counted."""
        self.done = asyncio.Event()
        self.next_n = 0
        self.receivers: list[asyncio.Task[None]] = []
        self.failure: Exception | None = None
        """The first error a receiver met (an `error` frame, a failed event): the run stops on it."""

    def raise_failure(self) -> None:
        if self.failure is not None:
            raise RuntimeError(f"a subscriber failed: {self.failure}") from self.failure

    def decode(self, message: dict[str, Any]) -> int | None:
        """The `n` an incoming frame carries, or None for a frame that is not an event."""
        raise NotImplementedError

    def retry(self, ws: Any, message: dict[str, Any]) -> bool:
        """Whether `message` is a refusal this fan-out handles by subscribing again (none, here)."""
        return False

    async def subscribe(self) -> None:
        raise NotImplementedError

    async def publish(self, n: int) -> None:
        raise NotImplementedError

    def _check(self) -> None:
        if self.round and self.received >= len(self.round) * self.alive:
            self.done.set()

    async def receive(self, ws: Any, warm: asyncio.Event) -> None:
        from websockets.exceptions import ConnectionClosed

        while True:
            try:
                message = json.loads(await ws.recv())
            except ConnectionClosed:
                _closed[0] += 1
                self.alive -= 1
                warm.set()
                self._check()
                return
            if message.get("type") == "ping":
                await ws.send('{"type":"pong"}')
                continue
            if self.retry(ws, message):
                continue
            try:
                n = self.decode(message)
            except Exception as exc:  # recorded, so the round or the wait stops now rather than at its timeout
                if self.failure is None:
                    self.failure = exc
                self.done.set()
                return
            if n is None:
                continue
            warm.set()
            if n in self.round:
                now = time.perf_counter()
                self.last[n] = max(self.last.get(n, 0.0), now)
                self.received += 1
                self.receipts[n] += 1
                self._check()

    def listen(self) -> None:
        self.receivers = [asyncio.create_task(self.receive(ws, warm)) for ws, warm in zip(self.sockets, self.warm, strict=True)]

    async def start(self) -> None:
        """Start the receivers, subscribe, and publish warm-up events (n = -1) until every socket has one."""
        self.listen()
        await self.subscribe()
        deadline = time.monotonic() + 120
        while not all(warm.is_set() for warm in self.warm):
            self.raise_failure()
            if time.monotonic() > deadline:
                raise TimeoutError("not every subscription received a warm-up event within 120 s")
            await self.publish(-1)
            await asyncio.sleep(0.25)

    async def stop(self) -> None:
        for task in self.receivers:
            task.cancel()
        await asyncio.gather(*self.receivers, return_exceptions=True)

    async def arm(self, numbers: list[int]) -> None:
        """Make `numbers` the round the receivers count, before the first of them is published."""
        self.received = 0
        self.done.clear()
        self.round = set(numbers)

    async def collect(self, numbers: list[int]) -> bool:
        """Once the round is published: wait until every live subscriber has every event of it (`received`,
        `last` and `alive` then hold the round's counts); False after `ROUND_TIMEOUT`."""
        try:
            await asyncio.wait_for(self.done.wait(), ROUND_TIMEOUT)
        except TimeoutError:
            return False
        return True

    def take(self, count: int) -> list[int]:
        """The next `count` event numbers."""
        numbers = list(range(self.next_n, self.next_n + count))
        self.next_n += count
        return numbers

    async def run_round(self, publishes: int | list[int], in_flight: int) -> dict[str, Any]:
        """Publish `publishes` events (that many new numbers, or these) with at most `in_flight` publishing
        requests outstanding."""
        numbers = self.take(publishes) if isinstance(publishes, int) else publishes
        await self.arm(numbers)
        gate = asyncio.Semaphore(in_flight)

        async def one(n: int) -> None:
            async with gate:
                self.sent[n] = time.perf_counter()
                await self.publish(n)

        started = time.perf_counter()
        await asyncio.gather(*(one(n) for n in numbers))
        complete = await self.collect(numbers)
        self.raise_failure()
        delivered = self.received
        self.round = set()
        ends = [self.last[n] for n in numbers if n in self.last]
        elapsed = max(max(ends, default=started) - started, 1e-9)
        delays = [self.last[n] - self.sent[n] for n in numbers if n in self.last]
        result: dict[str, Any] = {
            "in_flight": in_flight, "publishes": len(numbers), "subscribers": self.alive, "delivered": delivered,
            "seconds": round(elapsed, 3), "delivered_per_s": round(delivered / elapsed, 1), **_ms(delays),
        }
        if not complete:
            result["incomplete"] = True
        return result


def shortfall(receipts: Counter[int], numbers: Iterable[int], receivers: int, missed_pushes: int) -> dict[str, Any]:
    """Which of the events `numbers` did not reach all `receivers` sockets of one receiver group, given how many
    sockets received each (`receipts`), and whether the server's own missed pushes explain that. The server
    pushes an event to a group's sockets together, after one re-read for the group; a re-read that fails or
    outlasts its bound makes the group miss the push (logged, and counted by the bench app as `missed_pushes`).
    So an event missed by every socket is a push the server gave up on, and one missed by some but not all is a
    lost frame. `explained`: no partial event, and no more whole misses than the server reported. The match is
    by count, not by event: the server's warning does not say which event it missed."""
    whole = partial = 0
    for n in numbers:
        got = receipts.get(n, 0)
        if got == 0:
            whole += 1
        elif got < receivers:
            partial += 1
    return {"missed_events": whole, "partly_missed_events": partial, "server_missed_pushes": missed_pushes,
            "explained": partial == 0 and whole <= missed_pushes}


def healthy_verdict(closed: int, incomplete: bool, short: dict[str, Any]) -> tuple[list[str], bool]:
    """The failure (if any) of the healthy side of a slow-consumer arm, and whether it was `starved`: incomplete,
    but only by pushes the server reported missed (`shortfall`). A closed healthy socket fails it, and so does an
    incomplete round the server's misses do not explain."""
    if closed or (incomplete and not short["explained"]):
        return [f"healthy subscribers: {closed} closed, incomplete: {incomplete}, {short['missed_events']} events "
                f"missed by all and {short['partly_missed_events']} by some, against {short['server_missed_pushes']} "
                "pushes the server reported missed"], False
    return [], incomplete


def combine(rounds: list[dict[str, Any]], delays: list[float]) -> dict[str, Any]:
    """Rounds taken together (the `deleted` batches, the slow-consumer mode's rounds): sums, the rate over
    their summed time, and the percentiles of `delays`."""
    seconds = max(sum(r["seconds"] for r in rounds), 1e-9)
    delivered = sum(r["delivered"] for r in rounds)
    result: dict[str, Any] = {
        "in_flight": rounds[0]["in_flight"] if rounds else 1, "publishes": sum(r["publishes"] for r in rounds),
        "subscribers": rounds[-1]["subscribers"] if rounds else 0, "delivered": delivered,
        "seconds": round(seconds, 3), "delivered_per_s": round(delivered / seconds, 1), **_ms(delays),
        "rounds": len(rounds),
    }
    if any(r.get("incomplete") for r in rounds):
        result["incomplete"] = True
    return result


class _GraphQLFanout(_Fanout):
    def __init__(self, sockets: list[Any], base: str, event: str = "created", selection: str = "flat") -> None:
        super().__init__(sockets)
        import httpx

        self.event = event
        self.query = query(event, selection)
        self.field = FIELDS[event]
        self.http = httpx.AsyncClient(base_url=base, timeout=60, limits=httpx.Limits(max_connections=256))
        self.pool: list[int] = []
        """The ticks `updated` updates in turn."""
        self.record: dict[int, int] = {}
        """`deleted`: the tick each event number deletes."""
        self.number: dict[int, int] = {}
        """`deleted`: the event number of each tick id."""
        self.retries = 0
        """Publishing requests answered 503 (SQLite's lock wait ran out) and sent again."""
        self.subscribe_retries = 0
        """`deleted`: subscriptions refused `busy` at their check (the process's checks queued past their bound)
        and sent again after the `retryAfter` the refusal gave, as a client should."""
        self.pending: set[asyncio.Task[None]] = set()

    def retry(self, ws: Any, message: dict[str, Any]) -> bool:
        if self.event != "deleted" or message.get("type") != "next":
            return False
        payload = cast("dict[str, Any]", message.get("payload") or {})
        errors = cast("list[dict[str, Any]]", payload.get("errors") or [])
        extensions = cast("dict[str, Any]", errors[0].get("extensions") or {}) if errors else {}
        if payload.get("data") is not None or extensions.get("code") != "busy":
            return False
        id = str(message.get("id"))  # `d<n>`: its `complete` follows, freeing the id before the retry
        n = int(id.removeprefix("d"))
        self.subscribe_retries += 1

        async def again() -> None:
            await asyncio.sleep(float(extensions.get("retryAfter") or 1))
            await ws.send(json.dumps({"id": id, "type": "subscribe",
                                      "payload": {"query": self.query, "variables": {"id": self.record[n]}}}))

        task = asyncio.create_task(again())
        self.pending.add(task)
        task.add_done_callback(self.pending.discard)
        return True

    async def _send(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        """The request, sent again (up to 20 times, 50 ms apart) while the server answers 503: SQLite takes one
        writer at a time, and a burst of writes can outwait its lock timeout. Counted in `retries`."""
        answer = await self.http.request(method, path, json=body)
        for _ in range(20):
            if answer.status_code != 503:
                break
            self.retries += 1
            await asyncio.sleep(0.05)
            answer = await self.http.request(method, path, json=body)
        if answer.status_code >= 300:
            raise RuntimeError(f"{method} {path} failed: {answer.status_code} {answer.text}")
        return answer

    def decode(self, message: dict[str, Any]) -> int | None:
        kind = message.get("type")
        if kind == "complete" and self.event == "deleted":  # `tickDeleted(id)` ends once it has delivered
            return None
        if kind != "next":
            if kind in ("error", "complete"):
                raise RuntimeError(f"subscription ended: {message}")
            return None
        payload = message["payload"]
        if payload.get("errors") or payload.get("data") is None:
            raise RuntimeError(f"event failed: {payload}")
        value = payload["data"][self.field]
        if self.event == "deleted":
            return self.number.get(int(value))
        return int(value["n"])

    async def prepare(self) -> None:
        """`updated`: create the pool of ticks it updates in turn."""
        if self.event == "updated":
            self.pool = [await self._create(-3) for _ in range(UPDATE_POOL)]

    async def _create(self, n: int, board: int = BOARD_ID) -> int:
        answer = await self._send("POST", "/api/ticks", {"n": n, "board_id": board})
        return int(answer.json()["id"])

    async def subscribe(self) -> None:
        for ws in self.sockets:
            await ws.send(json.dumps({"id": "1", "type": "subscribe", "payload": {"query": self.query}}))

    async def subscribe_deleted(self, numbers: list[int]) -> None:
        """`deleted`: create a tick for each number, and every socket subscribes to each, one record at a time
        (each subscription's check reads the record, and the process takes a bounded number of checks at once:
        all of a batch at once can outwait the 5 s bound on a check, and be refused `busy`)."""
        for n in numbers:
            tick = await self._create(n)
            self.record[n], self.number[tick] = tick, n
        deadline = time.monotonic() + 30
        while (held := (await stats(self.http))["streams"]) and time.monotonic() < deadline:
            await asyncio.sleep(0.05)  # the last batch's subscriptions end after their `complete`
        if held:
            raise RuntimeError(f"{held} subscriptions of the last batch still held after 30 s")
        for n in numbers:
            for ws in self.sockets:
                await ws.send(json.dumps({"id": f"d{n}", "type": "subscribe",
                                          "payload": {"query": self.query, "variables": {"id": self.record[n]}}}))
            held += self.alive
            await wait_ready(self.http, held, fanout=self)

    async def publish(self, n: int) -> None:
        if self.event == "created":
            await self._create(n)
            return
        if self.event == "updated":
            await self._send("PATCH", f"/api/ticks/{self.pool[n % len(self.pool)]}", {"n": n})
        elif self.event == "deleted":
            await self._send("DELETE", f"/api/ticks/{self.record[n]}")
        else:
            await self._send("POST", "/api/ping", {"n": n})

    async def close(self) -> None:
        for task in self.pending:
            task.cancel()
        await asyncio.gather(*self.pending, return_exceptions=True)
        await self.http.aclose()


class _RealtimeFanout(_Fanout):
    def __init__(self, sockets: list[Any], publisher: Any, tick_id: int) -> None:
        super().__init__(sockets)
        self.publisher = publisher
        self.tick_id = tick_id

    def decode(self, message: dict[str, Any]) -> int | None:
        if message.get("type") != "message":
            return None
        return int(message["data"]["n"])

    async def subscribe(self) -> None:
        for index, ws in enumerate(self.sockets):
            await ws.send(json.dumps({"type": "subscribe", "id": f"s{index}", "channel": f"ticks.{self.tick_id}"}))

    async def publish(self, n: int) -> None:
        await self.publisher.send(json.dumps({"type": "call", "id": f"b{n}", "action": "bump",
                                              "input": {"tick_id": self.tick_id, "n": n}}))
        answer = json.loads(await self.publisher.recv())
        if answer.get("type") != "result":
            raise RuntimeError(f"bump failed: {answer}")


def split(count: int, parts: int) -> list[list[int]]:
    """Socket indices 0 .. `count` - 1 dealt round-robin into `parts` lists (sizes differ by at most one)."""
    return [list(range(part, count, parts)) for part in range(parts)]


def clock_agrees(before: float, theirs: float, after: float) -> bool:
    """Whether a client process's `time.perf_counter`, read while the parent waited between `before` and
    `after`, is the parent's clock: latency across processes is measured on it."""
    return before <= theirs <= after


LAG_TICK: Final = 0.01
"""Seconds `LoopLag` sleeps between its reads of the clock."""


class LoopLag:
    """The longest this process's event loop was late to wake a `LAG_TICK` sleep, between `start` and `stop`:
    a client stalled that long (busy, paused by the OS) read none of its sockets meanwhile, and a server that
    kept sending filled their queues."""

    def __init__(self) -> None:
        self.worst = 0.0
        self.task: asyncio.Task[None] | None = None

    def start(self) -> None:
        self.stop()
        self.worst = 0.0

        async def tick() -> None:
            while True:
                before = time.perf_counter()
                await asyncio.sleep(LAG_TICK)
                self.worst = max(self.worst, time.perf_counter() - before - LAG_TICK)

        self.task = asyncio.create_task(tick())

    def stop(self) -> float:
        """The longest lag in milliseconds."""
        if self.task is not None:
            self.task.cancel()
            self.task = None
        return round(self.worst * 1000, 1)


UNREAD_EVERY: Final = 0.05
"""Seconds between `UnreadSampler`'s reads of each socket's unread bytes."""


def unread(sock: Any) -> int:
    """The bytes waiting in the kernel for `sock` (a socket, or anything with `fileno()`) to read: FIONREAD
    (POSIX only, as the bench is)."""
    import fcntl
    import struct
    import termios

    return int(struct.unpack("i", fcntl.ioctl(sock.fileno(), termios.FIONREAD, b"\0\0\0\0"))[0])


class UnreadSampler:
    """The most bytes any one of `sockets` (websockets connections) had waiting in the kernel, unread, between
    `start` and `stop`, read every `UNREAD_EVERY` s, beside the receive buffer they wait in (SO_RCVBUF). The
    server's writes to a socket stall, and its send queue fills to a 1013, only once those bytes fill the receive
    buffer (and the server's send buffer behind it): a socket near its buffer was not read fast enough, a socket
    that stays near 0 was read as fast as the server wrote."""

    def __init__(self, sockets: list[Any]) -> None:
        self.sockets = [ws.transport.get_extra_info("socket") for ws in sockets]
        self.worst = 0
        self.receive_buffer = 0
        """The first open socket's SO_RCVBUF when sampling started (0 with none)."""
        self.task: asyncio.Task[None] | None = None

    def buffer(self) -> int:
        """`receive_buffer`, read when sampling started: by `stop` the server may have closed the sockets."""
        return self.receive_buffer

    def start(self) -> None:
        self.stop()
        self.worst = 0
        self.receive_buffer = 0
        for sock in self.sockets:
            if sock is not None:
                with contextlib.suppress(OSError):
                    self.receive_buffer = int(sock.getsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF))
                    break

        async def sample() -> None:
            while True:
                for sock in self.sockets:
                    if sock is not None:
                        with contextlib.suppress(OSError, ValueError):  # a socket the server closed
                            self.worst = max(self.worst, unread(sock))
                await asyncio.sleep(UNREAD_EVERY)

        self.task = asyncio.create_task(sample())

    def stop(self) -> int:
        """The most unread bytes seen on one socket."""
        if self.task is not None:
            self.task.cancel()
            self.task = None
        return self.worst


WORKER_REPLY_LIMIT: Final = 64 * 1024 * 1024
"""Bytes a line between the parent and a client process may take (a round's last arrivals, one per event)."""
WORKER_TIMEOUT: Final = ROUND_TIMEOUT + 60.0
"""Seconds the parent waits for a client process's answer (a round's answer waits up to `ROUND_TIMEOUT`)."""


class _Worker:
    """A client process holding some of the subscribers (`client_worker`): one JSON line in, one out."""

    def __init__(self, index: int, process: asyncio.subprocess.Process, count: int) -> None:
        self.index = index
        self.process = process
        self.count = count
        self.closed: int | None = 0
        """Sockets of this process the server closed, as its answer to `stop` said; None when it could not say
        (it failed, exited or stopped answering)."""
        self.broken = False
        """A question went unanswered (failed, cancelled, timed out): its answer may still come, so the process is
        asked nothing more, only ended."""

    @classmethod
    async def spawn(cls, index: int, count: int) -> "_Worker":
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-c", "from bench.ladder.subscriptions import client_worker; client_worker()",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, cwd=ROOT,
            env={**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, (str(ROOT), os.environ.get("PYTHONPATH"))))},
            limit=WORKER_REPLY_LIMIT,
        )
        return cls(index, process, count)

    async def ask(self, command: str, timeout: float = WORKER_TIMEOUT, **fields: Any) -> dict[str, Any]:
        """Send `command` and answer the process's reply; RuntimeError when it failed, exited or timed out."""
        stdin, stdout = self.process.stdin, self.process.stdout
        assert stdin is not None and stdout is not None
        if self.broken:
            raise RuntimeError(f"client process {self.index} left an earlier question unanswered")
        self.broken = True  # until its answer is read
        try:
            stdin.write((json.dumps({"cmd": command, **fields}) + "\n").encode())
            await stdin.drain()
            line = await asyncio.wait_for(stdout.readline(), timeout)
        except (OSError, TimeoutError) as exc:
            if self.process.returncode is not None:  # its stdin closed under the write
                line = b""
            else:
                raise RuntimeError(f"client process {self.index} did not answer {command!r}: {exc!r}") from exc
        if line:
            self.broken = False
        else:
            await self.process.wait()
            raise RuntimeError(f"client process {self.index} exited ({self.process.returncode}) on {command!r}; "
                               "its output is above")
        reply = json.loads(line)
        if "error" in reply:
            raise RuntimeError(f"client process {self.index} failed on {command!r}: {reply['error']}")
        return reply

    async def end(self, *, stop_timeout: float = 60.0, exit_timeout: float = 10.0) -> None:
        """Stop the process: its sockets closed and their closes counted (`stop`), then its exit awaited; killed
        when it does not answer or exit in time. `closed` is None when it could not say."""
        self.closed = None
        if self.process.returncode is None and not self.broken:
            with contextlib.suppress(RuntimeError):
                self.closed = int((await self.ask("stop", timeout=stop_timeout))["closed"])
        if self.process.returncode is None:
            if self.process.stdin is not None:
                self.process.stdin.close()
            try:
                await asyncio.wait_for(self.process.wait(), exit_timeout)
            except TimeoutError:
                self.process.kill()
                await self.process.wait()


async def _ask_all(asks: list[Any]) -> list[dict[str, Any]]:
    """Await every client process's answer (`asks`: `_Worker.ask` coroutines); on the first failure the others
    are cancelled (their processes are then only ended) before it is raised."""
    tasks = [asyncio.ensure_future(ask) for ask in asks]
    try:
        return list(await asyncio.gather(*tasks))
    except BaseException:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


async def _open_workers(
    url: str, subscribers: int, processes: int, concurrency: int, tokens: list[str], event: str, selection: str,
) -> tuple[list[_Worker], float]:
    """`processes` client processes holding `subscribers` sockets between them (socket i signs in as it would in
    one process: `tokens[i % len(tokens)]`), each past its clock check, and the seconds the sockets took to open."""
    shares = split(subscribers, processes)
    workers: list[_Worker] = []
    try:
        for index, share in enumerate(shares):
            workers.append(await _Worker.spawn(index, len(share)))
        for worker in workers:
            before = time.perf_counter()
            theirs = (await worker.ask("clock"))["clock"]
            after = time.perf_counter()
            if not clock_agrees(before, theirs, after):
                raise RuntimeError(f"client process {worker.index}'s perf_counter ({theirs}) is not this process's "
                                   f"({before} .. {after}): latency across processes cannot be measured here")
        started = time.perf_counter()
        await _ask_all([
            worker.ask("open", url=url, count=len(share), concurrency=max(1, -(-concurrency // processes)), event=event,
                       selection=selection, tokens=[tokens[i % len(tokens)] for i in share] if tokens else [],
                       timeout=WORKER_TIMEOUT + len(share) / 10)  # a large share takes a while to open
            for worker, share in zip(workers, shares, strict=True)
        ])
        return workers, time.perf_counter() - started
    except BaseException:
        await asyncio.gather(*(worker.end() for worker in workers), return_exceptions=True)
        raise


class _ProcessFanout(_GraphQLFanout):
    """The GraphQL fan-out with its subscribers in client processes of their own (`--client-processes`): this
    process publishes and keeps the clock; each process receives, and answers a round with what it received and
    the last arrival of each event, which are merged here."""

    def __init__(self, workers: list[_Worker], base: str, event: str = "created", selection: str = "flat") -> None:
        super().__init__([], base, event, selection)
        self.workers = workers
        self.alive = sum(worker.count for worker in workers)
        self.cpu: list[tuple[float, float]] = [(0.0, 0.0)] * len(workers)
        """Each process's CPU seconds (`time.process_time`) when the last round was armed and when it was
        collected."""
        self.unread: list[int] = [0] * len(workers)
        """Each process's most unread bytes on one socket in the last round (`UnreadSampler`)."""
        self.receive_buffer: list[int] = [0] * len(workers)
        self.lost: list[int] = []
        """Processes that could not say how many of their sockets the server closed (`stop`): the run fails."""
        self.lag: list[float] = [0.0] * len(workers)
        """Each process's longest event-loop stall in the last round, in milliseconds (`LoopLag`)."""

    async def _all(self, command: str, **fields: Any) -> list[dict[str, Any]]:
        return await _ask_all([worker.ask(command, **fields) for worker in self.workers])

    def listen(self) -> None:
        """The processes listen from the moment they open their sockets."""

    async def subscribe(self) -> None:
        await self._all("subscribe")

    async def start(self) -> None:
        await self.subscribe()
        deadline = time.monotonic() + 120
        while not all(reply["warm"] for reply in await self._all("warm")):
            if time.monotonic() > deadline:
                raise TimeoutError("not every subscription received a warm-up event within 120 s")
            await self.publish(-1)
            await asyncio.sleep(0.25)

    async def arm(self, numbers: list[int]) -> None:
        await super().arm(numbers)
        armed = await self._all("round", numbers=numbers)
        self.cpu = [(reply["cpu"], reply["cpu"]) for reply in armed]

    async def collect(self, numbers: list[int]) -> bool:
        replies = await self._all("collect")
        self.received = sum(reply["received"] for reply in replies)
        self.alive = sum(reply["alive"] for reply in replies)
        for reply in replies:
            for n, at in reply["last"].items():
                self.last[int(n)] = max(self.last.get(int(n), 0.0), at)
        self.cpu = [(start, reply["cpu"]) for (start, _), reply in zip(self.cpu, replies, strict=True)]
        self.lag = [reply["lag_ms"] for reply in replies]
        self.unread = [reply["unread_bytes"] for reply in replies]
        self.receive_buffer = [reply["receive_buffer"] for reply in replies]
        failures = [reply["failure"] for reply in replies if reply.get("failure")]
        if failures and self.failure is None:
            self.failure = RuntimeError(failures[0])
        return all(reply["complete"] for reply in replies)

    async def stop(self) -> None:
        await asyncio.gather(*(worker.end() for worker in self.workers), return_exceptions=True)
        self.lost = [worker.index for worker in self.workers if worker.closed is None]
        _closed[0] += sum(worker.closed or 0 for worker in self.workers)


def client_worker() -> None:
    """A client process of `--client-processes` (run as `python -c`): commands on stdin, answers on stdout."""
    asyncio.run(_serve_worker())


async def _serve_worker() -> None:
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=WORKER_REPLY_LIMIT)
    await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
    fanout: _GraphQLFanout | None = None
    lag = LoopLag()
    waiting: UnreadSampler | None = None

    async def handle(command: dict[str, Any]) -> dict[str, Any]:
        nonlocal fanout, waiting
        kind = command["cmd"]
        if kind == "clock":
            return {"clock": time.perf_counter()}
        if kind == "open":
            sockets, _ = await _open_all(_open, command["url"], command["count"], command["concurrency"],
                                         command["tokens"])
            fanout = _GraphQLFanout(sockets, _base(command["url"]), command["event"], command["selection"])
            fanout.listen()
            waiting = UnreadSampler(sockets)
            return {"opened": len(sockets)}
        if kind == "stop":
            if fanout is not None:
                await fanout.stop()
                await fanout.close()
                await asyncio.gather(*(ws.close() for ws in fanout.sockets), return_exceptions=True)
            return {"closed": _closed[0]}
        if fanout is None:
            raise RuntimeError(f"{kind!r} before 'open'")
        if kind == "subscribe":
            await fanout.subscribe()
            return {}
        if kind == "warm":
            fanout.raise_failure()
            return {"warm": all(warm.is_set() for warm in fanout.warm)}
        if kind == "round":
            await fanout.arm(command["numbers"])
            lag.start()
            assert waiting is not None
            waiting.start()
            return {"cpu": time.process_time()}
        if kind == "collect":
            fanout._check()  # pyright: ignore[reportPrivateUsage]  # a process whose sockets all closed is done
            complete = await fanout.collect(sorted(fanout.round))
            reply = {"complete": complete, "received": fanout.received, "alive": fanout.alive,
                     "last": {str(n): fanout.last[n] for n in fanout.round if n in fanout.last},
                     "cpu": time.process_time(), "lag_ms": lag.stop(),
                     "unread_bytes": waiting.stop() if waiting is not None else 0,
                     "receive_buffer": waiting.buffer() if waiting is not None else 0,
                     "failure": None if fanout.failure is None else str(fanout.failure)}
            fanout.round = set()
            return reply
        raise RuntimeError(f"unknown command {kind!r}")

    while line := await reader.readline():
        command = json.loads(line)
        try:
            reply = await handle(command)
        except (Exception, SystemExit) as exc:  # SystemExit: `_open_all` out of file descriptors
            reply = {"error": f"{type(exc).__name__}: {exc}"}
        sys.stdout.write(json.dumps(reply) + "\n")
        sys.stdout.flush()
        if command["cmd"] == "stop":
            break


def in_flight_steps(maximum: int) -> list[int]:
    """1, 2, 4, ... up to and including `maximum`."""
    steps = [1]
    while steps[-1] * 2 <= maximum:
        steps.append(steps[-1] * 2)
    if steps[-1] != maximum:
        steps.append(maximum)
    return steps


def saturated(rates: Iterable[float]) -> bool:
    """Whether the delivered rate has stopped rising: the last two steps were each under 5% above the best
    before them."""
    rates = list(rates)
    if len(rates) < 3:
        return False
    best = max(rates[:-2])
    return all(rate < best * 1.05 for rate in rates[-2:])


_T_975: Final = (12.706, 4.303, 3.182, 2.776, 2.571, 2.447, 2.365, 2.306, 2.262, 2.228,
                 2.201, 2.179, 2.160, 2.145, 2.131, 2.120, 2.110, 2.101, 2.093, 2.086)


def t_975(freedom: int) -> float:
    """Student's t at 97.5% with `freedom` degrees of freedom (the two-sided 95% factor): a table to 20, then
    1.96 + 2.4/freedom (within 0.006 of it past 20). Samples taken 10 s apart are correlated, which this does not
    allow for: read the interval as approximate."""
    if freedom < 1:
        return float("inf")
    return _T_975[freedom - 1] if freedom <= len(_T_975) else 1.96 + 2.4 / freedom


def trend(points: list[tuple[float, float]]) -> tuple[float, float]:
    """The least-squares slope of `points` and its standard error (0, 0 for fewer than three)."""
    if len(points) < 3:
        return 0.0, 0.0
    fitted = slope(points)
    xs, ys = [x for x, _ in points], [y for _, y in points]
    mean_x, mean_y = statistics.fmean(xs), statistics.fmean(ys)
    spread = sum((x - mean_x) ** 2 for x in xs)
    if spread == 0:
        return 0.0, 0.0
    residual = sum((y - (mean_y + fitted * (x - mean_x))) ** 2 for x, y in points)
    return fitted, (residual / (len(points) - 2) / spread) ** 0.5


def slope(points: list[tuple[float, float]]) -> float:
    """The least-squares slope of `points` (x, y); 0 for fewer than two distinct x."""
    if len(points) < 2:
        return 0.0
    xs, ys = [x for x, _ in points], [y for _, y in points]
    mean_x, mean_y = statistics.fmean(xs), statistics.fmean(ys)
    spread = sum((x - mean_x) ** 2 for x in xs)
    if spread == 0:
        return 0.0
    return sum((x - mean_x) * (y - mean_y) for x, y in points) / spread


class _Refused:
    """Sockets signed in as refused users: subscribed, they must receive no event."""

    def __init__(self, sockets: list[Any]) -> None:
        self.sockets = sockets
        self.received = 0
        self.tasks: list[asyncio.Task[None]] = []

    async def start(self, document: str) -> None:
        from websockets.exceptions import ConnectionClosed

        async def receive(ws: Any) -> None:
            while True:
                try:
                    message = json.loads(await ws.recv())
                except ConnectionClosed:
                    _closed[0] += 1
                    return
                if message.get("type") == "ping":
                    await ws.send('{"type":"pong"}')
                elif message.get("type") in ("next", "error", "complete"):
                    self.received += 1

        self.tasks = [asyncio.create_task(receive(ws)) for ws in self.sockets]
        for ws in self.sockets:
            await ws.send(json.dumps({"id": "1", "type": "subscribe", "payload": {"query": document}}))

    async def stop(self) -> None:
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        await asyncio.gather(*(ws.close() for ws in self.sockets), return_exceptions=True)


async def _graphql_phase(
    url: str, subscribers: int, publishes: int, concurrency: int, selection: str, tokens: list[str], open_loop: bool,
    max_in_flight: int, event: str = "created", refused_tokens: list[str] | None = None, *,
    client_processes: int = 1, burst: int | None = None, pid: int | None = None,
) -> tuple[dict[str, Any], dict[str, Any] | None, dict[str, Any] | None, dict[str, Any] | None]:
    if client_processes > 1:
        workers, opened = await _open_workers(url, subscribers, client_processes, concurrency, tokens, event,
                                              selection)
        sockets: list[Any] = []
        fanout: _GraphQLFanout = _ProcessFanout(workers, _base(url), event, selection)
    else:
        sockets, opened = await _open_all(_open, url, subscribers, concurrency, tokens)
        fanout = _GraphQLFanout(sockets, _base(url), event, selection)
    refused = _Refused([])
    saturation: dict[str, Any] | None = None
    bursting: dict[str, Any] | None = None
    try:
        if refused_tokens:
            refused.sockets = (await _open_all(_open, url, len(refused_tokens), concurrency, refused_tokens))[0]
        refused_sockets = refused.sockets
        await fanout.prepare()
        if event == "deleted":
            fanout.listen()
            rounds: list[dict[str, Any]] = []
            remaining = publishes
            while remaining > 0:
                numbers = fanout.take(min(DELETE_BATCH, remaining))
                remaining -= len(numbers)
                await fanout.subscribe_deleted(numbers)
                rounds.append(await fanout.run_round(numbers, 1))
                if remaining > 0:
                    await asyncio.sleep(SUBSCRIBE_REFILL)
            closed = combine(rounds, [fanout.last[n] - fanout.sent[n] for n in fanout.last])
            closed["subscribe_retries"] = fanout.subscribe_retries
        else:
            await fanout.start()
            if refused_sockets:
                await refused.start(fanout.query)
                await wait_ready(fanout.http, fanout.alive + len(refused_sockets), fanout=fanout)
            closed = await fanout.run_round(publishes, 1)
            if open_loop:
                steps: list[dict[str, Any]] = []
                stopped = None
                for in_flight in in_flight_steps(max_in_flight):
                    alive = fanout.alive
                    steps.append(await fanout.run_round(publishes, in_flight))
                    if fanout.alive < alive or steps[-1].get("incomplete"):
                        # The server closed subscribers in this step: the steps past it would run on fewer.
                        steps[-1]["closed_subscribers"] = alive - fanout.alive
                        stopped = {"in_flight": in_flight, "closed_subscribers": alive - fanout.alive}
                        break
                    if saturated(step["delivered_per_s"] for step in steps):
                        break
                intact = [step for step in steps if "closed_subscribers" not in step]
                ceiling = max(intact, key=lambda step: step["delivered_per_s"]) if intact else None
                saturation = {"ceiling": ceiling, "steps": steps, "stopped_by_closes": stopped}
            if burst is not None:
                bursting = await _burst(fanout, publishes, burst, pid)
        await asyncio.sleep(0.2)  # a refused socket's stray event would have come by now
        decided = dict((await stats(fanout.http))["closes"])  # the server's own closes so far, by code
    finally:
        await fanout.stop()
        await fanout.close()
        await refused.stop()
        await asyncio.gather(*(ws.close() for ws in sockets), return_exceptions=True)
    if isinstance(fanout, _ProcessFanout) and fanout.lost:
        raise RuntimeError(f"client processes {fanout.lost} could not say how many of their sockets the server "
                           "closed: the run's counts are incomplete")
    refusal = None
    if refused_tokens:
        refusal = {"groups": len(set(refused_tokens)), "sockets": len(refused_sockets), "received": refused.received}
    return ({"open_seconds": round(opened, 3), "client_processes": client_processes, **closed,
             "busy_retries": fanout.retries, "server_close_decisions": decided}, saturation, refusal, bursting)


async def _burst(fanout: _GraphQLFanout, publishes: int, in_flight: int, pid: int | None) -> dict[str, Any]:
    """One round of `publishes` at `in_flight` (`--burst`), with what it cost each side: the subscribers the
    server closed in it and its close decisions by code, and the CPU seconds of the server and of each client
    process over the round, each also as a share of the round's wall time (1.0: one core all the time)."""
    alive = fanout.alive
    decided_before: dict[str, int] = dict((await stats(fanout.http))["closes"])
    server_before = _usage(pid) if pid is not None else None
    parent_before = time.process_time()
    lag = LoopLag()
    lag.start()
    waiting = UnreadSampler(fanout.sockets)  # none with client processes: they sample their own
    waiting.start()
    started = time.perf_counter()
    try:
        step = await fanout.run_round(publishes, in_flight)
    finally:
        parent_lag = lag.stop()
        parent_unread = waiting.stop()
    wall = max(time.perf_counter() - started, 1e-9)
    parent_cpu = time.process_time() - parent_before
    server_after = _usage(pid) if pid is not None else None
    decided_after: dict[str, int] = dict((await stats(fanout.http))["closes"])
    if isinstance(fanout, _ProcessFanout):
        clients = [end - start for start, end in fanout.cpu]
        lags = fanout.lag
        unread_bytes, buffers = fanout.unread, fanout.receive_buffer
    else:  # one process: the receivers and the publisher share it
        clients = [parent_cpu]
        lags = [parent_lag]
        unread_bytes, buffers = [parent_unread], [waiting.buffer()]
    server_cpu = server_after[1] - server_before[1] if server_before is not None and server_after is not None else None
    return {
        **step,
        "closed_subscribers": alive - fanout.alive,
        "server_close_decisions": {code: count - decided_before.get(code, 0) for code, count in decided_after.items()
                                   if count > decided_before.get(code, 0)},
        "wall_s": round(wall, 3),
        "server_cpu_s": None if server_cpu is None else round(server_cpu, 2),
        "server_cpu_share": None if server_cpu is None else round(server_cpu / wall, 2),
        "client_cpu_s": [round(cpu, 2) for cpu in clients],
        "client_cpu_share": [round(cpu / wall, 2) for cpu in clients],
        "client_loop_lag_max_ms": lags,
        "client_unread_max_bytes": unread_bytes,
        "client_receive_buffer_bytes": buffers,
        "publisher_cpu_s": round(parent_cpu, 2),
        "publisher_loop_lag_max_ms": parent_lag,
    }


async def _realtime_phase(url: str, subscribers: int, publishes: int, concurrency: int) -> dict[str, Any]:
    import httpx

    realtime_url = url.removesuffix("/graphql") + "/realtime"
    async with httpx.AsyncClient(base_url=_base(url), timeout=60) as http:
        created = await http.post("/api/ticks", json={"n": -2, "board_id": BOARD_ID})
        tick_id = created.json()["id"]
    sockets, opened = await _open_all(_open_realtime, realtime_url, subscribers, concurrency, [])
    publisher = await _open_realtime(realtime_url)
    fanout = _RealtimeFanout(sockets, publisher, tick_id)
    try:
        await fanout.start()
        result = await fanout.run_round(publishes, 1)
    finally:
        await fanout.stop()
        await publisher.close()
        await asyncio.gather(*(ws.close() for ws in sockets), return_exceptions=True)
    return {"open_seconds": round(opened, 3), **result}


@asynccontextmanager
async def _footprint(pid: int | None) -> AsyncGenerator[dict[str, Any]]:
    """Samples the server's resident memory while the block runs; after it, `server` holds the peak and the CPU
    seconds it took (None without a pid)."""
    peak = 0
    sampling = True
    out: dict[str, Any] = {"server": None}

    async def sample() -> None:
        nonlocal peak
        while sampling and pid is not None:
            usage = _usage(pid)
            if usage is not None:
                peak = max(peak, usage[0])
            await asyncio.sleep(0.5)

    before = _usage(pid) if pid is not None else None
    sampler = asyncio.create_task(sample())
    try:
        yield out
    finally:
        sampling = False
        with contextlib.suppress(asyncio.CancelledError):
            await sampler
    after = _usage(pid) if pid is not None else None
    if before is not None and after is not None:
        out["server"] = {"peak_rss_mib": round(peak / 1024, 1), "cpu_seconds": round(after[1] - before[1], 3)}


async def measure(
    url: str,
    subscribers: int,
    publishes: int,
    open_concurrency: int,
    realtime: bool = True,
    pid: int | None = None,
    *,
    selection: str = "flat",
    tokens: list[str] | None = None,
    open_loop: bool = False,
    max_in_flight: int = 64,
    event: str = "created",
    refused_tokens: list[str] | None = None,
    client_processes: int = 1,
    burst: int | None = None,
) -> dict[str, Any]:
    _closed[0] = 0
    async with _footprint(pid) as footprint:
        graphql, saturation, refusal, bursting = await _graphql_phase(
            url, subscribers, publishes, open_concurrency, selection, tokens or [], open_loop, max_in_flight,
            event, refused_tokens, client_processes=client_processes, burst=burst, pid=pid,
        )
        graphql_closed, _closed[0] = _closed[0], 0
        comparison = await _realtime_phase(url, subscribers, publishes, open_concurrency) if realtime else None
        realtime_closed = _closed[0]
    return {"event": event, "graphql": graphql, "open_loop": saturation, "burst": bursting, "realtime": comparison,
            "refused": refusal,
            "unexpected_closes": {"graphql": graphql_closed, "realtime": realtime_closed if realtime else None},
            "server": footprint["server"]}


def _code(message: dict[str, Any]) -> str | None:
    """The `extensions.code` of an `error` frame's first error."""
    errors = cast("list[dict[str, Any]]", message.get("payload") or [])
    extensions = cast("dict[str, Any]", errors[0].get("extensions") or {}) if errors else {}
    code = extensions.get("code")
    return code if isinstance(code, str) else None


async def settle(http: Any, baseline: dict[str, Any], timeout: float = 15.0) -> dict[str, Any]:
    """Once every socket is closed: wait until the server's connections are back to `baseline`'s, give a closing
    connection a second more, then wait (to `timeout` in all) until its connections, streams and Hub keys are
    back to `baseline`'s and its tasks within `TASK_SLACK` of it (work a closed socket started, such as a check still running, may finish after it), and answer
    what it holds over `baseline` (connections, streams, Hub keys, tasks, file descriptors) and how long that
    took (`settled_s`)."""
    started = time.monotonic()
    deadline = started + timeout
    while (await stats(http))["connections"] > baseline["connections"] and time.monotonic() < deadline:
        await asyncio.sleep(0.2)
    await asyncio.sleep(1.0)
    held = await stats(http)
    while time.monotonic() < deadline and (
        held["connections"] > baseline["connections"] or held["streams"] > baseline["streams"]
        or held["hub_keys"] > baseline["hub_keys"] or held["tasks"] - baseline["tasks"] > TASK_SLACK
    ):
        await asyncio.sleep(0.2)
        held = await stats(http)
    return {
        "settled_s": round(time.monotonic() - started, 1),
        "connections": held["connections"] - baseline["connections"],
        "streams": held["streams"] - baseline["streams"],
        "hub_keys": held["hub_keys"] - baseline["hub_keys"],
        "tasks_over_baseline": held["tasks"] - baseline["tasks"],
        "fds_over_baseline": held["fds"] - baseline["fds"],
    }


TASK_SLACK: Final = 2
"""Tasks over the baseline `leftovers` lets pass: the stats request's own, and one finishing."""
FD_SLACK: Final = 3 * (5 + 10)
"""File descriptors over the baseline `leftovers` lets pass: the database connections the pool may have opened
meanwhile and keeps (`DATABASE_POOL_SIZE` 5 + `DATABASE_MAX_OVERFLOW` 10 by default), each with up to three (the
database, its WAL and shared-memory files). A descriptor leaked per connection or subscription passes it within
seconds of churn; the soak's samples show the count over the run. A run of fewer sockets than this (the smoke
tests) would not show a descriptor leaked per connection."""


FEW_FD_SLACK: Final = 10
"""File descriptors over the baseline the busy and slow modes let pass: their runs left 5 or 6 (the pool's
connections), and one leaked per socket would leave 30 or more."""


def leftovers(left: dict[str, Any], fd_slack: int = FD_SLACK) -> list[str]:
    """The failure for what `settle` found left behind, if anything is: a connection, a stream or a Hub key, or
    more tasks or file descriptors than the slack allows (`fd_slack`: `FD_SLACK`, or the tighter `FEW_FD_SLACK`
    for the busy and slow modes, whose few sockets would hide a descriptor leaked per socket under it)."""
    if (left["connections"] or left["streams"] or left["hub_keys"] or left["tasks_over_baseline"] > TASK_SLACK
            or left["fds_over_baseline"] > fd_slack):
        return [f"left behind: {left}"]
    return []


async def measure_busy(
    url: str, subscribers: int, cycles: int, concurrency: int, *, tokens: list[str] | None = None,
    pid: int | None = None,
) -> dict[str, Any]:
    """`cycles` times: subscribe every socket to `tickCreated { ... board }`, warm up on the ordinary board, then
    create one tick on the slow board: each subscription must end `error`, code `busy`. Beside them a tenth as
    many sockets subscribe without `board` (healthy): a second into the stall a tick is created on the ordinary
    board, and they must all receive it (`healthy_during_stall_ms`); a REST read is timed then too
    (`probe_ms`). After the run the server must hold nothing more than before it (`after`)."""
    import httpx
    from websockets.exceptions import ConnectionClosed

    document = query("created", "relation")
    healthy_count = max(1, subscribers // 10)
    warm = [asyncio.Event() for _ in range(subscribers)]
    busy_at: dict[int, float] = {}
    counts = Counter[str]()
    alive = [True] * subscribers
    all_busy = asyncio.Event()
    marker = [0]
    healthy_got: set[int] = set()
    healthy_all = asyncio.Event()
    healthy_warm = [asyncio.Event() for _ in range(healthy_count)]

    def check() -> None:
        if len(busy_at) >= sum(alive):
            all_busy.set()

    async def receive(index: int, ws: Any) -> None:
        while True:
            try:
                message = json.loads(await ws.recv())
            except ConnectionClosed:
                counts["unexpected_closes"] += 1
                alive[index] = False
                warm[index].set()
                check()
                return
            kind = message.get("type")
            if kind == "ping":
                await ws.send('{"type":"pong"}')
            elif kind == "next":
                if message["payload"].get("data") and message["payload"]["data"]["tickCreated"]["n"] == -1:
                    warm[index].set()
            elif kind == "error":
                code = _code(message)
                if code == "busy":
                    busy_at.setdefault(index, time.perf_counter())
                    counts["busy_errors"] += 1
                    check()
                else:
                    counts[f"error:{code}"] += 1

    async def receive_healthy(index: int, ws: Any) -> None:
        while True:
            try:
                message = json.loads(await ws.recv())
            except ConnectionClosed:
                counts["unexpected_closes"] += 1
                return
            kind = message.get("type")
            if kind == "ping":
                await ws.send('{"type":"pong"}')
            elif kind == "next":
                n = message["payload"]["data"]["tickCreated"]["n"]
                if n == -1:
                    healthy_warm[index].set()
                elif marker[0] and n == marker[0]:
                    healthy_got.add(index)
                    if len(healthy_got) >= healthy_count:
                        healthy_all.set()
            else:
                counts[f"healthy_{kind}"] += 1

    to_busy: list[float] = []
    probes: list[float] = []
    healthy_ms: list[float] = []
    sockets: list[Any] = []
    healthy: list[Any] = []
    receivers: list[asyncio.Task[None]] = []
    async with httpx.AsyncClient(base_url=_base(url), timeout=60) as http:
        baseline = await stats(http)
        try:
            sockets, opened = await _open_all(_open, url, subscribers, concurrency, tokens or [])
            healthy = (await _open_all(_open, url, healthy_count, concurrency, tokens or []))[0]
            receivers = [asyncio.create_task(receive(index, ws)) for index, ws in enumerate(sockets)]
            receivers += [asyncio.create_task(receive_healthy(index, ws)) for index, ws in enumerate(healthy)]
            for ws in healthy:
                await ws.send(json.dumps({"id": "h", "type": "subscribe", "payload": {"query": query("created")}}))
            async with _footprint(pid) as footprint:
                for cycle in range(cycles):
                    for event in warm:
                        event.clear()
                    busy_at.clear()
                    all_busy.clear()
                    for index, ws in enumerate(sockets):
                        if alive[index]:
                            await ws.send(json.dumps({"id": "1", "type": "subscribe", "payload": {"query": document}}))
                    deadline = time.monotonic() + 120
                    while not all(event.is_set() for event in [*warm, *healthy_warm]):
                        if time.monotonic() > deadline:
                            raise TimeoutError("not every subscription received a warm-up event within 120 s")
                        await http.post("/api/ticks", json={"n": -1, "board_id": BOARD_ID})
                        await asyncio.sleep(0.25)
                    started = time.perf_counter()
                    answer = await http.post("/api/ticks", json={"n": 0, "board_id": SLOW_BOARD_ID})
                    answer.raise_for_status()
                    await asyncio.sleep(1.0)
                    probe = time.perf_counter()
                    (await http.get(f"/api/boards/{BOARD_ID}")).raise_for_status()
                    probes.append(time.perf_counter() - probe)
                    healthy_got.clear()
                    healthy_all.clear()
                    marker[0] = 1_000_000 + cycle
                    sent = time.perf_counter()
                    (await http.post("/api/ticks", json={"n": marker[0], "board_id": BOARD_ID})).raise_for_status()
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(healthy_all.wait(), 10)
                    if healthy_all.is_set():
                        healthy_ms.append(time.perf_counter() - sent)
                    else:
                        counts["healthy_missed"] += healthy_count - len(healthy_got)
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(all_busy.wait(), 30)
                    to_busy += [at - started for at in busy_at.values()]
        finally:
            for task in receivers:
                task.cancel()
            await asyncio.gather(*receivers, return_exceptions=True)
            await asyncio.gather(*(ws.close() for ws in [*sockets, *healthy]), return_exceptions=True)
        left = await settle(http, baseline)
    other = {key: value for key, value in counts.items() if key.startswith(("error:", "healthy_"))}
    failures: list[str] = leftovers(left, FEW_FD_SLACK)
    if counts["busy_errors"] != subscribers * cycles:
        failures.append(f"{counts['busy_errors']} busy errors, expected {subscribers * cycles}")
    if other or counts["unexpected_closes"]:
        failures.append(f"other errors {other}, unexpected closes {counts['unexpected_closes']}")
    return {
        "cycles": cycles, "subscribers": subscribers, "healthy_subscribers": healthy_count,
        "open_seconds": round(opened, 3),
        "expected": subscribers * cycles, "busy_errors": counts["busy_errors"],
        "other_errors": other, "unexpected_closes": counts["unexpected_closes"], "failures": failures,
        "to_busy_p50_ms": round(_percentile(to_busy, 0.50) * 1000, 1) if to_busy else None,
        "to_busy_max_ms": round(max(to_busy) * 1000, 1) if to_busy else None,
        "probe_ms": [round(probe * 1000, 1) for probe in probes],
        "healthy_during_stall_ms": [round(ms * 1000, 1) for ms in healthy_ms],
        "after": left,
        "server": footprint["server"],
    }


async def measure_slow(
    url: str, subscribers: int, slow: int, *, publishes: int = 20000, in_flight: int = 8, concurrency: int = 200,
    pid: int | None = None, batch: int = 100, stop_when_closed: bool = False,
) -> dict[str, Any]:
    """One arm of the slow-consumer comparison: `slow` sockets that never read (0: the control arm) beside
    `subscribers` that do, while `publishes` ticks are created in rounds of `batch`, `in_flight` at a time; the
    same number either way, so the arms compare. `publishes_until_all_closed` is the first round end at which
    the server had decided to close every slow socket 1013: an upper bound at `batch` resolution. The server
    must run with an idle timeout longer than the run (`_server` sets an hour): a socket that never reads never
    answers the server's idle ping either, and would otherwise be closed 4408 first. After the run the server
    must hold nothing more than before it (`after`). With `stop_when_closed` the arm ends once every close is
    decided (or at `publishes`), as a smoke test wants. The healthy subscribers must receive every event, except
    those the server reported it gave up on (`shortfall`): on a starved machine a receiver group's re-read can
    outlast its bound, and that push is missed by design. A run with such misses and nothing else is `starved`,
    not a failure; an event missed by some sockets only, or more misses than the server reported, still is one."""
    import httpx
    from websockets.exceptions import ConnectionClosed

    _closed[0] = 0
    document = query("created")
    slow_sockets: list[Any] = []
    sockets: list[Any] = []
    fanout: _GraphQLFanout | None = None
    rounds: list[dict[str, Any]] = []
    per_round: list[dict[str, Any]] = []
    published = 0
    until_closed: int | None = None
    codes = Counter[str]()
    async with httpx.AsyncClient(base_url=_base(url), timeout=60) as http:
        baseline = await stats(http)
        try:
            for _ in range(slow):
                slow_sockets.append(await _open(url, slow=True))
            for ws in slow_sockets:
                await ws.send(json.dumps({"id": "1", "type": "subscribe", "payload": {"query": document}}))
            sockets, opened = await _open_all(_open, url, subscribers, concurrency, [])
            fanout = _GraphQLFanout(sockets, _base(url))
            await fanout.start()
            await wait_ready(fanout.http, subscribers + slow, fanout=fanout)
            before = await stats(fanout.http)
            start = _usage(pid) if pid is not None else None
            cpu_start: float | None = start[1] if start is not None else None
            async with _footprint(pid) as footprint:
                while published < publishes:
                    rounds.append(await fanout.run_round(min(batch, publishes - published), in_flight))
                    published += rounds[-1]["publishes"]
                    usage = _usage(pid) if pid is not None else None
                    cpu_now: float | None = usage[1] if usage is not None else None
                    per_round.append({
                        "published": published, "delivered": rounds[-1]["delivered"],
                        "seconds": rounds[-1]["seconds"], "e2e_p50_ms": rounds[-1]["e2e_p50_ms"],
                        "cpu_s": round(cpu_now - cpu_start, 2) if cpu_now is not None and cpu_start is not None else None,
                    })
                    decided_now = _closes(await stats(fanout.http), before)  # in both arms: the same requests
                    if slow and until_closed is None and decided_now.get("1013", 0) >= slow:
                        until_closed = published
                        if stop_when_closed:  # how many creates that takes depends on the OS's socket buffers
                            break
            after = await stats(fanout.http)

            async def drain(ws: Any) -> None:
                try:
                    async with asyncio.timeout(30):
                        while True:
                            await ws.recv()
                except ConnectionClosed as exc:
                    codes[str(exc.rcvd.code) if exc.rcvd is not None else "none"] += 1
                except TimeoutError:
                    codes["still_open"] += 1

            await asyncio.gather(*(drain(ws) for ws in slow_sockets))
        finally:
            if fanout is not None:
                await fanout.stop()
                await fanout.close()
            await asyncio.gather(*(ws.close() for ws in [*sockets, *slow_sockets]), return_exceptions=True)
        left = await settle(http, baseline)
    assert fanout is not None  # set before anything that could fail without raising out of here
    decided = _closes(after, before)
    healthy = combine(rounds, [fanout.last[n] - fanout.sent[n] for n in fanout.last])
    # Every socket here is anonymous: one receiver group, so one missed push is one event missed by all. The misses
    # count from `before` (after warm-up): a warm-up push missed and logged after it widens the allowance by one,
    # which excuses a real loss only if that loss is whole (every socket, in the same run); partial loss never is.
    short = shortfall(fanout.receipts, range(fanout.next_n), subscribers,
                      after.get("missed_pushes", 0) - before.get("missed_pushes", 0))
    failures: list[str] = leftovers(left, FEW_FD_SLACK)
    if decided.get("1013", 0) != slow or set(decided) - {"1013"}:
        failures.append(f"the server's close decisions were {decided}, expected {slow} x 1013")
    if set(codes) - {"1013", "none"}:
        failures.append(f"the slow sockets read close codes {dict(codes)}")
    healthy_failures, starved = healthy_verdict(_closed[0], bool(healthy.get("incomplete")), short)
    failures += healthy_failures
    server = footprint["server"]
    return {
        "send_queue": after["send_queue"], "idle_timeout": after["idle_timeout"],
        "slow_consumers": slow, "published": published, "batch": batch, "publishes_until_all_closed": until_closed,
        "server_close_decisions": decided, "slow_closed_1013": decided.get("1013", 0),
        "slow_close_codes": dict(codes),
        "healthy": {**healthy, "open_seconds": round(opened, 3), "unexpected_closes": _closed[0],
                    "busy_retries": fanout.retries, **{k: v for k, v in short.items() if k != "explained"},
                    "starved": starved},
        "server_cpu_us_per_event": (round(server["cpu_seconds"] / healthy["delivered"] * 1e6, 1)
                                    if server is not None and healthy["delivered"] else None),
        "per_round": per_round, "after": left, "failures": failures, "server": server,
    }


def _closes(now: dict[str, Any], before: dict[str, Any]) -> dict[str, int]:
    """The close decisions (by code) the server made between two `stats`."""
    then: dict[str, int] = before["closes"]
    return {code: count - then.get(code, 0) for code, count in now["closes"].items() if count - then.get(code, 0)}


async def measure_soak(
    url: str, *, seconds: float, base: int, churn: int, rate: float, tokens: list[str] | None = None,
    pid: int | None = None, sample_every: float = 10.0,
) -> dict[str, Any]:
    """`base` subscribed sockets for `seconds`, `churn` of them replaced and `churn` resubscribed each second, a
    tick created `rate` times a second (both scheduled on the clock, not after the work); every other replaced
    socket (the first, third, ...) is aborted (no close frame) and each second one more client subscribes and is aborted at once. The
    server's holdings, tasks, file descriptors and memory are sampled every `sample_every` s. A worker
    (publisher, churner) that fails ends the soak with its error. After every socket is closed the server must
    hold no connection, subscription or Hub key, and its tasks and file descriptors must be back near their
    count before the first socket opened (`after`, `leftovers`). The memory trend is fitted from the first
    minute on, with its standard error and an upper bound: macOS resident memory swings by tens of MiB from
    sample to sample, so a 10-minute soak cannot see a leak of a few MiB."""
    import httpx
    from websockets.exceptions import ConnectionClosed

    tokens = tokens or []
    document = query("created")
    counts = Counter[str]()
    live: dict[int, tuple[Any, asyncio.Task[None]]] = {}
    serial = itertools.count()
    chooser = random.Random(1)

    async def receive(ws: Any) -> None:
        while True:
            try:
                message = json.loads(await ws.recv())
            except ConnectionClosed:
                counts["unexpected_closes"] += 1
                return
            kind = message.get("type")
            if kind == "ping":
                await ws.send('{"type":"pong"}')
            elif kind == "next":
                counts["received"] += 1
            elif kind in ("error", "complete"):
                counts["errors"] += 1

    async def add() -> None:
        index = next(serial)
        ws = await _open(url, tokens[index % len(tokens)] if tokens else None)
        task = asyncio.create_task(receive(ws))
        await ws.send(json.dumps({"id": "1", "type": "subscribe", "payload": {"query": document}}))
        live[index] = (ws, task)
        counts["opened"] += 1

    async def remove(index: int, abrupt: bool = False) -> None:
        """Close socket `index`: cleanly, or `abrupt`ly (the transport aborted: no close frame, a reset)."""
        ws, task = live.pop(index)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        if abrupt:
            ws.transport.abort()
            counts["aborted"] += 1
        else:
            await ws.close()
        counts["closed"] += 1

    async def die_subscribing() -> None:
        """A client that sends a subscribe and is gone at once (aborted; the frame may not reach the server, so this
        counts attempts, not subscriptions the server began)."""
        index = next(serial)
        ws = await _open(url, tokens[index % len(tokens)] if tokens else None)
        await ws.send(json.dumps({"id": "1", "type": "subscribe", "payload": {"query": document}}))
        ws.transport.abort()
        counts["died_subscribing"] += 1

    async def resubscribe(index: int) -> None:
        ws, task = live[index]
        if task.done():  # the server closed it: counted by its receiver (a failure of the soak), and replaced
            await remove(index)
            await add()
            return
        await ws.send(json.dumps({"id": "1", "type": "complete"}))
        await ws.send(json.dumps({"id": "1", "type": "subscribe", "payload": {"query": document}}))
        counts["resubscribed"] += 1

    samples: list[dict[str, Any]] = []
    stop = asyncio.Event()
    async with httpx.AsyncClient(base_url=_base(url), timeout=60) as http:

        async def publisher() -> None:
            at = time.monotonic()
            while not stop.is_set():
                try:
                    answer = await http.post("/api/ticks", json={"n": counts["published"], "board_id": BOARD_ID})
                    status = answer.status_code
                    counts["published" if status < 300 else "busy_503" if status == 503 else "errors"] += 1
                except httpx.HTTPError:
                    counts["errors"] += 1
                at += 1 / rate
                await asyncio.sleep(max(at - time.monotonic(), 0))

        async def churner() -> None:
            at = time.monotonic()
            while not stop.is_set():
                at += 1.0
                await asyncio.sleep(max(at - time.monotonic(), 0))
                chosen = chooser.sample(sorted(live), min(2 * churn, len(live)))
                for turn, index in enumerate(chosen[:churn]):
                    await remove(index, abrupt=turn % 2 == 0)  # every other one (3 of 5) without a close frame
                for _ in range(churn):
                    await add()
                await die_subscribing()
                for index in chosen[churn:]:
                    await resubscribe(index)

        async def sample(started: float) -> None:
            usage = _usage(pid) if pid is not None else None
            held = await stats(http)
            samples.append({
                "t": round(time.monotonic() - started, 1), "connections": held["connections"],
                "streams": held["streams"], "hub_keys": held["hub_keys"], "tasks": held["tasks"], "fds": held["fds"],
                "rss_mib": round(usage[0] / 1024, 1) if usage is not None else None,
            })

        baseline = await stats(http)
        usage = _usage(pid) if pid is not None else None
        rss_before = round(usage[0] / 1024, 1) if usage is not None else None
        for _ in range(base):
            await add()
        await wait_ready(http, base)
        started = time.monotonic()
        workers = [asyncio.create_task(publisher()), asyncio.create_task(churner())]
        try:
            while time.monotonic() - started < seconds:
                await sample(started)
                for worker in workers:
                    if worker.done():
                        worker.result()  # its error ends the soak
                        raise RuntimeError("a soak worker stopped early")
                await asyncio.sleep(min(sample_every, max(seconds - (time.monotonic() - started), 0)))
            await sample(started)
            for worker in workers:  # one that failed in the last interval as well
                if worker.done():
                    worker.result()
                    raise RuntimeError("a soak worker stopped early")
        finally:
            stop.set()
            elapsed = time.monotonic() - started
            await asyncio.gather(*workers, return_exceptions=True)
            for index in list(live):
                await remove(index)
        after = await settle(http, baseline)
        usage = _usage(pid) if pid is not None else None
        rss_after = round(usage[0] / 1024, 1) if usage is not None else None
    # The trend leaves out the first five minutes (or half of a shorter soak): the server's memory settles for
    # minutes after the base sockets open (it falls, as the allocator gives back what the start-up took), and a
    # line fitted to that curve is not a trend.
    skip = min(300.0, seconds / 2)
    rss = [(s["t"], s["rss_mib"]) for s in samples if s["rss_mib"] is not None and s["t"] >= skip]
    rss_slope, rss_error = trend(rss)
    failures: list[str] = leftovers(after)
    if counts["errors"] or counts["unexpected_closes"]:
        failures.append(f"{counts['errors']} errors, {counts['unexpected_closes']} unexpected closes")
    return {
        "seconds": seconds, "base": base, "churn_per_s": churn, "publish_rate": rate,
        "achieved": {"publishes_per_s": round(counts["published"] / elapsed, 1),
                     "replaced_per_s": round(counts["closed"] / elapsed, 1),
                     "resubscribed_per_s": round(counts["resubscribed"] / elapsed, 1)},
        "opened": counts["opened"], "closed": counts["closed"], "resubscribed": counts["resubscribed"],
        "published": counts["published"], "busy_503": counts["busy_503"], "received": counts["received"],
        "errors": counts["errors"], "unexpected_closes": counts["unexpected_closes"],
        "streams_max": max((s["streams"] for s in samples), default=0),
        "hub_keys_max": max((s["hub_keys"] for s in samples), default=0),
        "tasks_max": max((s["tasks"] for s in samples), default=0),
        "fds_max": max((s["fds"] for s in samples), default=0),
        "aborted": counts["aborted"], "died_subscribing": counts["died_subscribing"],
        "rss_mib_before": rss_before, "rss_mib_after": rss_after,
        "rss_trend": {"from_s": skip, "points": len(rss), "mib_per_min": round(rss_slope * 60, 2),
                      # Fewer than three points have no error to speak of: None, not 0 or NaN.
                      "standard_error": round(rss_error * 60, 2) if len(rss) >= 3 else None,
                      "upper_95_mib_per_min": (round((rss_slope + t_975(len(rss) - 2) * rss_error) * 60, 2)
                                               if len(rss) >= 3 else None)},
        "after": after, "failures": failures,
        "samples": samples,
    }


HEADLINE: Final = ("delivered_per_s", "e2e_p50_ms", "e2e_p95_ms", "e2e_p99_ms")


def _median(runs: list[dict[str, Any]]) -> dict[str, Any]:
    """The median of each headline measure across `runs`."""
    medians: dict[str, Any] = {}
    for phase in ("graphql", "realtime"):
        if all(run[phase] is not None for run in runs):
            medians[phase] = {key: round(statistics.median(run[phase][key] for run in runs), 1) for key in HEADLINE}
            medians[phase]["range"] = {  # the runs' lowest and highest: three runs on a shared machine vary
                key: [min(run[phase][key] for run in runs), max(run[phase][key] for run in runs)] for key in HEADLINE
            }
    if all(run["open_loop"] is not None for run in runs):
        ceilings = [run["open_loop"]["ceiling"] for run in runs if run["open_loop"]["ceiling"] is not None]
        if ceilings:  # the best step in which the server closed no subscriber
            medians["open_loop_ceiling"] = {
                key: round(statistics.median(c[key] for c in ceilings), 1) for key in (*HEADLINE, "in_flight")
            }
        medians["open_loop_stopped_by_closes"] = [run["open_loop"].get("stopped_by_closes") for run in runs]
    if all(run.get("burst") is not None for run in runs):
        medians["burst"] = burst_summary([run["burst"] for run in runs])
    medians["unexpected_closes"] = {
        phase: sum(run["unexpected_closes"][phase] or 0 for run in runs) for phase in ("graphql", "realtime")
    }
    if all(run.get("refused") is not None for run in runs):
        medians["refused_received"] = sum(run["refused"]["received"] for run in runs)
    medians["incomplete_rounds"] = sum(
        1 for run in runs for step in _rounds(run) if step.get("incomplete")
    )
    medians.update(_server_median(runs))
    return medians


def burst_summary(bursts: list[dict[str, Any]]) -> dict[str, Any]:
    """The bursts of the runs taken together: the in-flight count, the closes summed (and by code), and the
    median of the latency and of each side's CPU share (for the clients, the busiest process of each run)."""
    def med(values: Iterable[Any]) -> Any:
        present = [value for value in values if value is not None]
        return round(statistics.median(present), 2) if present else None

    decisions: Counter[str] = Counter()
    for burst in bursts:
        decisions.update(burst["server_close_decisions"])
    return {
        "in_flight": bursts[0]["in_flight"],
        "closed_subscribers_all": [burst["closed_subscribers"] for burst in bursts],
        "server_close_decisions_total": dict(decisions),
        "delivered_all": [burst["delivered"] for burst in bursts],
        **{key: med(burst[key] for burst in bursts) for key in HEADLINE},
        "server_cpu_share": med(burst["server_cpu_share"] for burst in bursts),
        "busiest_client_cpu_share": med(max(burst["client_cpu_share"]) for burst in bursts),
        "client_loop_lag_max_ms_all": [max(burst["client_loop_lag_max_ms"]) for burst in bursts],
        "client_unread_max_bytes_all": [max(burst.get("client_unread_max_bytes") or [0]) for burst in bursts],
    }


def _server_median(runs: list[dict[str, Any]]) -> dict[str, Any]:
    servers = [run["server"] for run in runs if run.get("server") is not None]
    if not servers:
        return {}
    return {"server": {
        "peak_rss_mib": round(statistics.median(s["peak_rss_mib"] for s in servers), 1),
        "cpu_seconds": round(statistics.median(s["cpu_seconds"] for s in servers), 1),
    }}


def _mode_median(mode: str, runs: list[dict[str, Any]]) -> dict[str, Any]:
    """The summary of `runs` of the busy, slow or soak mode: medians (and every run's value, where they vary) of
    their measures, totals of their counts, and every failure."""
    def med(values: Iterable[Any]) -> Any:
        present = [value for value in values if value is not None]
        return round(statistics.median(present), 1) if present else None

    if mode == "busy":
        summary: dict[str, Any] = {
            "busy_errors_total": sum(run["busy_errors"] for run in runs),
            "expected_total": sum(run["expected"] for run in runs),
            "unexpected_closes_total": sum(run["unexpected_closes"] for run in runs),
            "to_busy_p50_ms": med(run["to_busy_p50_ms"] for run in runs),
            "to_busy_max_ms": max((run["to_busy_max_ms"] or 0 for run in runs), default=None),
            "probe_ms_all": [ms for run in runs for ms in run["probe_ms"]],
            "healthy_during_stall_ms_all": [ms for run in runs for ms in run["healthy_during_stall_ms"]],
        }
        failures = [failure for run in runs for failure in run["failures"]]
    elif mode == "slow":
        summary = {}
        failures: list[str] = []
        for arm in ("slow", "control"):
            arms = [run[arm] for run in runs]
            summary[arm] = {
                "slow_consumers_total": sum(a["slow_consumers"] for a in arms),
                "slow_closed_1013_total": sum(a["slow_closed_1013"] for a in arms),
                "publishes_until_all_closed_all": [a["publishes_until_all_closed"] for a in arms],
                "healthy_delivered_per_s_all": [a["healthy"]["delivered_per_s"] for a in arms],
                "healthy_e2e_p50_ms_all": [a["healthy"]["e2e_p50_ms"] for a in arms],
                "server_cpu_us_per_event_all": [a["server_cpu_us_per_event"] for a in arms],
                "server_cpu_us_per_event": med(a["server_cpu_us_per_event"] for a in arms),
                "healthy_unexpected_closes_total": sum(a["healthy"]["unexpected_closes"] for a in arms),
                "healthy_incomplete_rounds_total": sum(1 for a in arms if a["healthy"].get("incomplete")),
            }
            failures += [f"{arm}: {failure}" for a in arms for failure in a["failures"]]
        # Both arms over the creates the slow sockets were open for, run by run.
        summary["while_open"] = [
            {arm: window(run[arm].get("per_round", []), run["slow"]["publishes_until_all_closed"])
             for arm in ("slow", "control")}
            for run in runs if run["slow"]["publishes_until_all_closed"] is not None
        ]
        return {**summary, "failures": failures}
    else:
        summary = {
            "errors_total": sum(run["errors"] for run in runs),
            "unexpected_closes_total": sum(run["unexpected_closes"] for run in runs),
            "after": [run["after"] for run in runs],
            "rss_trend": [run["rss_trend"] for run in runs],
        }
        failures = [failure for run in runs for failure in run["failures"]]
    return {**summary, "failures": failures, **_server_median(runs)}


def window(per_round: list[dict[str, Any]], upto: int) -> dict[str, Any] | None:
    """The healthy subscribers' delivery over the rounds of a slow-consumer arm up to `upto` creates (the slow
    arm's `publishes_until_all_closed`, so that both arms are compared while the slow sockets were open): the rate
    over those rounds, the median of their p50s, and the server's CPU per event delivered in them."""
    rows = [row for row in per_round if row["published"] <= upto]
    if not rows:
        return None
    delivered = sum(row["delivered"] for row in rows)
    seconds = max(sum(row["seconds"] for row in rows), 1e-9)
    cpu = rows[-1]["cpu_s"]
    p50s = [row["e2e_p50_ms"] for row in rows if row["e2e_p50_ms"] == row["e2e_p50_ms"]]  # not NaN
    return {
        "creates": rows[-1]["published"], "rounds": len(rows), "delivered_per_s": round(delivered / seconds, 1),
        "e2e_p50_ms_median": round(statistics.median(p50s), 2) if p50s else None,
        "server_cpu_us_per_event": round(cpu / delivered * 1e6, 1) if cpu is not None and delivered else None,
    }


def _rounds(run: dict[str, Any]) -> list[dict[str, Any]]:
    rounds = [run["graphql"]]
    if run["open_loop"] is not None:
        rounds += run["open_loop"]["steps"]
    if run.get("burst") is not None:
        rounds.append(run["burst"])
    if run["realtime"] is not None:
        rounds.append(run["realtime"])
    return rounds


def _load() -> list[float] | None:
    return [round(value, 2) for value in os.getloadavg()] if hasattr(os, "getloadavg") else None


def check_options(
    *, event: str, refused_groups: int, url: str | None, callers: int, open_loop: bool, slow: int | None = None,
    client_processes: int = 1, burst: int | None = None, subscribers: int | None = None, mode: str = "fanout",
) -> None:
    """SystemExit for options that do not go together."""
    if slow is not None:
        if slow < 1:
            raise SystemExit("--slow-consumers needs at least 1 (the control arm is the run without them)")
        if url:
            raise SystemExit("--slow-consumers needs the local server (each arm starts one of its own): drop --url")
        if callers > 1 or refused_groups:
            raise SystemExit("--slow-consumers runs anonymous subscribers: drop --callers and --refused-groups")
    if url and callers > 1:
        raise SystemExit("--callers above 1 needs the local server (it creates the users): drop --url")
    if refused_groups and event not in ("created", "updated"):
        raise SystemExit("--refused-groups needs --event created or updated: a JSON event's subscribe check is its "
                         "delivery policy, and deleted checks visibility when it subscribes")
    if refused_groups and url:
        raise SystemExit("--refused-groups needs the local server (it creates the refused users): drop --url")
    if open_loop and event == "deleted":
        raise SystemExit("--open-loop does not go with --event deleted (its subscriptions are made per batch)")
    if client_processes < 1:
        raise SystemExit("--client-processes must be at least 1")
    if client_processes > 1:
        if mode != "fanout":
            raise SystemExit("--client-processes goes with the fan-out only (not --busy, --slow-consumers or --soak)")
        if event == "deleted":
            raise SystemExit("--client-processes does not go with --event deleted (its subscriptions are made per "
                             "batch, from this process)")
        if subscribers is not None and client_processes > subscribers:
            raise SystemExit("more client processes than subscribers: lower --client-processes")
    if burst is not None:
        if mode != "fanout":
            raise SystemExit("--burst goes with the fan-out only (not --busy, --slow-consumers or --soak)")
        if burst < 1:
            raise SystemExit("--burst needs at least 1 in flight")
        if event == "deleted":
            raise SystemExit("--burst does not go with --event deleted (its subscriptions are made per batch)")


def _mode(args: argparse.Namespace) -> str:
    if args.busy:
        return "busy"
    if args.slow_consumers is not None:
        return "slow"
    if args.soak:
        return "soak"
    return "fanout"


async def _run_once(args: argparse.Namespace, mode: str, server: Server) -> dict[str, Any]:
    if mode == "busy":
        return await measure_busy(server.url, args.subscribers, args.busy, args.open_concurrency,
                                  tokens=server.tokens, pid=server.pid)
    if mode == "soak":
        return await measure_soak(server.url, seconds=args.soak, base=args.subscribers, churn=args.churn,
                                  rate=args.rate, tokens=server.tokens, pid=server.pid)
    return await measure(server.url, args.subscribers, args.publishes, args.open_concurrency, not args.no_realtime,
                         server.pid, tokens=server.tokens, selection=args.selection, open_loop=args.open_loop,
                         max_in_flight=args.max_in_flight, event=args.event,
                         refused_tokens=server.refused_tokens or None, client_processes=args.client_processes,
                         burst=args.burst)


async def _main(args: argparse.Namespace) -> dict[str, Any]:
    mode = _mode(args)
    check_options(event=args.event, refused_groups=args.refused_groups, url=args.url, callers=args.callers,
                  open_loop=args.open_loop, slow=args.slow_consumers, client_processes=args.client_processes,
                  burst=args.burst, subscribers=args.subscribers, mode=mode)
    send_queue = args.send_queue
    load_before = _load()
    runs: list[dict[str, Any]] = []
    for index in range(args.runs):
        before = _load()
        if mode == "slow":  # each run: both arms, each on a server of its own, the order alternating
            run: dict[str, Any] = {"order": ["slow", "control"] if index % 2 == 0 else ["control", "slow"]}
            for arm in run["order"]:
                async with _server(1, 0, send_queue) as server:
                    run[arm] = await measure_slow(
                        server.url, args.subscribers, args.slow_consumers if arm == "slow" else 0,
                        publishes=args.slow_publishes, in_flight=args.in_flight, concurrency=args.open_concurrency,
                        pid=server.pid)
        elif args.url:
            run = await _run_once(args, mode, Server(args.url, None, [], []))
        else:
            async with _server(args.callers, args.refused_groups, send_queue) as server:
                run = await _run_once(args, mode, server)
        run["load_average"] = {"before": before, "after": _load()}
        runs.append(run)
    commit = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True, text=True).stdout.strip()
    arguments: dict[str, Any] = {"mode": mode, "subscribers": args.subscribers, "runs": args.runs,
                                 "callers": args.callers, "open_concurrency": args.open_concurrency}
    if mode == "fanout":
        arguments |= {"event": args.event, "publishes": args.publishes, "selection": args.selection,
                      "refused_groups": args.refused_groups, "open_loop": args.open_loop,
                      "max_in_flight": args.max_in_flight if args.open_loop else None,
                      "burst": args.burst, "client_processes": args.client_processes,
                      "realtime": not args.no_realtime}
    elif mode == "busy":
        arguments |= {"cycles": args.busy, "selection": "relation"}
    elif mode == "slow":
        arguments |= {"slow_consumers": args.slow_consumers, "slow_publishes": args.slow_publishes,
                      "in_flight": args.in_flight}
    else:
        arguments |= {"seconds": args.soak, "churn": args.churn, "rate": args.rate}
    return {
        "meta": {
            "date": datetime.now(UTC).isoformat(timespec="seconds"),
            "commit": commit,
            "machine": f"{platform.system()} {platform.machine()}, {os.cpu_count()} CPUs",
            "load_average_before": load_before,
            "load_average_after": _load(),
            "server": args.url or "local Granian, 1 worker, memory broker, SQLite",
            "args": arguments,
            "send_queue": None if args.url else send_queue,
            "idle_timeout": None if args.url else 3600,
        },
        "median": _median(runs) if mode == "fanout" else _mode_median(mode, runs),
        "runs": runs,
    }


def store(path: Path, label: str, report: dict[str, Any]) -> None:
    """Put `report` under `configurations.<label>` of the results file at `path`, keeping the others."""
    existing: dict[str, Any] = json.loads(path.read_text()) if path.exists() else {}
    configurations: dict[str, Any] = existing.get("configurations", {})
    configurations[label] = report
    path.write_text(json.dumps({"note": NOTE, "configurations": configurations}, indent=2) + "\n")


def _summary_line(args: argparse.Namespace, mode: str, summary: dict[str, Any]) -> str:
    if mode != "fanout":
        return f"{mode} summary of {args.runs}: {json.dumps(summary)}"
    graphql = summary["graphql"]
    line = (f"median of {args.runs}: graphql {args.event} closed loop: {graphql['delivered_per_s']} events/s "
            f"(e2e p50 {graphql['e2e_p50_ms']} ms, p99 {graphql['e2e_p99_ms']} ms)")
    if "open_loop_ceiling" in summary:
        ceiling = summary["open_loop_ceiling"]
        line += (f"; open-loop ceiling: {ceiling['delivered_per_s']} events/s at {ceiling['in_flight']} in flight "
                 f"(e2e p50 {ceiling['e2e_p50_ms']} ms, p99 {ceiling['e2e_p99_ms']} ms)")
    if "burst" in summary:
        burst = summary["burst"]
        line += (f"; burst at {burst['in_flight']} in flight: closed {burst['closed_subscribers_all']} "
                 f"(server: {burst['server_close_decisions_total']}), e2e p50 {burst['e2e_p50_ms']} ms, CPU share "
                 f"server {burst['server_cpu_share']}, busiest client process {burst['busiest_client_cpu_share']}, "
                 f"longest client stall {burst['client_loop_lag_max_ms_all']} ms")
    if "realtime" in summary:
        line += (f"; realtime (not like-for-like): {summary['realtime']['delivered_per_s']} msg/s "
                 f"(e2e p50 {summary['realtime']['e2e_p50_ms']} ms, p99 {summary['realtime']['e2e_p99_ms']} ms)")
    if "refused_received" in summary:
        line += f"; refused sockets received: {summary['refused_received']}"
    return f"{line}; unexpected closes: {summary['unexpected_closes']}; incomplete rounds: {summary['incomplete_rounds']}"


def failed(mode: str, summary: dict[str, Any]) -> bool:
    """Whether a summary shows a run that went wrong (stored all the same, for the record)."""
    if mode != "fanout":
        return bool(summary["failures"])
    closes = summary["unexpected_closes"]
    return bool(summary["incomplete_rounds"] or closes["graphql"] or closes["realtime"]
                or summary.get("refused_received"))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--subscribers", type=int, default=200)
    parser.add_argument("--publishes", type=int, default=100)
    parser.add_argument("--open-concurrency", type=int, default=200)
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--event", choices=EVENTS, default="created", help="the event the fan-out publishes")
    parser.add_argument("--selection", choices=sorted(SELECTIONS), default="flat",
                        help="flat: id and n; relation: also the tick's board (a belongs-to)")
    parser.add_argument("--callers", type=int, default=1,
                        help="distinct callers (receiver groups) the sockets are spread over; 1: all anonymous")
    parser.add_argument("--refused-groups", type=int, default=0,
                        help="more sockets, each a user ticks.get refuses (created and updated)")
    parser.add_argument("--open-loop", action="store_true",
                        help="after the closed loop, raise the publishes in flight until the delivered rate stops rising")
    parser.add_argument("--max-in-flight", type=int, default=64)
    parser.add_argument("--burst", type=int, default=None, metavar="IN_FLIGHT",
                        help="after the closed loop, one round of --publishes at IN_FLIGHT in flight, with each side's CPU")
    parser.add_argument("--client-processes", type=int, default=1, metavar="N",
                        help="spread the fan-out's subscribers over N client processes (this one publishes)")
    parser.add_argument("--no-realtime", action="store_true", help="skip the realtime door's phase")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--busy", type=int, default=0, metavar="CYCLES", help="the per-event busy bound, CYCLES times")
    modes.add_argument("--slow-consumers", type=int, default=None, metavar="N",
                       help="N sockets that never read, each run beside a control arm without them")
    modes.add_argument("--soak", type=float, default=0, metavar="SECONDS", help="a soak with churn, SECONDS long")
    parser.add_argument("--slow-publishes", type=int, default=20000,
                        help="--slow-consumers: ticks created in each arm")
    parser.add_argument("--send-queue", type=int, default=DEFAULT_SEND_QUEUE,
                        help="the server's REALTIME_SEND_QUEUE (default: Bast's default, 256)")
    parser.add_argument("--in-flight", type=int, default=8, help="--slow-consumers: creates in flight")
    parser.add_argument("--churn", type=int, default=5, help="--soak: sockets replaced and resubscribed a second")
    parser.add_argument("--rate", type=float, default=20, help="--soak: ticks created a second")
    parser.add_argument("--url", default=None, help="the app's ws://host:port/graphql (default: start a local one)")
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--label", default=None, help="with --out: store the report under configurations.<label>")
    args = parser.parse_args()
    if args.callers < 1:
        parser.error("--callers must be at least 1")
    report = asyncio.run(_main(args))
    text = json.dumps(report, indent=2)
    print(text)
    if args.out is not None:
        if args.label:
            store(args.out, args.label, report)
        else:
            args.out.write_text(text + "\n")
    summary = report["median"]
    print(f"\n{_summary_line(args, _mode(args), summary)}", file=sys.stderr)
    if failed(_mode(args), summary):
        sys.exit(1)


if __name__ == "__main__":
    main()
