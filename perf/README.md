# Ledge memory / load lab

A local copy of one production Servd project's static cache: OpenResty + ledge,
DragonflyDB with tiered storage, and a synthetic origin. Under it, k6 replays
traffic shaped on dim-platform's production logs, while a monitor records
nginx memory, Dragonfly memory and Dragonfly disk use.

Use it to:

1. reproduce Dragonfly's `ERR Out of memory`, and try fixes for it
2. measure the effect of nginx, ledge or Dragonfly changes on memory and disk
3. catch memory regressions before a ledge release (`regression` scenario)

What it found about the production errors, and the fixes: see
[FINDINGS.md](FINDINGS.md).

```
            k6 (traffic.js)
                 │  Host: www.dutchitchannel.nl …
                 ▼
 ┌──────── nginx ×N (one worker each, like a production pod) ───────┐
 │  :8080  ledge @php handler (perf_handler.lua = production config)│
 │  :8081  gzip proxy ──────────────► origin:9000 (synthetic Craft)  │
 │  :9145  LuaJIT heap stats                                         │
 └───────────────┬──────────────────────────────────────────────────┘
                 ▼
     dragonfly (production flags, tiered store on a volume)
```

Ledge comes from this checkout: `lib/` is mounted into the nginx containers,
so edits are picked up on the next run.

## Requirements

- Docker Desktop (or another Docker engine) with about 4 GB of memory and 5 GB
  of disk free inside its VM
- Python 3 (standard library only)

## Running

```bash
perf/run.sh smoke                 # 2 minutes: checks everything works
perf/run.sh accelerated           # production config, ~50x production rate, 2 hours
perf/run.sh regression            # 15 minutes, checked against limits
```

Each run starts from an empty Dragonfly and tiered store. Results go to
`perf/runs/<run id>/`:

| File | What |
|---|---|
| `report.html` | Charts and a summary. Open it in a browser. |
| `summary.json` | Peaks, finals and error counts, used by `tools/check.py` |
| `samples.jsonl` | One sample per interval: full Dragonfly `INFO ALL`, cgroup memory, tiered store size, per-replica nginx RSS and Lua heap, restarts, error counts |
| `monitor.log` | The live one-line-per-sample view printed during the run |
| `k6.log`, `k6-summary.json` | Traffic results: rate, hit ratio, latency |
| `meta.json` | Every setting the run used, Dragonfly flags and git commit |
| `error-messages.json` | nginx error log lines, grouped |

Override any scenario setting on the command line:

```bash
perf/run.sh accelerated DURATION=30m RPS=200
perf/run.sh accelerated DF_FLAGS=candidate          # perf/dragonfly/candidate.flags
perf/run.sh accelerated DF_EXTRA_FLAGS="--rss_oom_deny_ratio=1.5"
perf/run.sh accelerated DF_VERSION=v2.1.0
perf/run.sh accelerated LEDGE_LIB=../other-checkout/lib  # run another ledge version
```

To compare two variants under the same conditions, run them side by side in
separate slots. Each slot has its own stack, volumes and ports:

```bash
perf/run.sh accelerated &                              # slot 0: this checkout
perf/run.sh accelerated SLOT=1 DF_FLAGS=prod-rss-evict  # slot 1: a flag change
```

