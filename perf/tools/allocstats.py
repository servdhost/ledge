#!/usr/bin/env python3
"""Records Dragonfly's allocator stats next to a run, to split RSS into the
data heap's live bytes, the data heap's waste, the backing heap, glibc malloc
and the rest (free pages not yet returned, stacks, I/O buffers, the binary).

During a run, sampling every --interval seconds until the run's report
(summary.json) is written:

  perf/run.sh accelerated SLOT=1 RUN_ID=my-run &
  python3 perf/tools/allocstats.py --run perf/runs/my-run --slot 1

After a run, on its idle stack: sample, wait --idle seconds, force
MEMORY DEFRAGMENT and then MEMORY DECOMMIT, sampling after each step:

  python3 perf/tools/allocstats.py --run perf/runs/my-run --slot 1 --final

Samples go to <run>/allocator.jsonl, the final steps to
<run>/allocator-final.json.
"""

import argparse
import json
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from monitor import Resp, parse_info  # noqa: E402

MiB = 1 << 20


def text_of(reply):
    if isinstance(reply, Exception):
        raise reply
    if isinstance(reply, list):
        return "\n".join(str(x) for x in reply)
    return str(reply)


def parse_arena_summary(text):
    """MEMORY ARENA SUMMARY -> the machine-wide table: rows and total."""
    part = text.split("Arena statistics for machine:", 1)[-1]
    rows, total = [], None
    for line in part.splitlines():
        cols = line.split()
        if len(cols) == 6 and cols[0].isdigit():
            rows.append({"block": int(cols[0]), "reserved": int(cols[1]),
                         "committed": int(cols[2]), "used": int(cols[3]),
                         "wasted": int(cols[4])})
        elif cols and cols[0] == "Total:" and len(cols) >= 5:
            total = {"reserved": int(cols[1]), "committed": int(cols[2]),
                     "used": int(cols[3]), "wasted": int(cols[4])}
    return rows, total


def parse_backing(text):
    m = re.search(r"total reserved: (\d+), committed: (\d+), used: (\d+)", text)
    return {"reserved": int(m[1]), "committed": int(m[2]), "used": int(m[3])} if m else None


def parse_glibc(text):
    out = {}
    for key in ("arena", "hblkhd", "uordblks", "fordblks"):
        m = re.search(r"\b%s: (\d+)" % key, text)
        if m:
            out[key] = int(m[1])
    return out


def run_elapsed(run_dir):
    try:
        with open(os.path.join(run_dir, "samples.jsonl"), "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - 65536))
            for line in reversed(f.read().splitlines()):
                try:
                    return json.loads(line)["elapsed"]
                except (ValueError, KeyError):
                    continue
    except FileNotFoundError:
        pass
    return None


def sample(r, run_dir, label=None):
    info = parse_info(text_of(r.cmd("INFO", "MEMORY")))
    rows, total = parse_arena_summary(text_of(r.cmd("MEMORY", "ARENA", "SUMMARY")))
    backing = parse_backing(text_of(r.cmd("MEMORY", "ARENA", "BACKING")))
    glibc = parse_glibc(text_of(r.cmd("MEMORY", "MALLOC-STATS")))
    rss = info["used_memory_rss"]
    accounted = (total or {}).get("committed", 0) + (backing or {}).get("committed", 0) \
        + glibc.get("arena", 0) + glibc.get("hblkhd", 0)
    s = {"t": time.time(), "elapsed": run_elapsed(run_dir), "label": label,
         "used_memory": info["used_memory"], "rss": rss,
         "data": total, "backing": backing, "glibc": glibc,
         "other": rss - accounted, "blocks": rows}
    return s


def line(s):
    d, b = s["data"] or {}, s["backing"] or {}
    return ("%s used %d rss %d | data heap committed %d, live %d, wasted %d (%.1f%%) "
            "| backing %d | glibc %d | other %d MiB") % (
        s["label"] or "[%5ss]" % ("%.0f" % s["elapsed"] if s["elapsed"] is not None else "-"),
        s["used_memory"] // MiB, s["rss"] // MiB, d.get("committed", 0) // MiB,
        d.get("used", 0) // MiB, d.get("wasted", 0) // MiB,
        100.0 * d.get("wasted", 0) / max(1, d.get("committed", 0)),
        b.get("committed", 0) // MiB,
        (s["glibc"].get("arena", 0) + s["glibc"].get("hblkhd", 0)) // MiB, s["other"] // MiB)


def during(args, port):
    out = os.path.join(args.run, "allocator.jsonl")
    done = os.path.join(args.run, "summary.json")
    while not os.path.exists(os.path.join(args.run, "samples.jsonl")):
        time.sleep(2)
    r = Resp("127.0.0.1", port)
    while not os.path.exists(done):
        try:
            s = sample(r, args.run)
            with open(out, "a") as f:
                f.write(json.dumps(s) + "\n")
            print(line(s), flush=True)
        except Exception as e:  # Dragonfly restarting, stack going down
            print("sample failed: %s" % e, flush=True)
            r.close()
        deadline = time.time() + args.interval
        while time.time() < deadline and not os.path.exists(done):
            time.sleep(1)


def final(args, port):
    r = Resp("127.0.0.1", port)
    steps = []

    def record(label, note=None):
        s = sample(r, args.run, label)
        s["note"] = note
        steps.append(s)
        print(line(s), flush=True)

    record("after load")
    time.sleep(args.idle)
    record("idle %ds" % args.idle)
    # Each MEMORY DEFRAGMENT call visits only a few dozen keys, so repeat it
    # until it has visited every key once (or the time runs out).
    info = parse_info(text_of(r.cmd("INFO", "ALL")))
    keys = sum(db.get("keys", 0) for db in info["keyspace"].values())
    start_attempts = info.get("defrag_attempt_total", 0)
    start_reallocs = info.get("defrag_realloc_total", 0)
    started, passes = time.time(), 0
    while time.time() - started < args.defrag_seconds:
        r.cmd("MEMORY", "DEFRAGMENT")
        passes += 1
        if passes % 500 == 0:
            info = parse_info(text_of(r.cmd("INFO", "ALL")))
            if info.get("defrag_attempt_total", 0) - start_attempts >= keys:
                break
    info = parse_info(text_of(r.cmd("INFO", "ALL")))
    note = {"passes": passes, "seconds": round(time.time() - started, 1), "keys": keys,
            "objects_visited": info.get("defrag_attempt_total", 0) - start_attempts,
            "objects_moved": info.get("defrag_realloc_total", 0) - start_reallocs}
    print("defragment: %s" % note, flush=True)
    time.sleep(5)
    record("defragmented", note)
    r.cmd("MEMORY", "DECOMMIT")
    time.sleep(5)
    record("decommitted")
    with open(os.path.join(args.run, "allocator-final.json"), "w") as f:
        json.dump(steps, f, indent=1)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--run", required=True, help="the run's directory, perf/runs/<id>")
    ap.add_argument("--slot", type=int, default=int(os.environ.get("SLOT", 0)))
    ap.add_argument("--interval", type=float, default=60)
    ap.add_argument("--final", action="store_true", help="defragment and decommit an idle stack")
    ap.add_argument("--idle", type=int, default=60, help="seconds to wait before defragmenting")
    ap.add_argument("--defrag-seconds", type=int, default=300,
                    help="longest to keep defragmenting (default 300)")
    args = ap.parse_args()
    os.makedirs(args.run, exist_ok=True)
    port = 16379 + args.slot
    final(args, port) if args.final else during(args, port)


if __name__ == "__main__":
    main()
