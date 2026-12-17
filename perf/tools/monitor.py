#!/usr/bin/env python3
"""Samples the lab's memory and disk use while a scenario runs.

Every --interval seconds it records:
  - Dragonfly: INFO ALL, container memory (cgroup), tiered store size on disk
  - each nginx replica: container memory, worker/master RSS, LuaJIT heap
  - container restarts and OOM kills
  - new nginx error log lines, counting "Out of memory" separately

Samples go to <out>/samples.jsonl, and a one-line summary is printed per
sample. Stops on SIGINT/SIGTERM, or when --while-pid exits (plus --tail
seconds). Uses only the Python standard library and the docker CLI.
"""

import argparse
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
from collections import Counter

PROJECT = os.environ.get("COMPOSE_PROJECT_NAME", "ledgeperf")
TIERED_DIR = "/var/data/dragonfly-tiered"


# --- Dragonfly over RESP --------------------------------------------------

class Resp:
    def __init__(self, host, port):
        self.addr = (host, port)
        self.sock = None
        self.f = None

    def _connect(self):
        self.sock = socket.create_connection(self.addr, timeout=5)
        self.f = self.sock.makefile("rb")

    def close(self):
        try:
            if self.sock:
                self.sock.close()
        finally:
            self.sock = None

    def _read(self):
        line = self.f.readline()
        if not line:
            raise ConnectionError("connection closed")
        kind, rest = line[:1], line[1:].strip()
        if kind == b"$":
            n = int(rest)
            if n < 0:
                return None
            data = self.f.read(n + 2)
            return data[:-2].decode("utf-8", "replace")
        if kind == b"*":
            return [self._read() for _ in range(int(rest))]
        if kind == b":":
            return int(rest)
        if kind == b"-":
            return RuntimeError(rest.decode())
        return rest.decode()

    def cmd(self, *args):
        if self.sock is None:
            self._connect()
        payload = "*%d\r\n" % len(args) + "".join(
            "$%d\r\n%s\r\n" % (len(a.encode()), a) for a in args)
        try:
            self.sock.sendall(payload.encode())
            return self._read()
        except Exception:
            self.close()
            raise


def parse_info(text):
    """INFO ALL -> {field: number or string}, plus keyspace and errorstats."""
    out = {"keyspace": {}, "errorstats": {}}
    section = ""
    for line in text.splitlines():
        if line.startswith("#"):
            section = line[1:].strip().lower()
            continue
        if ":" not in line:
            continue
        key, val = line.split(":", 1)
        if section == "keyspace":
            out["keyspace"][key] = {
                k: _num(v) for k, v in (kv.split("=", 1) for kv in val.split(",") if "=" in kv)}
        elif section == "errorstats":
            out["errorstats"][key] = _num(val)
        elif section in ("commandstats", "latencystats", "modules", "acl"):
            continue
        else:
            out[key] = _num(val)
    return out


def _num(v):
    try:
        return int(v)
    except ValueError:
        try:
            return float(v)
        except ValueError:
            return v


# --- docker helpers -------------------------------------------------------

def sh(args, timeout=20):
    try:
        res = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return res.stdout, res.stderr
    except subprocess.TimeoutExpired:
        return "", "timeout"


def containers():
    out, _ = sh(["docker", "compose", "-p", PROJECT, "ps", "-a", "--format", "json"])
    found = []
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        items = json.loads(line)
        for c in items if isinstance(items, list) else [items]:
            found.append({"name": c["Name"], "service": c["Service"], "id": c["ID"]})
    return found


def inspect(names):
    if not names:
        return {}
    out, _ = sh(["docker", "inspect", "--format",
                 "{{.Name}} {{.RestartCount}} {{.State.OOMKilled}} {{.State.Status}}"] + names)
    res = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 4:
            res[parts[0].lstrip("/")] = {
                "restarts": int(parts[1]), "oom_killed": parts[2] == "true", "status": parts[3]}
    return res


