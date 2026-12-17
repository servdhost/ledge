# Dragonfly `ERR Out of memory`: findings

17 December 2026. Measured with this lab (see README.md) using production's
Dragonfly v2.0.2 and flags, and dim-platform's traffic. The run data is in
`perf/runs/`, which is not committed.

## What happens

Dragonfly refuses every write (SET, APPEND, HSET, ...) with `ERR Out of memory`
when either of these is true:

- `used_memory` > `maxmemory`
- RSS > `maxmemory` × `rss_oom_deny_ratio` (default 1.25, so 1000 MiB for
  `--maxmemory=800MB`)

`cache_mode` doesn't bypass this check. It only evicts keys to hold
`used_memory` at about 90% of `maxmemory`. So in production the RSS check is
the one that fires: eviction pins used memory at 90%, while RSS creeps up as
the allocator fragments.

Once RSS is over the line, production's flags leave Dragonfly stuck:

- Every write is refused, so nothing new is inserted. Eviction runs only on
  inserts and when used memory is over its 90% target, so it stops.
- `--enable_heartbeat_rss_eviction=false` turns off the one mechanism that
  would evict because of RSS.
- Defragmentation only starts once the allocator's own waste passes 20%,
  which the memory outside the allocator doesn't count towards.

So RSS stays over the line, and writes stay refused until a restart. In the
lab it stayed stuck for the remaining 11 minutes of the run: 576k writes
refused, with RSS drifting down only 30 MiB as keys expired.

## Why RSS gets there

Since ledge 2.6.0, each cached body is one Redis string, built by APPENDing
chunks inside a MULTI. Dragonfly v2.0.2 moves a string to disk when it is
written with SET, but never when it is built with APPEND. Tested directly:
2,000 of 2,000 26 KB values written with SET went to disk, and 0 of 2,000
built with APPEND. A slow background scan moves only a few later.

Bodies therefore stay in RAM:

- With production's flags, only 5% of body bytes were on disk. 800 MiB of RAM
  held about 8,000 URLs.
- RAM filled within minutes, so eviction ran constantly. Every new body was a
  chain of growing reallocations (8, 16, then 26 KB), which is the churn that
  fragments the allocator.
- RSS climbed in a sawtooth. It reached 1.236× `maxmemory` before defrag
  freed 164 MiB, just 11 MiB short of the line, then climbed again.

The lab at production's size missed the line by 1%. The regression scenario
crosses it: with `maxmemory=256MB`, memory outside the allocator is a larger
share of RSS. Ledge 2.7.0 crossed the line after 165 seconds and stayed there
for the rest of the 15-minute run. It refused 1.1 million writes and defrag
never ran. On the same scenario the fix peaked at 1.08× `maxmemory` and
refused nothing. Production probably has more memory
outside the allocator than the lab (connections from five nginx pods and from
Craft, amd64 builds) and burstier traffic, so every couple of days a peak
crosses the line and sticks.

## Results

The `accelerated` scenario: dim-platform's traffic mix at about 50× its rate,
five nginx replicas, production's Dragonfly flags and container limit,
TTL 36000 s.

|                              | 2.7.0  | 2.7.0, RSS eviction on | fix    | fix, `maxmemory=300MB` |
|------------------------------|--------|------------------------|--------|------------------------|
| Peak RSS / `maxmemory`       | 1.236  | 1.170                  | 1.037  | 1.121                  |
| Peak container memory (MiB)  | 1194   | 950                    | 838    | 337                    |
| Keys cached at the end       | 67k    | 63k                    | 834k   | 601k                   |
| RAM per key (bytes)          | 11,089 | 10,768                 | 905    | 471                    |
| Body bytes on disk           | 5%     | 6%                     | 86%    | 98%                    |
| Hit ratio                    | ~0.26  | 0.28                   | 0.44   | 0.44                   |
| p95 latency (ms)             | ~82    | 82                     | 81     | 81                     |
| nginx peak worker RSS (MiB)  | 23     | 25                     | 25     | 25                     |

