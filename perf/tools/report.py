#!/usr/bin/env python3
"""Builds summary.json and report.html for a run directory.

    python3 perf/tools/report.py perf/runs/<run-id>

Reads samples.jsonl (from monitor.py), plus meta.json, k6-summary.json and
error-messages.json when present. Standard library only; the charts are
inline SVG, so report.html works offline.
"""

import html
import json
import os
import sys

RSS_OOM_DENY_RATIO = 1.25  # Dragonfly default


def load(run_dir):
    samples = []
    with open(os.path.join(run_dir, "samples.jsonl")) as f:
        for line in f:
            line = line.strip()
            if line:
                samples.append(json.loads(line))

    def opt(name):
        path = os.path.join(run_dir, name)
        if os.path.exists(path):
            with open(path) as f:
                return json.load(f)
        return None

    return samples, opt("meta.json") or {}, opt("k6-summary.json"), opt("error-messages.json") or []


# --- series extraction ----------------------------------------------------

def df(s, key):
    v = s.get("df", {}).get(key)
    return v if isinstance(v, (int, float)) else None


def dc(s, key):
    v = s.get("df_container", {}).get(key)
    return v if isinstance(v, (int, float)) else None


def keys(s):
    ks = s.get("df", {}).get("keyspace", {})
    return sum(v.get("keys", 0) for v in ks.values()) if s.get("df_up") else None


def nginx_sum(s, fn):
    vals = [fn(n) for n in s.get("nginx", [])]
    vals = [v for v in vals if v is not None]
    return sum(vals) if vals else None


def nginx_max(s, fn):
    vals = [fn(n) for n in s.get("nginx", [])]
    vals = [v for v in vals if v is not None]
    return max(vals) if vals else None


def worker_rss(n):
    w = n.get("worker_rss_kb") or []
    return sum(w) * 1024 if w else None


def lua_bytes(n):
    l = n.get("lua_kb") or {}
    return sum(l.values()) * 1024 if l else None


def mem_current(n):
    return n.get("mem_current")


def restarts(s, service):
    return sum(c["restarts"] for name, c in s.get("containers", {}).items() if service in name)


# --- summary --------------------------------------------------------------

def peak(samples, fn):
    vals = [fn(s) for s in samples]
    vals = [v for v in vals if v is not None]
    return max(vals) if vals else None


def last(samples, fn):
    for s in reversed(samples):
        v = fn(s)
        if v is not None:
            return v
    return None


def tiered_share(s):
    on_disk = df(s, "tiered_entries_bytes") or 0
    in_ram = df(s, "type_used_memory_string") or 0
    if on_disk + in_ram == 0:
        return None
    return round(on_disk / (on_disk + in_ram), 3)