CGROUP_SCRIPT = (
    'echo "mem_current $(cat /sys/fs/cgroup/memory.current)"; '
    'awk \'$1=="anon"||$1=="file"||$1=="kernel"||$1=="sock"||$1=="shmem"{print "stat_"$1, $2}\' /sys/fs/cgroup/memory.stat; '
    'awk \'{print "events_"$1, $2}\' /sys/fs/cgroup/memory.events; '
)

DRAGONFLY_SCRIPT = CGROUP_SCRIPT + (
    'echo "disk_allocated $(du -sB1 %(d)s | cut -f1)"; '
    'echo "disk_apparent $(du -sb %(d)s | cut -f1)"; '
    'df -B1 %(d)s | awk \'NR==2{print "fs_used", $3; print "fs_avail", $4}\'; '
) % {"d": TIERED_DIR}

NGINX_SCRIPT = CGROUP_SCRIPT + (
    'for p in /proc/[0-9]*; do '
    '  c=$(tr "\\0" " " < $p/cmdline 2>/dev/null); '
    '  r=$(awk \'/VmRSS/{print $2}\' $p/status 2>/dev/null); '
    '  case "$c" in "nginx: worker"*) echo "worker_rss_kb $r";; '
    '               "nginx: master"*) echo "master_rss_kb $r";; esac; '
    'done; '
    'echo "lua $(curl -s --max-time 2 http://127.0.0.1:9145/__perf)"'
)


def exec_kv(name, script):
    out, _ = sh(["docker", "exec", name, "sh", "-c", script])
    kv = {}
    for line in out.splitlines():
        if " " not in line:
            continue
        key, val = line.split(" ", 1)
        if key == "worker_rss_kb":
            kv.setdefault("worker_rss_kb", []).append(_num(val))
        elif key == "lua":
            try:
                kv["lua_kb"] = json.loads(val).get("lua_kb", {})
            except ValueError:
                kv["lua_kb"] = {}
        else:
            kv[key] = _num(val.strip())
    return kv


NOISE = re.compile(r"^\S+ \S+ \[(\w+)\] \d+#\d+: (\*\d+ )?")


def normalise(line):
    """Strips timestamps, pids, connection ids and request details."""
    line = NOISE.sub(r"[\1] ", line)
    line = re.sub(r", client: .*$", "", line)
    line = re.sub(r"\b[0-9a-f]{12,}\b", "ID", line)
    line = re.sub(r"\d+", "N", line)
    return line[:200]


def new_log_lines(name, since, until):
    out, err = sh(["docker", "logs", "--since", "%.3f" % since, "--until", "%.3f" % until, name])
    return [l for l in (out + err).splitlines() if l.strip()]


# --- main loop ------------------------------------------------------------

