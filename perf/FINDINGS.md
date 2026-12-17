# Dragonfly `ERR Out of memory`: findings

17 December 2026. Measured with this lab (see README.md) using production's
Dragonfly v2.0.2 and flags, and dim-platform's traffic. The run data is in
`perf/runs/`, which is not committed. "The fix" below is what shipped as
ledge 2.8.0.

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
  evicts because of RSS. Turning it back on doesn't reliably get Dragonfly
  out either: see [RSS eviction or no RSS check](#rss-eviction-or-no-rss-check-280).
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

The lower peak RSS with RSS eviction on is within run-to-run variation:
`accel-prod-deny120`, with RSS eviction off, peaked at 1.177×.

## RSS eviction or no RSS check (2.8.0)

The chart turns RSS eviction off because it deletes keys, including ones
already on disk, without reducing RSS. The lab found that too. But with it
off, nothing undoes the refusal of writes at 1.25× RSS. So I compared two ways
out, each with 2.8.0 for 45 minutes, forced into its worst case at 37 minutes
with `tools/force.py`:

- **RSS eviction on** (`prod-rss-evict`), then the refusal line lowered to 5%
  below RSS.
- **RSS check off** (`prod-no-rss-deny`: RSS eviction still off, plus
  `--rss_oom_deny_ratio=-1`), then the container limit lowered to 5% below
  RSS.

Before forcing, 20 to 37 minutes in:

|                         | production flags | RSS eviction on | RSS check off |
|-------------------------|------------------|-----------------|---------------|
| Mean used memory (MiB)  | 717              | 574             | 717           |
| Peak RSS (MiB)          | 794              | 743             | 793           |
| Keys evicted            | 372k             | 401k            | 375k          |
| Keys cached at 37 min   | 790k             | 764k            | 789k          |
| Dragonfly hit ratio     | 0.629            | 0.629           | 0.629         |

After forcing, 37 to 45 minutes in:

|                         | production flags | RSS eviction on            | RSS check off              |
|-------------------------|------------------|----------------------------|----------------------------|
| What happened           | (not forced)     | writes refused to the end  | OOM-killed, back in 0.9 s  |
| Writes refused          | 0                | 74,668                     | 0                          |
| Keys cached at the end  | 787k             | 665k                       | 239k                       |
| Dragonfly hit ratio     | 0.631            | 0.599                      | 0.611                      |
| 5xx in the whole run    | 0                | 0                          | 3 of 324k                  |

Runs: `accel-fix-prod`, `accel-280-rssevict`, `accel-280-nodeny`. The hit
ratio here is Dragonfly's (keyspace hits over lookups), because k6 only
reports one for the whole run. k6's whole-run hit ratios were 0.441, 0.435 and
0.442.

**RSS eviction on:**

- In v2.0.2 it aims to keep RSS under 90% of `maxmemory`, the same 10% budget
  as used-memory eviction, not under the refusal line. With 2.8.0, the RSS
  above that is mostly memory that isn't cache data, so it evicts cache data
  to make up for it. Used memory averaged 574 MiB instead of 717, and dipped
  to 457.
- That cost no hit ratio here, because cache mode evicts the coldest keys and
  dim-platform's long tail rarely comes back. Other traffic may differ.
- Forced over the line, it deleted 112 MiB of data (100k keys, 13% of the
  cache) and RSS didn't fall at all. Then it stopped, because it counts what
  it has deleted and waits for RSS to drop. Writes stayed refused to the end.
  The forced line was below its 90% target, but RSS sits at that target with
  RSS eviction on, so whatever pushes RSS over a line is memory it can't free.
- With 2.7.0, where bodies were in RAM and eviction freed real memory, it did
  get RSS under a line at 95% of `maxmemory`: it deleted 83 MiB and RSS fell
  46 MiB. Refusals stopped for about 80 seconds, then resumed as RSS crept
  back, 17k more before the run ended. (My first reading of that run said
  writes simply resumed.)

**RSS check off:**

- Before forcing, it behaved exactly like production's flags. RSS peaked at
  0.99× `maxmemory`, though container memory reached 1,017 MiB of its
  1,200 MiB limit (see [RSS creep](#rss-creep-280)).
- Forced, the kernel killed Dragonfly, and it restarted and answered within
  0.9 s, with an empty cache. In a smaller test the kill took 27 s.
- While it was down, 59 requests fell back to the origin through the
  production handler's fallback, and 3 were 5xx.
- The cache refilled to 239k keys in 8 minutes. The hit ratio over those
  8 minutes was 0.611, against 0.631 without the kill.
- In Kubernetes a restart takes longer than in Docker, and repeated kills back
  off (CrashLoopBackOff). Craft's cache, if it shares this Dragonfly, is
  emptied too.

## RSS creep (2.8.0)

In every 2.8.0 run without RSS eviction, RSS minus used memory grew by 1.4 to
2.5 MiB a minute once RAM was full. At 800MB the gap went from 25 to 110 MiB
over 40 minutes.

The defragmenter never ran in those runs; its counters stayed at 0. v2.0.2
starts it only when both of these hold:

- RSS is over 70% of `maxmemory`.
- Its once-a-minute scan finds the allocator's waste above 20% of committed
  memory. With 720 MiB used, that takes about 180 MiB of waste, so RSS of
  roughly 1.15× `maxmemory`.

So it is a backstop, not something that runs continuously.

To see what the gap is made of, `accel-280-alloc` ran 2.8.0 with
`prod-no-rss-deny` at 800MB for 60 minutes, with `tools/allocstats.py`
recording the allocator's own figures every minute. At the end of the load,
RSS was 869 MiB against 719 MiB used. The 150 MiB gap:

| Part                                                         | MiB | How it behaved |
|--------------------------------------------------------------|-----|----------------|
| Allocator waste: free space in pages still in use             | 54  | Grew about 0.9 MiB a minute once RAM was full, mostly in pages of 20–60 KB blocks (bodies held in RAM). Fell to 16 MiB by itself once traffic stopped. |
| Arena memory the allocator doesn't count as in use            | ~70 | About 15 MiB for most of the run, then up 55 MiB in the last 10 minutes. With no traffic at all, it moved between about 70 and 110 MiB. `MEMORY DECOMMIT` doesn't release it. |
| Fixed: binary, libraries, stacks, the allocator's backing heap | ~25 | Constant. |

- **The defragmenter wouldn't help here.** Waste peaked at 7% of the heap,
  far below its 20% trigger. A forced pass over all 834k keys on the idle
  stack moved nothing.
- **The arena part is transparent huge pages (THP).** It matches
  [dragonflydb/dragonfly#8951](https://github.com/dragonflydb/dragonfly/issues/8951):
  - Dragonfly sets mimalloc's `purge_delay` to 0 (v2.0.2 does too). So freed
    memory goes back to the kernel at once, in 64 KiB pieces.
  - Inside a 2 MiB huge page, that leaves the page partly unmapped. The kernel
    splits it only later, so the freed pieces stay charged to the container
    but drop out of RSS.
  - khugepaged, with `max_ptes_none` at 511 (the default), can then merge a
    mostly freed 2 MiB region back into a full huge page. That puts the freed
    memory back into RSS for good. This is the arena part in the table.
  - In the lab, 400 to 520 MiB of the arena was in huge pages. RSS rose and
    fell by up to 80 MiB with no traffic, while the allocator's figures
    stayed the same.
- **Container memory runs well above RSS.**
  - In `accel-280-alloc`, container memory was about 350 MiB above
    Dragonfly's RSS for most of the run: 1,163 MiB, 97% of the 1,200 MiB
    limit, while RSS showed 809 MiB.
  - Near the limit the kernel reclaimed most of it: container memory fell to
    899 MiB. RSS rose by 60 MiB at the same time, as part of it was merged
    back.
  - `accel-280-nodeny` showed the same, 224 MiB above RSS.
  - `accel-fix-prod`, which ran next to three other stacks, stayed within
    16 MiB of RSS. Memory pressure across the whole Docker VM probably kept
    the kernel reclaiming.
- **Production's nodes have THP set to `always`,** like the lab's Docker VM.
  - Memory that has dropped out of RSS is invisible to `rss_oom_deny_ratio`
    and to RSS eviction, but it counts against the pod limit.
  - What khugepaged merges back raises RSS permanently, towards the 1.25×
    refusal line.
- **v2.0.2 has no setting to turn THP off for itself.**
  - Its mimalloc (2.2.4) has no `allow_thp` option. With
    `MIMALLOC_ALLOW_THP=0` or `MIMALLOC_ALLOW_LARGE_OS_PAGES=0`, the process
    still shows `THP_enabled: 1`.
  - Dragonfly 2.2.0 and later turn THP off for their own process by default
    ([#8953](https://github.com/dragonflydb/dragonfly/pull/8953)). 2.0.9
    doesn't include that, and versions after 2.0.2 aren't an option for
    licensing reasons.
  - `dragonfly/thp-off.pl` makes the same call (`prctl(PR_SET_THP_DISABLE)`)
    with the perl that is already in the v2.0.2 image, and then runs the
    entrypoint. The setting carries through the entrypoint's `setpriv`, and
    the Dragonfly process shows `THP_enabled: 0`. The lab runs it with
    `DF_THP=off`.

### With THP off

`accel-280-thpoff` repeated `accel-280-alloc` with `DF_THP=off`: 2.8.0,
`prod-no-rss-deny`, 800MB, 60 minutes, the same traffic.

| | THP on | THP off |
|---|---|---|
| Container memory, peak | 1,167 MiB | 791 MiB |
| Container memory minus RSS, most | 362 MiB | 0 |
| RSS at end of load | 869 MiB (1.09×) | 791 MiB (0.99×) |
| Arena memory not counted as in use, at end | 91 MiB | 17 MiB |
| Allocator waste, at end | 53 MiB | 48 MiB |
| Dragonfly CPU (user + sys) | 410 s | 420 s |
| Hit ratio | 0.441 | 0.441 |
| Latency p50 / p95 | 48.9 / 80.8 ms | 48.8 / 80.8 ms |
| 5xx | 0 | 0 |

- **Container memory tracks RSS.** It stayed within 6 MiB below RSS for the
  whole run. The 350 MiB of memory hidden from RSS is gone.
- **The arena part is gone.** It stayed at 14 to 17 MiB from start to end,
  against 21 to 91 MiB with THP on.
- **What's left of the creep is allocator waste,** the same as with THP on.
  It went from 15 MiB at 25 minutes to 48 MiB at 60, and was slowing: from
  about 2.4 MiB a minute to 0.6. A forced defragmentation after the load
  moved 1,382 objects and cut it to 16 MiB, and RSS fell from 790 to
  757 MiB.
- **The defragmenter now comes before the refusal line.** Its trigger, waste
  above 20% of committed memory, is at about 1.15× `maxmemory`. With nothing
  else hidden in RSS, that's below the 1.25× default refusal line.
  - With THP on, memory merged back by khugepaged adds to RSS without
    counting as waste. So RSS can reach the line without the defragmenter
    starting.
  - The run didn't get near either: waste was 6% of committed.
- **Cost:** 2% more CPU (6% more user time). The lab's latency is set by
  nginx, ledge and the origin, so it can't show Dragonfly's own speed. #8951
  measured reads about 25% slower on a freshly loaded heap that was all huge
  pages, and 2 to 6% slower after churn, which is how a cache runs.

## Fixes

1. **Config: stop Dragonfly refusing writes because of RSS.** Add
   `--rss_oom_deny_ratio=-1` and keep `--enable_heartbeat_rss_eviction=false`.
   - The container limit then is the only cap on RSS, as the chart's comment
     already assumes. If RSS reaches it, the pod is OOM-killed and comes back
     with an empty cache, instead of refusing writes until someone restarts
     it.
   - I first recommended turning RSS eviction back on instead. It holds RSS at
     0.9× `maxmemory` by evicting cache data, and it couldn't get RSS back
     under a refusal line made of memory that isn't cache data. See
     [RSS eviction or no RSS check](#rss-eviction-or-no-rss-check-280).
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
3. **Sizing, after (2): let RAM fill before the tier file.** RAM now holds
   the cache keys, about 4 KB per URL. Disk holds the bodies, about 37 KB per
   URL in the tier file. A tier file of about 9× `maxmemory` fills after RAM.
   This is about using RAM well, not stability.
   - Eviction only runs once RAM is full. If the tier file fills first,
     nothing frees disk in the meantime, so every body written until RAM
     fills stays in RAM. In the fix run with 800MB and 3 GB, the disk filled
     about 18 minutes in and RAM about 25 minutes in. Bodies in RAM rose from
     about 50 to 462 MiB in between.
   - Once RAM was full, eviction freed disk as fast as new bodies needed it,
     with about 16k bodies written to disk and 16k deleted from it every
     5 minutes. So new bodies went to disk again.
   - The stranded bodies leave only as they happen to be evicted, because
     eviction doesn't look at where a value lives. They went from 462 to
     400 MiB over the next 35 minutes. That RAM could have held the keys of
     about 100k URLs instead of about 11k bodies.
   - It didn't run away: RSS rose only from 0.96× to 1.03× `maxmemory` over
     the same 35 minutes, and the hit ratio matched the 300MB run's.
   - For `--maxmemory=800MB`, that means `--tiered_max_file_size=7GB` or more.
   - Or keep 3 GB of disk and lower `maxmemory` to about 300MB. Its tier file
     never filled (peak 89%), and it gave the same hit ratio as 800MB, with
     98% of bodies on disk.
4. **Keep the pod's memory limit at 1.5× `maxmemory` or more.** With (1),
   it is the only cap on RSS.
   - In the 2.7.0 run, the container peaked at 1194 MiB, 99.5% of its
     1200 MiB limit.
   - With 2.8.0 and (1), container memory reached 1,163 MiB (97% of the
     limit) while RSS was about 800 MiB. The gap is THP: see
     [RSS creep](#rss-creep-280). The kernel reclaimed most of it near the
     limit.
   - With (5) as well, container memory peaked at 791 MiB, equal to RSS.
5. **Turn THP off for Dragonfly.** In the lab this removed about 350 MiB of
   memory hidden from RSS and the creep that came from it, for 2% more CPU.
   See [With THP off](#with-thp-off). On v2.0.2, either:
   - Start Dragonfly through a wrapper like `dragonfly/thp-off.pl`, which
     only affects the Dragonfly pod. craft-helm-chart's
     `templates/dragonflydb.yaml` does this with the same script inline, in
     front of the image's entrypoint (`dragonfly.disableTransparentHugePages`,
     on by default). There it only warns if the call fails, so Dragonfly still
     starts.
   - Or set THP to `madvise` on the nodes that run Dragonfly. v2.0.2's arena
     doesn't ask for huge pages, so it then gets none. This affects every pod
     on those nodes; `madvise` is the default on many distributions.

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
- **RSS creeps while the cache is full.** See
  [RSS creep (2.8.0)](#rss-creep-280).

## Reproducing

```bash
# 2.7.0 with production flags, side by side with the fix
perf/run.sh accelerated CACHE_TTL=36000 INCLUDE_GET=1 \
    LEDGE_LIB=/path/to/ledge-2.7.0/lib DURATION=45m &
perf/run.sh accelerated CACHE_TTL=36000 INCLUDE_GET=1 SLOT=1 DURATION=45m

# Organic refusals within minutes (2.7.0), or a pass (the fix)
perf/run.sh regression LEDGE_LIB=/path/to/ledge-2.7.0/lib
perf/run.sh regression

# 2.8.0: RSS eviction on, forced over the refusal line at 37 minutes...
perf/run.sh accelerated CACHE_TTL=36000 INCLUDE_GET=1 SLOT=1 DURATION=45m \
    DF_FLAGS=prod-rss-evict RUN_ID=accel-280-rssevict &
python3 perf/tools/force.py deny-ratio --run perf/runs/accel-280-rssevict \
    --slot 1 --at 2250 &
# ...and RSS check off, OOM-killed at 37 minutes
perf/run.sh accelerated CACHE_TTL=36000 INCLUDE_GET=1 SLOT=2 DURATION=45m \
    DF_FLAGS=prod-no-rss-deny RUN_ID=accel-280-nodeny &
python3 perf/tools/force.py oom-kill --run perf/runs/accel-280-nodeny \
    --slot 2 --at 2250

# 2.8.0 with the allocator's figures every minute, THP on (the host's
# setting) and then THP off for Dragonfly
python3 perf/tools/allocstats.py --run perf/runs/accel-280-alloc --slot 1 &
perf/run.sh accelerated CACHE_TTL=36000 INCLUDE_GET=1 SLOT=1 DURATION=60m \
    DF_FLAGS=prod-no-rss-deny RUN_ID=accel-280-alloc
python3 perf/tools/allocstats.py --run perf/runs/accel-280-alloc --slot 1 --final
# ...then the same with DF_THP=off and RUN_ID=accel-280-thpoff
```
