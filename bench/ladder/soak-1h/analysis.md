# One-hour soak: what the failure is

The run in this folder **fails** the ticket's criteria (17tnw2bt8fk). The thresholds were frozen in the design note before the results were read.

Three series rise over the last 30 minutes:
- delivery-queue depth;
- p50 delivery latency;
- p99 delivery latency.

The p99 comparison passes, but only by accident: the first window holds a 60-second stall, so its p99 is 39.7 s against 26.2 s in the last window.

The verdict is `fail`, not `inconclusive`. A queue-depth rise is not a latency failure, so the load-confound rule does not apply. The verdict was rewritten with `--render` from code at commit `d3987b92`; the measurement itself ran on commit `8d198bc3`.

**This is not a leak.** It is a delivery backlog that builds while the server is starved of CPU, and drains when the CPU comes back.

## The evidence

**Every exact count stays flat.** Over the samples after warm-up:

| Count | Range |
|---|---|
| Connections, subscriptions, ready subscriptions, Hub entries | 95 to 101 (the churn) |
| Hub channels | 1 |
| Asyncio tasks | 864 to 923 |
| File descriptors | 121 to 132 |
| Fullest subscription queue, fullest send queue | 0 or 1 |

- None of these rises over the last 30 minutes.
- After the last socket closed, the server held no connection, subscription or Hub key, 1 task and 6 descriptors over its counts before the first socket. Both are within the slack.
- RSS fell over the hour: 170 MiB before the first socket, 73 MiB after the last close. The 10-minute means were 120, 122, 131, 112, 110 and 113 MiB, and the last-30-minute slope is −0.14 MiB a minute.
- The smallest RSS rise this run could have detected is 6.6 MiB over 30 minutes.

**Nothing went wrong at any point:**
- no error frames;
- no unexpected closes;
- no failed or 503 publishes, with 19.96 of 20 a second achieved;
- no client errors;
- no closes decided by the server;
- no problem lines in the server's log. It holds Granian's start and stop lines, and 92 `[INFO]` lines about writing to or closing a socket the client had already gone from: 78 "Failed to close websocket … Broken pipe" and 14 "Attempted to write to a closed websocket". These come from the 11,700 sockets the churn aborted without a close frame.

99.6% of the expected deliveries arrived after warm-up. None arrived later than 120 s.

**The rises come from 15 stall episodes, about 21 of the 65 minutes.**
- In each, the server's delivery inbox (publications waiting to be fanned out) backs up and every subscriber's delivery waits behind it. p50 and p99 move together, which is a queue, not a tail.
- The two large episodes reached 806 publications and 62 s of latency (minutes 12 to 18), and 688 publications and 37 s (minutes 52 to 56).
- Every episode drained back to an empty inbox and to around 14 ms p50 and 63 ms p99, the medians of the calm intervals.
- The last episode was still building when the run ended (254 publications at minute 65). That end-of-run stall is what tips the queue-depth fit.

**The stalls follow the machine's load, not the server's work.**
- The load average (1 minute, 10 CPUs) was 8.5 when the run started and 23.4 when it ended. It averaged 24.5 during the stalls and 14.4 outside them, and it peaked at 42.
- Of the 178 samples taken with the load under 15, 6 were in a stall.
- While the inbox was growing, the server got 0.33 cores on average. Its steady state is about 0.43 cores. With work waiting, a server that is not starved would use more CPU, not less. It caught up at about 1 core once the load eased.
- The work asked of the server did not change: the same 20 ticks a second to 100 subscriptions throughout.
- Other agent sessions were running benchmarks and test suites on the same machine for the whole hour.

## What it does and does not show

- **No leak was found** in any of these:
  - connections;
  - subscriptions;
  - Hub entries;
  - tasks;
  - file descriptors;
  - per-subscription or per-connection queues;
  - memory, down to about 6.6 MiB per 30 minutes.

  So no bug is filed for one.
- **The latency criteria could not be judged on this machine.** A delivery backlog under CPU starvation says nothing about how the server's latency changes over an hour. The p99 comparison is meaningless with a 60 s stall in the first window.
- **One product fact is real and worth knowing.**
  - When the delivery worker cannot keep up, publications queue in the bounded inbox. Every subscriber then receives every event late, up to a minute here, rather than some events being shed.
  - That is the documented behaviour (docs/features/graphql-subscriptions.md: "A process too far behind drops publications"). The inbox drops only past its bound of 10,000 publications, with a logged warning. It peaked at 806 here.
  - It is the cost of one worker sharing a starved CPU, not a defect.

## To settle the ticket

Run the same command on a quiet machine: nothing else running, with the load average under 2 before the start.

```bash
python -m bench.ladder.soak_monitor --seconds 3900 --out bench/ladder/soak-1h
```

The summary's "Reading the p99 comparison" table and the load and server-CPU charts show whether the machine stayed quiet.