def human(n):
    if n is None or isinstance(n, str):
        return "-"
    for unit in ("B", "K", "M", "G"):
        if abs(n) < 1024:
            return "%.0f%s" % (n, unit) if unit == "B" else "%.1f%s" % (n, unit)
        n /= 1024.0
    return "%.1fT" % n


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", required=True, help="run directory")
    ap.add_argument("--interval", type=float, default=5)
    ap.add_argument("--redis-port", type=int, default=int(os.environ.get("DF_HOST_PORT", 16379)))
    ap.add_argument("--while-pid", type=int, help="stop --tail seconds after this process exits")
    ap.add_argument("--tail", type=float, default=30)
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()

    os.makedirs(args.out, exist_ok=True)
    samples = open(os.path.join(args.out, "samples.jsonl"), "a")
    redis = Resp("127.0.0.1", args.redis_port)

    stopping = {"flag": False}

    def stop(*_):
        stopping["flag"] = True

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)

    start = time.time()
    last_log_t = start
    pid_gone_at = None
    cs = containers()
    totals = {"oom_errors": 0, "errors": 0}
    messages = Counter()

    while not stopping["flag"]:
        t0 = time.time()
        if int(t0 - start) % 60 < args.interval:
            cs = containers() or cs
        df_names = [c["name"] for c in cs if c["service"] == "dragonfly"]
        nginx_names = sorted(c["name"] for c in cs if c["service"] == "nginx")

        sample = {"t": round(t0, 3), "elapsed": round(t0 - start, 1)}

        try:
            sample["df"] = parse_info(redis.cmd("INFO", "ALL"))
            sample["df_up"] = True
        except Exception as e:  # down, restarting, or OOM-killed
            sample["df"] = {}
            sample["df_up"] = False
            sample["df_error"] = str(e)[:200]

        if df_names:
            sample["df_container"] = exec_kv(df_names[0], DRAGONFLY_SCRIPT)
        sample["nginx"] = [dict(name=n, **exec_kv(n, NGINX_SCRIPT)) for n in nginx_names]
        sample["containers"] = inspect(df_names + nginx_names)

        now = time.time()
        oom_delta = err_delta = 0
        for n in nginx_names:
            for line in new_log_lines(n, last_log_t, now):
                if "Out of memory" in line or "OOM" in line:
                    oom_delta += 1
                if "[error]" in line or "[crit]" in line or "[alert]" in line or "[emerg]" in line:
                    err_delta += 1
                    messages[normalise(line)] += 1
        last_log_t = now
        totals["oom_errors"] += oom_delta
        totals["errors"] += err_delta
        sample["logs"] = {"oom_errors": totals["oom_errors"], "errors": totals["errors"],
                          "oom_errors_delta": oom_delta, "errors_delta": err_delta}

        samples.write(json.dumps(sample, separators=(",", ":")) + "\n")
        samples.flush()

        if not args.quiet:
            print(summary_line(sample), flush=True)

        if args.while_pid:
            if pid_gone_at is None and not pid_alive(args.while_pid):
                pid_gone_at = time.time()
                if not args.quiet:
                    print("load finished; sampling for another %ds" % args.tail, flush=True)
            if pid_gone_at is not None and time.time() - pid_gone_at >= args.tail:
                break

        sleep_for = args.interval - (time.time() - t0)
        while sleep_for > 0 and not stopping["flag"]:
            time.sleep(min(sleep_for, 0.5))
            sleep_for -= 0.5

    samples.close()
    with open(os.path.join(args.out, "error-messages.json"), "w") as f:
        json.dump(messages.most_common(50), f, indent=2)


def pid_alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def summary_line(s):
    df = s.get("df", {})
    dc = s.get("df_container", {})
    used, rss, maxm = df.get("used_memory"), df.get("used_memory_rss"), df.get("maxmemory")
    ratio = (rss / maxm) if isinstance(rss, int) and maxm else None
    keys = sum(v.get("keys", 0) for v in df.get("keyspace", {}).values())
    nginx = s.get("nginx", [])
    worker_rss = sum(sum(n.get("worker_rss_kb", []) or [0]) for n in nginx) * 1024
    lua = sum(sum(n.get("lua_kb", {}).values()) for n in nginx) * 1024
    restarts = sum(c["restarts"] for c in s.get("containers", {}).values())
    return (
        "[%5ds] df %s used %s rss %s (%s×max) cg %s | tier %s disk %s | keys %s evict %s oom_rej %s"
        " | nginx rss %s lua %s | log OOM %d err %d | restarts %d" % (
            s["elapsed"], "up" if s.get("df_up") else "DOWN",
            human(used), human(rss), "%.2f" % ratio if ratio else "-",
            human(dc.get("mem_current")),
            human(df.get("tiered_entries_bytes")), human(dc.get("disk_allocated")),
            keys, df.get("evicted_keys", "-"), df.get("oom_rejections", "-"),
            human(worker_rss), human(lua),
            s["logs"]["oom_errors"], s["logs"]["errors"], restarts))


if __name__ == "__main__":
    sys.exit(main())