def summarise(samples, meta, k6, messages):
    first_oom = None
    for s in samples:
        if (df(s, "oom_rejections") or 0) > 0 or s["logs"]["oom_errors"] > 0:
            first_oom = s["elapsed"]
            break

    frag = []
    for s in samples:
        used, rss = df(s, "used_memory"), df(s, "used_memory_rss")
        if used and rss and used > 100 * 1024 * 1024:
            frag.append(rss / used)

    maxmem = last(samples, lambda s: df(s, "maxmemory"))
    summary = {
        "run": meta.get("run_id"),
        "scenario": meta.get("scenario"),
        "duration_s": samples[-1]["elapsed"] if samples else 0,
        "samples": len(samples),
        "df": {
            "maxmemory": maxmem,
            "container_limit": meta.get("df_mem_limit_bytes"),
            "peak_used_memory": peak(samples, lambda s: df(s, "used_memory")),
            "peak_rss": peak(samples, lambda s: df(s, "used_memory_rss")),
            "peak_container_memory": peak(samples, lambda s: dc(s, "mem_current")),
            "final_used_memory": last(samples, lambda s: df(s, "used_memory")),
            "final_rss": last(samples, lambda s: df(s, "used_memory_rss")),
            "peak_rss_over_maxmemory": round(peak(samples, lambda s: df(s, "used_memory_rss")) / maxmem, 3)
            if maxmem else None,
            "peak_rss_over_used": round(max(frag), 3) if frag else None,
            "final_rss_over_used": round(frag[-1], 3) if frag else None,
            "oom_rejections": last(samples, lambda s: df(s, "oom_rejections")) or 0,
            "first_oom_s": first_oom,
            "evicted_keys": last(samples, lambda s: df(s, "evicted_keys")),
            "hard_evictions": last(samples, lambda s: df(s, "hard_evictions")),
            "final_keys": last(samples, keys),
            "peak_tiered_entries_bytes": peak(samples, lambda s: df(s, "tiered_entries_bytes")),
            "final_tiered_entries": last(samples, lambda s: df(s, "tiered_entries")),
            "final_tiered_entries_bytes": last(samples, lambda s: df(s, "tiered_entries_bytes")),
            "final_string_ram": last(samples, lambda s: df(s, "type_used_memory_string")),
            # Share of string bytes (almost all of them bodies) held on disk
            # rather than in RAM, at the end of the run.
            "final_tiered_share": tiered_share(samples[-1]) if samples else None,
            # RAM per key at the end: what each cached URL costs in RAM.
            "final_ram_per_key": round(last(samples, lambda s: df(s, "used_memory")) / last(samples, keys))
            if last(samples, keys) else None,
            "peak_disk_allocated": peak(samples, lambda s: dc(s, "disk_allocated")),
            "final_disk_allocated": last(samples, lambda s: dc(s, "disk_allocated")),
            "restarts": last(samples, lambda s: restarts(s, "dragonfly")) or 0,
            "oom_killed": any(c.get("oom_killed") for s in samples
                              for n, c in s.get("containers", {}).items() if "dragonfly" in n),
            "down_samples": sum(1 for s in samples if not s.get("df_up")),
        },
        "nginx": {
            "replicas": last(samples, lambda s: len(s.get("nginx", []))),
            "peak_container_memory": peak(samples, lambda s: nginx_max(s, mem_current)),
            "peak_worker_rss": peak(samples, lambda s: nginx_max(s, worker_rss)),
            "peak_lua_heap": peak(samples, lambda s: nginx_max(s, lua_bytes)),
            "final_worker_rss": last(samples, lambda s: nginx_max(s, worker_rss)),
            "restarts": last(samples, lambda s: restarts(s, "nginx")) or 0,
        },
        "logs": {
            "oom_errors": samples[-1]["logs"]["oom_errors"] if samples else 0,
            "errors": samples[-1]["logs"]["errors"] if samples else 0,
            "top_messages": messages[:10],
        },
    }

    if k6:
        m = k6.get("metrics", {})

        def val(name, key):
            return m.get(name, {}).get("values", {}).get(key, 0)

        hits, misses = val("ledge_cache_hit", "count"), val("ledge_cache_miss", "count")
        summary["k6"] = {
            "requests": val("http_reqs", "count"),
            "rps": round(val("http_reqs", "rate"), 1),
            "hit_ratio": round(hits / (hits + misses), 3) if hits + misses else None,
            "server_errors": val("server_errors", "count"),
            "p50_ms": round(val("http_req_duration", "p(50)"), 1),
            "p95_ms": round(val("http_req_duration", "p(95)"), 1),
            "dropped_iterations": val("dropped_iterations", "count"),
        }
    return summary


# --- SVG charts -------------------------------------------------------------

COLOURS = ["#2563eb", "#dc2626", "#16a34a", "#9333ea", "#ea580c", "#0891b2", "#4b5563", "#ca8a04"]


def fmt_bytes(v):
    for unit in ("B", "KiB", "MiB", "GiB"):
        if abs(v) < 1024:
            return ("%.0f %s" if unit == "B" or abs(v) >= 100 else "%.1f %s") % (v, unit)
        v /= 1024.0
    return "%.1f TiB" % v


def fmt_num(v):
    if abs(v) >= 1e6:
        return "%.1fM" % (v / 1e6)
    if abs(v) >= 1e3:
        return "%.1fk" % (v / 1e3)
    return "%g" % round(v, 2)


