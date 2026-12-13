# One-hour soak: what the failure is

The run in this folder **fails** the ticket's criteria (17tnw2bt8fk). The thresholds were frozen in the design note before the results were read.

Three series rise over the last 30 minutes:
- delivery-queue depth;
- p50 delivery latency;
- p99 delivery latency.

The p99 comparison passes, but only by accident: the first window holds a 60-second stall, so its p99 is 39.7 s against 26.2 s in the last window.

The verdict is `fail`, not `inconclusive`. A queue-depth rise is not a latency failure, so the load-confound rule does not apply. The verdict was rewritten with `--render` from code at commit `d3987b92`; the measurement itself ran on commit `8d198bc3`.

**This is not a leak.** It is a delivery backlog that builds and drains again. The backlog is consistent with contention on a shared machine: for CPU certainly, and possibly for memory or disk, which this run did not record and so cannot separate. The server's own CPU was low while work waited.

**The latency verdict could not be judged.** The machine's load was too high for the frozen latency criteria to say anything about Bast. This run is merged as it stands; the re-run on a quiet machine is ClickUp ticket 17tnw2bt9rg.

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

**The rises come from 15 stall episodes, 18.5 of the 65 minutes.** A stall here is a 10-second sample whose p50 delivery latency is over 200 ms; an episode is a run of consecutive stalled samples. (Counting a non-empty inbox as stalled too gives 20 episodes and 22 minutes.)
- In each, the server's delivery inbox (publications waiting to be fanned out) backs up and every subscriber's delivery waits behind it. p50 and p99 move together, which is a queue, not a tail.
- The two large episodes reached 806 publications and 62 s of latency (minutes 12 to 18), and 688 publications and 37 s (minutes 52 to 56).
- Every episode drained back to an empty inbox and to around 14 ms p50 and 58 ms p99, the medians of the calm intervals.
- The last episode was still building when the run ended (254 publications at minute 65). That end-of-run stall is what tips the queue-depth fit.

**The stalls appear to follow the machine's load.**
- The load average (1 minute, 10 CPUs) was 8.5 when the run started and 23.4 when it ended. It averaged 24.3 during the stalls and 14.9 outside them, and it peaked at 42.
- The share of stalled samples rises with the load: 0 of 53 under 10, 6 of 95 from 10 to 15, 15 of 74 from 15 to 20, 40 of 60 from 20 to 25 and 37 of 49 from 25 to 30 (post-warm-up samples).
- While the inbox was growing, the server got 0.33 cores on average. Its steady state is about 0.43 cores. With work waiting, a server that had the CPU would use more, not less. Low CPU with work waiting fits a process that is runnable but not scheduled; it fits a process blocked on I/O or page faults equally well (each tick re-reads the database through aiosqlite's thread hop). The run recorded no run-queue, disk or memory-pressure data, so these cannot be told apart.
- It caught up at about 1 core, up to about 5,100 deliveries a second against 2,000 offered, once the load eased. That is about 2.5× headroom on this machine for this workload.
- The work asked of the server did not change: the same 20 ticks a second to 100 subscriptions throughout.
- That the load came from other agent sessions on the machine is inferred from the load average; the run took no process snapshots.
- Not every stall is explained by the load. The 6 stalls at load 10.6 to 14.5 (minutes 44, 47 and 62) all fall in the second half, against none of 48 samples at that load in the first half. The sample is small and the 1-minute load lags, so this is not read as a trend, but a re-run must settle it.

**No creep is visible in the calm intervals** (post hoc, not part of the verdict). Taking only samples with an empty inbox and a p50 at or under 200 ms, so stalls are excluded by definition:
- median p50 13.6 ms in the first half and 14.0 ms in the second; median p99 57 ms and 59 ms;
- over the last 30 minutes (98 samples), p50 moves −0.08 ± 0.26 ms a minute and p99 −0.9 ± 2.1 ms a minute (slope ± one standard error);
- the server used 0.42 cores in both halves.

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
- **The frozen latency criteria could not be judged on this machine.** The p99 comparison is meaningless with a 60 s stall in the first window. No creep is visible in the calm intervals, but that view was chosen after the results were read and excludes the stalls by definition.
- **One product fact is real and worth knowing.**
  - When the delivery worker cannot keep up, publications queue in the bounded inbox. Every subscriber then receives every event late, up to a minute here, rather than some events being shed.
  - That is the documented behaviour (docs/features/graphql-subscriptions.md: "A process too far behind drops publications"). The inbox drops only past its bound of 10,000 publications, with a logged warning. It peaked at 806 here.
  - The bound is a count, not an age: at 20 ticks a second, 10,000 publications is up to about 500 s of stale delivery before anything is shed. Subscribers here saw up to 62 s.
  - It is documented behaviour, not a bug. The headroom matters, though: about 2.5× on this machine for this workload, and less with a network database, where each re-read costs more. A follow-up (not a bug) is to expose the inbox's depth and age as a metric with an alert.

## The re-run (17tnw2bt9rg)

Before the re-run, freeze two changes in the design note:
- count `queue_depth` and the inbox with the latency series for the inconclusive rule, since the backlog is the same symptom as the latency rise (this run stays `fail` under the rule it was judged by);
- mark the run invalid if the 1-minute load stays above 4 for more than a few minutes, and capture a per-minute snapshot of the top CPU consumers, memory pressure and disk I/O, so the attribution is evidence rather than inference.

A cheap experiment can discriminate beside it: a 5 to 10 minute soak with CPU hogs only, and another with disk or memory pressure only. Reproducing the backlog with CPU hogs alone confirms the CPU reading.

Then run the same command on a quiet machine, with the load average under 2 before the start.

```bash
python -m bench.ladder.soak_monitor --seconds 3900 --out bench/ladder/soak-1h
```

The summary's "Reading the p99 comparison" table and the load and server-CPU charts show whether the machine stayed quiet.