Runs: `accel-prod-1` (stopped at 43 minutes; its k6 summary is missing, so
its hit ratio and latency come from `accel-prod-deny120`, the same setup),
`accel-prod-rssevict`, `accel-fix-prod`, `accel-fix-ram300`. No run refused
writes on its own. The refusals in `accel-prod-deny120` and
`accel-prod-rssevict` were triggered on purpose, by lowering
`rss_oom_deny_ratio` at runtime, to see how each setup recovers.

## Fixes

1. **Config, now: turn RSS eviction back on.** Drop
   `--enable_heartbeat_rss_eviction=false`; `true` is Dragonfly's default.
   - It lowered peak RSS from 1.236× to 1.170×.
   - When I forced RSS over the line, Dragonfly evicted about 12k keys and
     writes resumed within about 60 seconds. With the flag off, it stayed
     stuck.
2. **ledge: write each body with one SET once it has arrived** (this change,
   in `lib/ledge/storage/redis.lua`).
   - Bodies go straight to disk, so the same RAM holds about 12× the keys.
     The hit ratio rose from 0.28 to 0.44, and peak RSS stayed at 1.04×
     `maxmemory`.
   - The cost: nginx holds each body until it is complete, up to `max_size`.
     Peak worker RSS went from 23 to 25 MiB, and the Lua heap from 7 to 9 MiB.
   - Nothing is queued in Dragonfly while a body streams, and each body is one
     round trip rather than one per chunk.
   - Every reply in an EXEC result is now checked, in the writer and in the
     handler's `save_to_cache`. Dragonfly can refuse one command inside a
     transaction while EXEC itself succeeds. Before, that left a truncated or
     half-written entity counted as a success.
   - Bodies already cached by 2.6/2.7 stay readable; no migration is needed.
3. **Sizing, after (2).** RAM now holds the cache keys, about 4 KB per URL.
   Disk holds the bodies, about 37 KB per URL in the tier file. Make the tier
   file at least 9× `maxmemory`, so that RAM fills first rather than disk.
   - When the tier file fills, Dragonfly cancels new stashes, and new bodies
     stay in RAM. The old churn returns: in the fix run with 3 GB, 400 MiB of
     bodies ended up stuck in RAM.
   - For `--maxmemory=800MB`, that means `--tiered_max_file_size=7GB` or more.
   - Or keep 3 GB of disk and lower `maxmemory` to about 300MB. That gave the
     same hit ratio as 800MB, with 98% of bodies on disk.
4. **Keep the pod's memory limit at 1.5× `maxmemory` or more.** In the 2.7.0
   run, the container peaked at 1194 MiB, 99.5% of its 1200 MiB limit.

## Other things the lab showed

- **Craft shares this Dragonfly.** `Redis error: ERR Out of memory` is how
  Yii's Redis client reports errors. With the chart's
  `craftCacheUseDragonfly`, Craft's own cache uses this Dragonfly, so Craft's
  writes fail too while it is stuck. ledge itself kept serving: it stops
  caching, and only 1 of 225k requests in the 2.7.0 regression run was a
  5xx. The lab has no PHP, so the Craft part is untested.
- **Job data gets evicted.** ledge's job queue lives in the same database, so
  cache mode evicts it. That produces `could not load job` errors (over 1,000
  per run) and lost revalidations.
- **Metadata per URL is large.** ledge keeps about 3 KB of metadata per URL
  in eight keys, and the long key names alone take about 870 bytes. Merging
  them would fit roughly twice the URLs in the same RAM.
- **HEAD responses carry a body.** The production handler turns HEAD into
  GET, so nginx sends a body with HEAD responses.

## Reproducing

```bash
# 2.7.0 with production flags, side by side with the fix
perf/run.sh accelerated CACHE_TTL=36000 INCLUDE_GET=1 \
    LEDGE_LIB=/path/to/ledge-2.7.0/lib DURATION=45m &
perf/run.sh accelerated CACHE_TTL=36000 INCLUDE_GET=1 SLOT=1 DURATION=45m

# Organic refusals within minutes (2.7.0), or a pass (the fix)
perf/run.sh regression LEDGE_LIB=/path/to/ledge-2.7.0/lib
perf/run.sh regression

# Force refusals, to test recovery
redis-cli -p 16379 CONFIG SET rss_oom_deny_ratio 0.95
```