def chart(title, xs, series, refs=(), unit="bytes", note=""):
    """series: [(label, [y or None])]; refs: [(label, y)] dashed lines."""
    w, h, pl, pr, pt, pb = 900, 300, 80, 20, 30, 40
    pw, ph = w - pl - pr, h - pt - pb
    ys = [y for _, vals in series for y in vals if y is not None] + [y for _, y in refs if y is not None]
    if not xs or not ys:
        return "<h3>%s</h3><p>No data.</p>" % html.escape(title)
    ymax = max(ys) * 1.08 or 1
    xmax = max(xs) or 1
    fmt = fmt_bytes if unit == "bytes" else fmt_num

    def px(x):
        return pl + pw * x / xmax

    def py(y):
        return pt + ph * (1 - y / ymax)

    out = ['<svg viewBox="0 0 %d %d" width="100%%" role="img" aria-label="%s">' % (w, h, html.escape(title))]
    for i in range(5):
        y = ymax * i / 4
        out.append('<line x1="%d" x2="%d" y1="%.1f" y2="%.1f" stroke="#e5e7eb"/>' % (pl, w - pr, py(y), py(y)))
        out.append('<text x="%d" y="%.1f" text-anchor="end" font-size="11" fill="#6b7280">%s</text>'
                   % (pl - 6, py(y) + 4, html.escape(fmt(y))))
    for i in range(6):
        x = xmax * i / 5
        out.append('<text x="%.1f" y="%d" text-anchor="middle" font-size="11" fill="#6b7280">%.0f min</text>'
                   % (px(x), h - pb + 16, x / 60))
    for label, y in refs:
        if y is None:
            continue
        out.append('<line x1="%d" x2="%d" y1="%.1f" y2="%.1f" stroke="#111827" stroke-dasharray="5,4" stroke-width="1"/>'
                   % (pl, w - pr, py(y), py(y)))
        out.append('<text x="%d" y="%.1f" text-anchor="end" font-size="11" fill="#111827">%s</text>'
                   % (w - pr - 4, py(y) - 4, html.escape("%s (%s)" % (label, fmt(y)))))
    for i, (label, vals) in enumerate(series):
        colour = COLOURS[i % len(COLOURS)]
        path, pen = [], False
        for x, y in zip(xs, vals):
            if y is None:
                pen = False
                continue
            path.append("%s%.1f,%.1f" % ("L" if pen else "M", px(x), py(y)))
            pen = True
        if path:
            out.append('<path d="%s" fill="none" stroke="%s" stroke-width="1.6"/>' % ("".join(path), colour))
    out.append("</svg>")
    legend = " ".join('<span class="key"><i style="background:%s"></i>%s</span>'
                      % (COLOURS[i % len(COLOURS)], html.escape(label)) for i, (label, _) in enumerate(series))
    return '<section><h3>%s</h3><div class="legend">%s</div>%s%s</section>' % (
        html.escape(title), legend, "".join(out), "<p class=note>%s</p>" % html.escape(note) if note else "")


def deltas(vals):
    out, prev = [], None
    for v in vals:
        out.append(None if v is None or prev is None else max(0, v - prev))
        if v is not None:
            prev = v
    return out


