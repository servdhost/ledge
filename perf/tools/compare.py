#!/usr/bin/env python3
"""Prints the summaries of several runs side by side.

    python3 perf/tools/compare.py <run id or dir> [<run id or dir> ...]

A run id is looked up under perf/runs/.
"""

import json
import os
import sys

RUNS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "runs")

MiB = 1024 * 1024

ROWS = [
    ("Dragonfly", None, None),
    ("maxmemory", "df.maxmemory", "mib"),
    ("peak used_memory", "df.peak_used_memory", "mib"),
    ("peak RSS", "df.peak_rss", "mib"),
    ("peak RSS / maxmemory", "df.peak_rss_over_maxmemory", "ratio"),
    ("  (writes refused at)", "meta.rss_oom_deny_ratio", "ratio"),
    ("peak RSS / used", "df.peak_rss_over_used", "ratio"),
    ("final RSS / used", "df.final_rss_over_used", "ratio"),
    ("peak container memory", "df.peak_container_memory", "mib"),
    ("OOM rejections", "df.oom_rejections", "int"),
    ("first OOM (s)", "df.first_oom_s", "int"),
    ("evicted keys", "df.evicted_keys", "int"),
    ("final keys", "df.final_keys", "int"),
    ("final RAM per key", "df.final_ram_per_key", "bytes"),
    ("final bodies in RAM", "df.final_string_ram", "mib"),
    ("final bodies on disk", "df.final_tiered_entries_bytes", "mib"),
    ("final share on disk", "df.final_tiered_share", "ratio"),
    ("restarts", "df.restarts", "int"),
    ("nginx", None, None),
    ("peak worker RSS (max)", "nginx.peak_worker_rss", "mib"),
    ("peak Lua heap (max)", "nginx.peak_lua_heap", "mib"),
    ("error log lines", "logs.errors", "int"),
    ("traffic", None, None),
    ("requests", "k6.requests", "int"),
    ("hit ratio", "k6.hit_ratio", "ratio"),
    ("p95 ms", "k6.p95_ms", "float"),
    ("5xx", "k6.server_errors", "int"),
]


def load(arg):
    path = arg if os.path.isdir(arg) else os.path.join(RUNS, arg)
    summary = json.load(open(os.path.join(path, "summary.json")))
    meta_path = os.path.join(path, "meta.json")
    meta = json.load(open(meta_path)) if os.path.exists(meta_path) else {}
    flags = meta.get("dragonfly_flags", "").split()
    ratio = 1.25
    for f in flags:
        if f.startswith("--rss_oom_deny_ratio="):
            ratio = float(f.split("=", 1)[1])
    summary["meta"] = {"rss_oom_deny_ratio": ratio}
    return os.path.basename(os.path.normpath(path)), summary


def get(d, path):
    for part in path.split("."):
        if not isinstance(d, dict) or part not in d:
            return None
        d = d[part]
    return d


def fmt(v, kind):
    if v is None:
        return "-"
    if kind == "mib":
        return "%.0f MiB" % (v / MiB)
    if kind == "bytes":
        return "%d B" % v
    if kind == "ratio":
        return "%.3f" % v
    if kind == "float":
        return "%.1f" % v
    return "{:,}".format(int(v))


def main():
    if len(sys.argv) < 2:
        print(__doc__.strip())
        return 2
    runs = [load(a) for a in sys.argv[1:]]
    label_w = max(len(r[0]) for r in ROWS) + 2
    col_w = max(14, max(len(name) for name, _ in runs) + 2)
    print(" " * label_w + "".join(name.rjust(col_w) for name, _ in runs))
    for label, path, kind in ROWS:
        if path is None:
            print(label)
            continue
        print(label.ljust(label_w) + "".join(fmt(get(s, path), kind).rjust(col_w) for _, s in runs))
    return 0


if __name__ == "__main__":
    sys.exit(main())
