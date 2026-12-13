# One-hour soak: GraphQL subscriptions

Read with [the analysis of this run](analysis.md).

**FAIL**: 2026-12-13T01:45:28+00:00, measured at commit `8d198bc3` (verdict and summary written at `2db5223b` with `--render`), Darwin arm64, 10 CPUs. Ticket 17tnw2bt8fk.

100 sockets over 10 callers for 65 minutes (5 min warm-up). Each second, 5 sockets were replaced (every other one aborted), 5 resubscribed, and one dropped while subscribing; 20 ticks were created a second. Sampled every 10 s. Server: local Granian, 1 worker, memory broker, SQLite, default send queue; the client ran on the same machine. Run with `python -m bench.ladder.soak_monitor`.

## Failures

- queue_depth rises over the last 30 min: 2.8995/min (+86.5 on a mean of 47.12)
- latency_p50_ms rises over the last 30 min: 142.5569/min (+4252.95 on a mean of 2494.14)
- latency_p99_ms rises over the last 30 min: 155.8375/min (+4649.15 on a mean of 3204.45)

## Pass criteria

| Criterion | Result |
|---|---|
| Every series flat over the last 30 min | no |
| p99, last 10 min against first 10 min after warm-up (at most 120%) | 26223.05 ms against 39656.06 ms (ratio 0.661) |
| Errors, unexpected closes, failed publishes | 0, 0, 0 |
| Client errors; the soak ended early | 0; no |
| Publishes answered 503, not sent again (at most 0.1%) | 0 of 77829 |
| Publishes achieved (at least 95% of 20.0/s) | 19.96/s |
| Deliveries after warm-up against expected (at least 95%) | 99.61% |
| Deliveries later than 120 s | 0 |
| Closes the server decided | none |
| Problem lines in the server's log | 0 |
| Held after every socket closed | {"settled_s": 1.0, "connections": 0, "streams": 0, "hub_keys": 0, "tasks_over_baseline": 1, "fds_over_baseline": 6} |

## Reading the p99 comparison

For each 10-minute p99 window: the pooled p50 (if it moves with p99, suspect the machine), the spread of the 10-second intervals' p99, the load average, and the server's CPU in cores. The load average rose over the last 30 minutes: no. RSS change after warm-up: -37.7 MiB.

| Window | p50 ms | Interval p99 min / median / max ms | Load (1 min) | Server cores |
|---|---|---|---|---|
| first | 21.94 | 35.98 / 139.24 / 40296.4 | 17.46 | 0.388 |
| last | 28.06 | 18.77 / 163.0 / 33833.21 | 20.2 | 0.444 |

## Counts

| Measure | Value |
|---|---|
| Replaced sockets / resubscribes a second | 5.03 / 5.0 |
| Sockets opened / closed by the churn (aborted) | 19600 / 19600 (11700) |
| Dropped while subscribing | 3900 |
| Ticks created | 77829 |
| Deliveries received (timed) | 7713050 (7713050) |
| Deliveries in the first / last p99 window | 1020843 / 1239728 |
| Server RSS before / after | 170.1 / 72.8 MiB |
| Load average (1 min) min / median / max | 5.08 / 15.969999999999999 / 42.08 |

## Each series over the last 30 minutes

The least-squares slope, with the samples' mean. A series rises only if its slope is significant (the 95% interval lies above 0) and material: the rise over the window is more than the minimum detectable bar: the larger of the series' floor and 5% of its mean (20% for the latency series). The smallest rise this window could show is the larger of that bar and the rise its fit's 95% interval must clear.

| Series | Points | Mean | Slope a minute | Materiality bar | Smallest detectable rise | Flat |
|---|---|---|---|---|---|---|
| `rss_mib` | 178 | 111.29 | -0.1408 | 5.56 | 6.63 | yes |
| `connections` | 178 | 99.57 | -0.0077 | 4.98 | 4.98 | yes |
| `streams` | 178 | 99.27 | -0.0069 | 4.96 | 4.96 | yes |
| `ready` | 178 | 99.18 | 0.0008 | 4.96 | 4.96 | yes |
| `hub_keys` | 178 | 1.0 | 0.0 | 1.0 | 1.0 | yes |
| `hub_members` | 178 | 99.18 | 0.0008 | 4.96 | 4.96 | yes |
| `queue_depth` | 178 | 47.12 | 2.8995 | 5.0 | 62.98 | no |
| `pending_max` | 178 | 0.03 | 0.0006 | 5.0 | 5.0 | yes |
| `outbox_max` | 178 | 0.06 | -0.0 | 5.0 | 5.0 | yes |
| `tasks` | 178 | 901.88 | -0.0745 | 45.09 | 45.09 | yes |
| `fds` | 178 | 125.84 | -0.0093 | 6.29 | 6.29 | yes |
| `latency_p50_ms` | 178 | 2494.14 | 142.5569 | 498.83 | 3322.21 | no |
| `latency_p99_ms` | 178 | 3204.45 | 155.8375 | 640.89 | 3594.65 | no |

## Caveats

- One machine, shared: the client and the server share the CPU with each other and with the other work on it (the load average is in every sample and in the controls). The numbers compare only run to run on a quiet machine, and they are not a gate.
- Latency is end to end through the client's one event loop: from just before the request that creates a tick until a receiver has read its frame. A stall in the client counts, and a publish slot the client started late is not counted (the schedule itself is open loop). A p99 failure alone is not evidence against the server.
- macOS resident memory moves by tens of MiB from sample to sample under memory pressure. The RSS series can show a leak no smaller than its minimum detectable rise; tasks, file descriptors, connections and the Hub's entries are the exact counts to lean on.
- The memory broker, one Granian worker, SQLite: no Redis subscription, reconnect or cross-process fan-out was exercised. `hub_members` (connection-key entries in the Hub) stands in for broker subscriptions, over one channel; the queue depths are read once a sample, so a backlog shorter than the interval does not show.
- Churn replaces about 5% of the sockets a second, so a socket lives about 20 s: per-connection-age growth (state kept for as long as a connection lives) is not what this soak tests. The churn runs in lockstep, once a second, and the socket dropped while subscribing has no receiver: what the server sends it is unseen.
- The load average counts the soak's own server and client, so it is a weak control; a latency failure is only called inconclusive when the load rose and the server's own CPU did not. The first p99 window (5 to 15 minutes) and the last (55 to 65) can sit under different loads on a shared machine.
- The delivery ratio is approximate: each interval is weighed by the subscriptions held at its end, and a socket between its unsubscribe and subscribe misses the ticks in flight. Its value is quoted; under 99% is worth explaining even where it passes.
- The ticks table and SQLite's WAL grow by about 72,000 rows over the hour: a slow latency creep may be a real signal of the product, not noise. A matched server-log line is read by hand before it is called a defect.

## Charts

The warm-up is shaded, and the dashed line marks the start of the last 30 minutes.

### Server RSS (MiB)

![Server RSS](charts/rss.svg)

### Open connections (connections)

![Open connections](charts/connections.svg)

### Active subscriptions (subscriptions)

![Active subscriptions](charts/subscriptions.svg)

### Broker subscriptions (Hub entries)

![Broker subscriptions](charts/broker.svg)

### Delivery-queue depth (messages)

![Delivery-queue depth](charts/queues.svg)

### Delivery latency (ms)

![Delivery latency](charts/latency.svg)

### Server tasks and file descriptors (count)

![Server tasks and file descriptors](charts/tasks.svg)

### Machine load average (1-minute load, 10 CPUs)

![Machine load average](charts/load.svg)

### Server CPU (cores busy)

![Server CPU](charts/cpu.svg)

