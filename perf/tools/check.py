#!/usr/bin/env python3
"""Checks a run's summary.json against limits, and optionally a baseline.

    python3 perf/tools/check.py <summary.json> <limits.json> [--baseline <summary.json>]

limits.json maps dotted summary paths to bounds:

    {
      "limits":  { "df.oom_rejections": {"max": 0},
                   "nginx.peak_worker_rss": {"max": 104857600} },
      "compare": { "df.peak_rss": 0.10, "nginx.peak_worker_rss": 0.15 }
    }

"compare" only applies with --baseline: each listed metric may exceed the
baseline's value by at most that fraction. Exits 1 if anything fails.
"""

import argparse
import json
import sys


def get(d, path):
    for part in path.split("."):
        if not isinstance(d, dict) or part not in d:
            return None
        d = d[part]
    return d


def fmt(v):
    if isinstance(v, float):
        return "%.3f" % v
    return str(v)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("summary")
    ap.add_argument("limits")
    ap.add_argument("--baseline")
    args = ap.parse_args()

    summary = json.load(open(args.summary))
    spec = json.load(open(args.limits))
    baseline = json.load(open(args.baseline)) if args.baseline else None

    failures = 0
    rows = []
    for path, bound in spec.get("limits", {}).items():
        v = get(summary, path)
        ok = v is not None
        if ok and "max" in bound:
            ok = v <= bound["max"]
        if ok and "min" in bound:
            ok = v >= bound["min"]
        rows.append((path, fmt(v), " ".join("%s %s" % (k, fmt(b)) for k, b in bound.items()), ok))
        failures += not ok

    if baseline:
        for path, tolerance in spec.get("compare", {}).items():
            v, b = get(summary, path), get(baseline, path)
            if v is None or b is None:
                rows.append((path, fmt(v), "baseline %s" % fmt(b), False))
                failures += 1
                continue
            allowed = b * (1 + tolerance)
            ok = v <= allowed
            rows.append((path, fmt(v), "baseline %s +%d%% = %s" % (fmt(b), tolerance * 100, fmt(allowed)), ok))
            failures += not ok

    width = max(len(r[0]) for r in rows) if rows else 10
    for path, v, bound, ok in rows:
        print("%s  %-*s  %-14s  %s" % ("PASS" if ok else "FAIL", width, path, v, bound))
    print("%d check(s) failed" % failures if failures else "All checks passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
