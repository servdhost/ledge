#!/usr/bin/env python3
"""Forces a running scenario into its worst case, to see how it recovers.

Waits until the run's monitor has been sampling for --at seconds, then:

  deny-ratio  Lowers rss_oom_deny_ratio so that the refusal line sits --margin
              below Dragonfly's current RSS. Writes are refused at once, as
              when RSS crosses 1.25x maxmemory in production.
  oom-kill    Lowers the Dragonfly container's memory limit to --margin below
              Dragonfly's current RSS, so the kernel OOM-kills it, as when RSS
              reaches the pod's limit. Once the container has restarted, the
              original limit is put back.

Run it next to run.sh, with the same SLOT:

  perf/run.sh accelerated SLOT=1 RUN_ID=my-run &
  python3 perf/tools/force.py --run perf/runs/my-run --slot 1 --at 2250 deny-ratio

What it did, with timestamps, is printed and appended to <run>/forced.log.
"""

import argparse
import json
import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from monitor import Resp, parse_info  # noqa: E402


def log(run_dir, msg):
    line = "%s %s" % (time.strftime("%Y-%m-%dT%H:%M:%S"), msg)
    print(line, flush=True)
    with open(os.path.join(run_dir, "forced.log"), "a") as f:
        f.write(line + "\n")


def last_elapsed(path):
    """The elapsed time of the last complete sample, or None."""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - 65536))
            lines = f.read().splitlines()
    except FileNotFoundError:
        return None
    for line in reversed(lines):
        try:
            return json.loads(line)["elapsed"]
        except (ValueError, KeyError):
            continue
    return None


def wait_until(run_dir, at, stall=600):
    samples = os.path.join(run_dir, "samples.jsonl")
    last_change = time.time()
    last_seen = None
    while True:
        elapsed = last_elapsed(samples)
        if elapsed is not None and elapsed >= at:
            return elapsed
        if elapsed != last_seen:
            last_seen, last_change = elapsed, time.time()
        elif time.time() - last_change > stall:
            sys.exit("no new samples in %s for %ds: giving up" % (samples, stall))
        time.sleep(2)


def docker(*args):
    out = subprocess.run(["docker"] + list(args), capture_output=True, text=True)
    if out.returncode != 0:
        raise RuntimeError("docker %s: %s" % (" ".join(args), out.stderr.strip()))
    return out.stdout.strip()


def container_state(name):
    restarts, oom, status = docker(
        "inspect", "-f", "{{.RestartCount}} {{.State.OOMKilled}} {{.State.Status}}", name).split()
    return int(restarts), oom == "true", status


def memory_info(port):
    r = Resp("127.0.0.1", port)
    try:
        info = parse_info(r.cmd("INFO", "MEMORY"))
    finally:
        r.close()
    return info["used_memory"], info["used_memory_rss"], info["maxmemory"]


def deny_ratio(args, port, name):
    used, rss, maxmem = memory_info(port)
    ratio = rss * (1 - args.margin) / maxmem
    r = Resp("127.0.0.1", port)
    try:
        reply = r.cmd("CONFIG", "SET", "rss_oom_deny_ratio", "%.4f" % ratio)
    finally:
        r.close()
    log(args.run, "deny-ratio: used %d MiB, rss %d MiB, maxmemory %d MiB; "
        "rss_oom_deny_ratio -> %.4f (line at %d MiB): %s" % (
            used >> 20, rss >> 20, maxmem >> 20, ratio, int(maxmem * ratio) >> 20, reply))


def oom_kill(args, port, name):
    used, rss, maxmem = memory_info(port)
    original = int(docker("inspect", "-f", "{{.HostConfig.Memory}}", name))
    limit = int(rss * (1 - args.margin))
    restarts, _, _ = container_state(name)
    log(args.run, "oom-kill: used %d MiB, rss %d MiB; container limit %d -> %d MiB" % (
        used >> 20, rss >> 20, original >> 20, limit >> 20))
    started = time.time()
    try:
        docker("update", "--memory", str(limit), "--memory-swap", str(limit), name)
        while True:
            now_restarts, oom, status = container_state(name)
            if now_restarts > restarts:
                log(args.run, "oom-kill: restarted after %.1fs (OOMKilled=%s, status %s)" % (
                    time.time() - started, oom, status))
                break
            if time.time() - started > args.timeout:
                log(args.run, "oom-kill: no restart within %ds (OOMKilled=%s, status %s)" % (
                    args.timeout, oom, status))
                break
            time.sleep(0.2)
    finally:
        docker("update", "--memory", str(original), "--memory-swap", str(original), name)
        log(args.run, "oom-kill: container limit back to %d MiB" % (original >> 20))
    while time.time() - started < args.timeout:
        try:
            r = Resp("127.0.0.1", port)
            pong = r.cmd("PING")
            r.close()
            if pong == "PONG":
                log(args.run, "oom-kill: Dragonfly answering again %.1fs after the limit was lowered"
                    % (time.time() - started))
                return
        except OSError:
            pass
        time.sleep(0.2)
    log(args.run, "oom-kill: Dragonfly not answering after %ds" % args.timeout)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("action", choices=["deny-ratio", "oom-kill"])
    ap.add_argument("--run", required=True, help="the run's directory, perf/runs/<id>")
    ap.add_argument("--slot", type=int, default=int(os.environ.get("SLOT", 0)))
    ap.add_argument("--at", type=float, default=0, help="seconds into the run (default: now)")
    ap.add_argument("--margin", type=float, default=0.05,
                    help="how far below current RSS to set the line or limit (default 0.05)")
    ap.add_argument("--timeout", type=int, default=120)
    args = ap.parse_args()

    project = "ledgeperf" if args.slot == 0 else "ledgeperf%d" % args.slot
    name = "%s-dragonfly-1" % project
    port = 16379 + args.slot

    os.makedirs(args.run, exist_ok=True)
    if args.at > 0:
        elapsed = wait_until(args.run, args.at)
        log(args.run, "%s at %.0fs into the run" % (args.action, elapsed))
    {"deny-ratio": deny_ratio, "oom-kill": oom_kill}[args.action](args, port, name)


if __name__ == "__main__":
    main()
