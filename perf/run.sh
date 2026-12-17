#!/usr/bin/env bash
# Runs one scenario end to end: fresh stack, load, monitoring, report, checks.
#
#   perf/run.sh <scenario> [KEY=VALUE ...]
#
# <scenario> names perf/scenarios/<scenario>.env. KEY=VALUE pairs override it,
# e.g. perf/run.sh accelerated DURATION=30m DF_FLAGS=candidate
#
# Results go to perf/runs/<run id>/: samples.jsonl, report.html, summary.json,
# k6 and monitor logs. The stack is left running afterwards so you can poke
# at it; `docker compose -f perf/docker-compose.yml down -v` removes it.
set -euo pipefail

# Everything runs inside main(), which bash reads in full before running, so
# editing this file while a run is going cannot break that run.
main() {

caller_dir=$PWD
cd "$(dirname "$0")"

scenario=${1:?usage: perf/run.sh <scenario> [KEY=VALUE ...]}
shift
if [ ! -f "scenarios/$scenario.env" ]; then
    echo "No such scenario: perf/scenarios/$scenario.env" >&2
    exit 2
fi

set -a
# shellcheck disable=SC1090
. "scenarios/$scenario.env"
for kv in "$@"; do
    export "${kv?}"
done
set +a

# BASELINE: a summary.json to compare against. A relative path is taken from
# where run.sh was called, else from perf/. Defaults to
# perf/baselines/<scenario>.json if there is one.
if [ -n "${BASELINE:-}" ]; then
    if [ "${BASELINE#/}" = "$BASELINE" ] && [ -f "$caller_dir/$BASELINE" ]; then
        BASELINE="$caller_dir/$BASELINE"
    fi
elif [ -f "baselines/$scenario.json" ]; then
    BASELINE="baselines/$scenario.json"
fi

# LEDGE_LIB: the ledge lib/ directory to run, e.g. another checkout's, to
# compare versions. Defaults to this checkout's.
if [ -n "${LEDGE_LIB:-}" ]; then
    case "$LEDGE_LIB" in
        /*) ;;
        *) if [ -d "$caller_dir/$LEDGE_LIB" ]; then LEDGE_LIB="$caller_dir/$LEDGE_LIB"; fi ;;
    esac
    LEDGE_LIB=$(cd "$LEDGE_LIB" && pwd)
    export LEDGE_LIB
fi

# SLOT: run several stacks side by side, e.g. a baseline and a candidate.
# Slot N gets its own compose project (ledgeperf<N>), volumes and host
# ports: Dragonfly on 16379+N, nginx replicas on 18080+10N and up.
SLOT=${SLOT:-0}
if [ "$SLOT" = 0 ]; then
    export COMPOSE_PROJECT_NAME=ledgeperf
else
    export COMPOSE_PROJECT_NAME="ledgeperf$SLOT"
fi
export DF_HOST_PORT=${DF_HOST_PORT:-$((16379 + SLOT))}
export NGINX_HOST_PORTS=${NGINX_HOST_PORTS:-$((18080 + 10 * SLOT))-$((18089 + 10 * SLOT))}

export SCENARIO="$scenario"
export RUN_ID="${RUN_ID:-$(date +%Y%m%d-%H%M%S)-$scenario}"
run_dir="runs/$RUN_ID"
mkdir -p "$run_dir"

compose() { docker compose "$@"; }

echo "== $RUN_ID: starting a fresh stack (DF_FLAGS=${DF_FLAGS:-prod}, nginx x${NGINX_REPLICAS:-1})"
compose --profile load down -v --remove-orphans >/dev/null 2>&1 || true
compose up -d --build --quiet-pull --scale nginx="${NGINX_REPLICAS:-1}" dragonfly origin nginx >"$run_dir/compose-up.log" 2>&1 || {
    cat "$run_dir/compose-up.log" >&2
    exit 1
}

echo "== Waiting for Dragonfly and nginx"
df_up=0
for _ in $(seq 1 60); do
    if python3 - "${DF_HOST_PORT:-16379}" <<'EOF' 2>/dev/null
import socket, sys
s = socket.create_connection(("127.0.0.1", int(sys.argv[1])), timeout=1)
s.sendall(b"*1\r\n$4\r\nPING\r\n")
sys.exit(0 if s.recv(16).startswith(b"+PONG") else 1)
EOF
    then df_up=1; break; fi
    sleep 1
done
if [ "$df_up" != 1 ]; then
    echo "Dragonfly did not start. Its log:" >&2
    docker logs --tail 20 "$COMPOSE_PROJECT_NAME-dragonfly-1" >&2 2>&1 || true
    exit 1
fi
for i in $(seq 1 "${NGINX_REPLICAS:-1}"); do
    for _ in $(seq 1 60); do
        compose exec -T --index "$i" nginx curl -sf -o /dev/null http://127.0.0.1:9145/__perf && break
        sleep 1
    done
done

python3 - "$run_dir/meta.json" <<'EOF'
import hashlib, json, os, re, subprocess, sys

def sh(*a):
    return subprocess.run(a, capture_output=True, text=True).stdout.strip()

def size(s):
    m = re.match(r"^(\d+(?:\.\d+)?)\s*([KMGT]?)i?B?$", s.strip(), re.I)
    if not m:
        return None
    return int(float(m.group(1)) * 1024 ** "BKMGT".index((m.group(2) or "B").upper()))

flags = open("dragonfly/%s.flags" % os.environ.get("DF_FLAGS", "prod")).read().split()
flags += os.environ.get("DF_EXTRA_FLAGS", "").split()
eff = {}
for f in flags:
    if f.startswith("--") and "=" in f:
        k, v = f[2:].split("=", 1)
        eff[k] = v

keys = ["SCENARIO", "RUN_ID", "SLOT", "LEDGE_LIB", "DF_VERSION", "DF_FLAGS", "DF_EXTRA_FLAGS", "DF_THP", "DF_MEM_LIMIT", "NGINX_REPLICAS",
        "RPS", "DURATION", "SEED", "TAIL_SHARE", "TAIL_SPACE", "HOT_ARTICLES", "GZIP_SHARE", "PURGE_SHARE",
        "ORIGIN_DELAY_MS", "ORIGIN_JITTER_MS", "ORIGIN_LARGE_SHARE", "CACHE_TTL", "INCLUDE_GET", "KEEP_CACHE_FOR",
        "MAX_SIZE", "BUFFER_SIZE", "ESI_ENABLED", "STATIC_BACKUP"]
meta = {k.lower(): os.environ[k] for k in keys if os.environ.get(k)}
meta["run_id"] = os.environ["RUN_ID"]
meta["scenario"] = os.environ["SCENARIO"]
meta["dragonfly_flags"] = " ".join(flags)
meta["tiered_max_file_size_bytes"] = size(eff.get("tiered_max_file_size", "")) if eff.get("tiered_max_file_size") else None
limit = sh("docker", "inspect", "-f", "{{.HostConfig.Memory}}", os.environ["COMPOSE_PROJECT_NAME"] + "-dragonfly-1")
meta["df_mem_limit_bytes"] = int(limit) if limit.isdigit() and int(limit) > 0 else None
lib = os.environ.get("LEDGE_LIB") or os.path.abspath("../lib")
meta["ledge_lib"] = lib
meta["git_commit"] = sh("git", "-C", lib, "rev-parse", "--short", "HEAD")
meta["git_dirty_lib"] = sh("git", "-C", lib, "status", "--short", "--", ".")
digest = hashlib.sha1()
for root, _, files in sorted(os.walk(lib)):
    for name in sorted(files):
        if name.endswith(".lua"):
            path = os.path.join(root, name)
            digest.update(os.path.relpath(path, lib).encode())
            digest.update(open(path, "rb").read())
meta["ledge_lib_sha1"] = digest.hexdigest()[:12]
json.dump(meta, open(sys.argv[1], "w"), indent=2)
EOF

echo "== Load: ${RPS:-100} req/s for ${DURATION:-10m} (k6 output in $run_dir/k6.log)"
compose --profile load run --rm -T --name "$COMPOSE_PROJECT_NAME-k6" k6 run --quiet /scripts/traffic.js >"$run_dir/k6.log" 2>&1 &
k6_pid=$!

cleanup() {
    docker rm -f "$COMPOSE_PROJECT_NAME-k6" >/dev/null 2>&1 || true
    kill "$k6_pid" 2>/dev/null || true
}
trap cleanup INT TERM

python3 tools/monitor.py --out "$run_dir" --interval "${SAMPLE_INTERVAL:-5}" \
    --while-pid "$k6_pid" --tail "${TAIL_SECONDS:-30}" | tee "$run_dir/monitor.log" || true
trap - INT TERM
cleanup
wait "$k6_pid" 2>/dev/null || true

echo "== k6"
tail -n 8 "$run_dir/k6.log"

python3 tools/report.py "$run_dir"

status=0
if [ -f "scenarios/$scenario.limits.json" ]; then
    echo "== Checks"
    python3 tools/check.py "$run_dir/summary.json" "scenarios/$scenario.limits.json" \
        ${BASELINE:+--baseline "$BASELINE"} || status=$?
fi

echo "== Done: $run_dir/report.html"
exit $status
}

main "$@"