To end a run early but still get its full report, interrupt the load
generator (slot N's is `ledgeperf<N>-k6`):

```bash
docker kill -s INT ledgeperf-k6
```

To see how a setup recovers from its worst case, have `tools/force.py` push
it there at a set point in the run (same `SLOT` as the run):

```bash
perf/run.sh accelerated SLOT=1 RUN_ID=my-run &
python3 perf/tools/force.py deny-ratio --run perf/runs/my-run --slot 1 --at 2250
```

- `deny-ratio` lowers `rss_oom_deny_ratio` to put the refusal line 5% below
  Dragonfly's current RSS, so writes are refused, as when RSS crosses 1.25×
  `maxmemory`.
- `oom-kill` lowers the container's memory limit to 5% below Dragonfly's RSS,
  so the kernel kills it, as when RSS reaches the pod's limit. Once it has
  restarted, the original limit is put back.

It logs what it did to `<run>/forced.log`. Without `--at` it acts at once.

To see what RSS is made of, record Dragonfly's allocator figures next to a
run. These are the data heap's live bytes and waste, the backing heap, and
the rest. Then, on the idle stack, force a full defrag pass and a decommit:

```bash
perf/run.sh accelerated SLOT=1 RUN_ID=my-run &
python3 perf/tools/allocstats.py --run perf/runs/my-run --slot 1
python3 perf/tools/allocstats.py --run perf/runs/my-run --slot 1 --final   # after the run
```

The samples go to `<run>/allocator.jsonl`, and the final steps to
`<run>/allocator-final.json`.

Compare finished runs side by side:

```bash
python3 perf/tools/compare.py <run id> <run id> ...
```

The stack stays up after a run so you can inspect it:

```bash
redis-cli -p 16379 info memory                      # Dragonfly (any Redis client)
curl -H 'Host: www.dutchitchannel.nl' localhost:18080/   # nginx replica 1 (18081… for others)
docker compose -f perf/docker-compose.yml down -v   # remove it all
```

## Settings

Scenario files in `perf/scenarios/` set these. Defaults are production's.

| Variable | Default | Meaning |
|---|---|---|
| `SLOT` | `0` | Stack to use; each slot runs independently (Dragonfly on port 16379+N, nginx on 18080+10N and up) |
| `LEDGE_LIB` | `../lib` | ledge `lib/` directory to mount into nginx |
| `DF_VERSION` | `v2.0.2` | Dragonfly image tag |
| `DF_FLAGS` | `prod` | Flag set: `perf/dragonfly/<name>.flags` |
| `DF_EXTRA_FLAGS` | | Extra flags, applied after the flag set |
| `DF_THP` | `on` | `off` runs Dragonfly through `dragonfly/thp-off.pl`, turning transparent huge pages off for its process |
| `DF_MEM_LIMIT` | `1200m` | Dragonfly container memory limit (no swap); going over it gets the container OOM-killed and restarted |
| `NGINX_REPLICAS` | `1` | nginx containers, each with one worker (production runs several pods against one Dragonfly) |
| `CACHE_TTL` | `origin` | `staticCache.ttl`: `origin` (use the origin's Cache-Control, as dim-platform does), or seconds to override it with |
| `INCLUDE_GET` | `0` | `staticCache.includeGet`: put query strings in the cache key |
| `KEEP_CACHE_FOR` | `2419200` | ledge `keep_cache_for` |
| `MAX_SIZE` | `5242880` | ledge storage `max_size` |
| `BUFFER_SIZE` | `65536` | ledge `buffer_size` |
| `ESI_ENABLED` | `0` | `enableEsi` |
| `STATIC_BACKUP` | `0` | `staticBackup` (copies every origin response into Dragonfly) |
| `RPS` | `100` | Requests per second |
| `DURATION` | `10m` | Load duration |
| `SEED` | `1` | Seed for the URL sequence: same seed, same requests |
| `TAIL_SHARE` | `0.55` | Share of requests to long-tail URLs (almost all misses) |
| `TAIL_SPACE` | `770000` | Number of distinct long-tail article ids |
| `GZIP_SHARE` | `0.85` | Share of requests sending `Accept-Encoding: gzip` |
| `PURGE_SHARE` | `0.002` | Share of requests that are PURGEs of hot URLs |
| `ORIGIN_DELAY_MS`, `ORIGIN_JITTER_MS` | `40`, `40` | Origin response time: delay plus up to jitter |
| `ORIGIN_LARGE_SHARE`, `ORIGIN_LARGE_MAX` | `0`, `4000000` | Share of URLs that return a large page, up to this size |
| `SAMPLE_INTERVAL` | `5` | Seconds between monitor samples |

## How the traffic was modelled

From dim-platform's live logs and Servd metrics (December 2026):

- dim-platform's static cache settings: TTL from the origin (Craft sends
  `s-maxage=300` for listing pages and `86400` for articles, both with
  `stale-while-revalidate=86400`), query strings not in the cache key, errors
  cached for 120 s.
- About 2.4 requests a second reach ledge, across 5 nginx pods sharing one
  Dragonfly. Static assets are served by nginx and never reach ledge.
- 45% are hits. 59% of requests went to a URL seen only once in the sample:
  crawlers (Bing, Exa, Applebot and others) walking an archive of ~770,000
  articles. With `keep_cache_for` at 28 days, nothing expires, so the cache
  only grows and Dragonfly is always evicting once full.
- Bodies served by ledge are mostly gzipped: median 26 KB, p95 46 KB, p99
  79 KB, max 93 KB. The origin reproduces that distribution (`SIZE_CDF` in
  `origin/lua/origin.lua`) with pages that compress about 4.2x, like HTML.
- Each cached URL costs about 2 KB of RAM in small keys that can never be
  tiered (`main`, `headers`, `entities`, `reval_params`, `reval_req_headers`,
  `repset` and `body_esi`), plus the body, which can.

`accelerated` runs 120 requests a second, ~50 times production's rate of new
cache entries, so an hour is about two days of production cache growth. The
origin answers in 40–80 ms instead of PHP's ~2 s, so the number of requests
in flight stays close to production's.

## Fidelity notes

- The handler (`nginx/lua/perf_handler.lua`) and nginx config mirror
  `craft-helm-chart/templates/configmap-nginx.yaml`. PHP-FPM is replaced by an
  HTTP origin behind the same 8081 gzip server.
- Docker's default seccomp profile blocks io_uring, which tiered storage needs,
  so the Dragonfly container runs with `seccomp=unconfined`.
- On an Apple Silicon Mac this runs arm64 builds; production is amd64. The
  allocator behaves the same way, but absolute numbers can differ slightly.
- The Dragonfly container limit (1200m) assumes the chart's default ratio of
  limit to maxmemory (450Mi for 300MB). Set `DF_MEM_LIMIT` to the real pod
  limit if it differs.
- `lua-resty-redis-connector` sends `DISCARD` before pooling each connection,
  so Dragonfly's error stats show many `DISCARD without MULTI`. They are
  harmless.

## Regression checks

`perf/run.sh regression` runs a fixed 15-minute workload at 250 req/s
against Dragonfly with production's flags but `maxmemory=256MB`, so the cache
fills after about 6 minutes and then evicts and churns. The result is
checked against `perf/scenarios/regression.limits.json`, and the script exits
non-zero on any failure.

The checks cover:

- refused writes, restarts and 5xx responses (all must be zero)
- peak RSS against `maxmemory`
- the share of body bytes held on disk
- nginx worker memory
- the hit ratio

On the regression scenario, the body-writing fix passes every check, with
peak RSS at 1.08× `maxmemory` and 98% of body bytes on disk. Ledge 2.7.0
fails six: it reaches the 1.25× line within 3 minutes and then refuses about
a million writes.

It also compares against `perf/baselines/regression.json` when that exists,
or any summary you pass:

```bash
perf/run.sh regression BASELINE=perf/runs/<run id>/summary.json
```

The baseline comparisons are `df.peak_rss`, `df.final_ram_per_key`, nginx
worker RSS and Lua heap, and p95 latency, each with a tolerance in the limits
file. After an intended change in memory use, refresh the baseline from a good
run:

```bash
cp perf/runs/<run id>/summary.json perf/baselines/regression.json
```

## Files

```
perf/
  run.sh                   runs a scenario end to end
  docker-compose.yml       the stack
  dragonfly/*.flags        Dragonfly flag sets: prod (production's), prod-rss-evict
                           (with RSS-based eviction back on), prod-no-rss-deny
                           (without the refusal of writes at 1.25x RSS)
  nginx/                   OpenResty image, nginx.conf and Lua glue
  origin/                  synthetic origin
  k6/traffic.js            traffic model
  scenarios/*.env          scenario settings, *.limits.json their checks
  baselines/               reference summaries for regression comparisons
  tools/monitor.py         sampler
  tools/report.py          report.html and summary.json
  tools/check.py           limits and baseline checks
  tools/compare.py         several runs' summaries side by side
  tools/force.py           pushes a running scenario into its worst case
  tools/allocstats.py      Dragonfly's allocator figures during and after a run
  FINDINGS.md              what the lab showed about the production errors
```