def render(samples, summary, meta):
    xs = [s["elapsed"] for s in samples]
    col = lambda fn: [fn(s) for s in samples]
    maxmem = summary["df"]["maxmemory"]
    limit = summary["df"]["container_limit"]

    charts = [
        chart("Dragonfly memory", xs, [
            ("used_memory", col(lambda s: df(s, "used_memory"))),
            ("used_memory_rss", col(lambda s: df(s, "used_memory_rss"))),
            ("container memory (cgroup)", col(lambda s: dc(s, "mem_current"))),
        ], refs=[("maxmemory", maxmem),
                 ("writes refused above (rss_oom_deny_ratio)", maxmem * RSS_OOM_DENY_RATIO if maxmem else None),
                 ("container limit", limit)],
            note="Dragonfly refuses writes with 'Out of memory' when used_memory > maxmemory "
                 "or RSS > maxmemory x rss_oom_deny_ratio."),
        chart("Dragonfly memory breakdown", xs, [
            ("strings", col(lambda s: df(s, "type_used_memory_string"))),
            ("hashes", col(lambda s: df(s, "type_used_memory_hash"))),
            ("sets", col(lambda s: df(s, "type_used_memory_set"))),
            ("keys", col(lambda s: df(s, "type_used_memory_key"))),
            ("hash table", col(lambda s: df(s, "table_used_memory"))),
            ("dispatch + pipeline queues", col(lambda s: (df(s, "dispatch_queue_bytes") or 0) + (df(s, "pipeline_queue_bytes") or 0)
                                                if s.get("df_up") else None)),
        ]),
        chart("Tiered storage (disk)", xs, [
            ("on disk (du, allocated)", col(lambda s: dc(s, "disk_allocated"))),
            ("tiered_allocated_bytes", col(lambda s: df(s, "tiered_allocated_bytes"))),
            ("tiered_entries_bytes", col(lambda s: df(s, "tiered_entries_bytes"))),
            ("tiered_capacity_bytes", col(lambda s: df(s, "tiered_capacity_bytes"))),
        ], refs=[("tiered_max_file_size", meta.get("tiered_max_file_size_bytes"))]),
        chart("Keys and evictions", xs, [
            ("keys", col(keys)),
            ("evicted per sample", deltas(col(lambda s: df(s, "evicted_keys")))),
            ("expired per sample", deltas(col(lambda s: df(s, "expired_keys")))),
        ], unit="count"),
        chart("Errors (cumulative)", xs, [
            ("Dragonfly oom_rejections", col(lambda s: df(s, "oom_rejections"))),
            ("nginx log 'Out of memory'", col(lambda s: s["logs"]["oom_errors"])),
            ("nginx log errors", col(lambda s: s["logs"]["errors"])),
            ("Dragonfly restarts", col(lambda s: restarts(s, "dragonfly"))),
        ], unit="count"),
        chart("RSS / used_memory", xs, [
            ("used_memory_rss / used_memory", col(lambda s: (df(s, "used_memory_rss") / df(s, "used_memory"))
                                                  if (df(s, "used_memory") or 0) > 50 * 1024 * 1024 else None)),
        ], unit="ratio"),
        chart("nginx memory (largest replica)", xs, [
            ("container memory (cgroup)", col(lambda s: nginx_max(s, mem_current))),
            ("worker RSS", col(lambda s: nginx_max(s, worker_rss))),
            ("LuaJIT heap", col(lambda s: nginx_max(s, lua_bytes))),
        ]),
    ]

    def row(k, v):
        if isinstance(v, (int, float)) and not isinstance(v, bool) and (
                "memory" in k or "rss" == k[-3:] or "bytes" in k or "allocated" in k or k.endswith("limit")
                or k.startswith("peak_") and "over" not in k):
            v = "%s (%s)" % (fmt_bytes(v), v)
        return "<tr><th>%s</th><td>%s</td></tr>" % (html.escape(k), html.escape(str(v)))

    tables = []
    for section in ("df", "nginx", "logs", "k6"):
        if section in summary:
            rows = "".join(row(k, v) for k, v in summary[section].items() if k != "top_messages")
            tables.append("<h3>%s</h3><table>%s</table>" % (section, rows))
    msgs = "".join("<tr><td>%d</td><td><code>%s</code></td></tr>" % (n, html.escape(m))
                   for m, n in summary["logs"]["top_messages"])
    settings = "".join("<tr><th>%s</th><td><code>%s</code></td></tr>" % (html.escape(k), html.escape(str(v)))
                       for k, v in sorted(meta.items()))

    return """<!DOCTYPE html><html><head><meta charset="utf-8"><title>Ledge perf run %(run)s</title>
<style>
body{font:14px/1.45 system-ui,sans-serif;max-width:960px;margin:24px auto;padding:0 16px;color:#111827}
h1{font-size:20px} h2{font-size:17px;margin-top:32px} h3{font-size:15px;margin:24px 0 6px}
table{border-collapse:collapse;margin-bottom:8px} th,td{text-align:left;padding:3px 12px 3px 0;vertical-align:top}
th{font-weight:500;color:#374151} .legend{font-size:12px;margin-bottom:4px}
.key{margin-right:14px;white-space:nowrap} .key i{display:inline-block;width:10px;height:10px;margin-right:4px;border-radius:2px}
.note{font-size:12px;color:#6b7280;margin-top:2px} code{font-size:12px}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:0 24px}
</style></head><body>
<h1>Ledge perf run: %(run)s</h1>
<p>Scenario <b>%(scenario)s</b>, %(minutes).1f minutes, %(n)d samples.</p>
<h2>Charts</h2>%(charts)s
<h2>Summary</h2><div class="grid">%(tables)s</div>
<h2>Most common nginx errors</h2><table>%(msgs)s</table>
<h2>Settings</h2><table>%(settings)s</table>
</body></html>""" % {
        "run": html.escape(str(summary["run"])), "scenario": html.escape(str(summary["scenario"])),
        "minutes": summary["duration_s"] / 60, "n": len(samples), "charts": "".join(charts),
        "tables": "".join(tables), "msgs": msgs or "<tr><td>None</td></tr>", "settings": settings,
    }


def main():
    if len(sys.argv) != 2:
        print(__doc__)
        return 2
    run_dir = sys.argv[1]
    samples, meta, k6, messages = load(run_dir)
    if not samples:
        print("no samples in", run_dir)
        return 1
    summary = summarise(samples, meta, k6, messages)
    with open(os.path.join(run_dir, "summary.json"), "w") as f:
        json.dump(summary, f, indent=2)
    with open(os.path.join(run_dir, "report.html"), "w") as f:
        f.write(render(samples, summary, meta))
    print("wrote %s and %s" % (os.path.join(run_dir, "summary.json"), os.path.join(run_dir, "report.html")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
