#!/usr/bin/env python3
"""Push this machine's resource telemetry to a spark-monitor collector at 1 Hz.

Standard library only. Reads what the NVIDIA Sync resource monitor shows:
GPU utilization/temperature/power, per-core CPU, unified memory and disk.

    SPARK_INGEST_TOKEN=... python3 spark_push.py \
        --url https://ingest.example.com/api/ingest
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

STOP = False
PHYS_PREFIX = ("en", "wl", "ib", "eth")


def _read_boot_id():
    try:
        with open("/proc/sys/kernel/random/boot_id") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def _parse_cpu_line(line):
    parts = line.split()
    values = [int(v) for v in parts[1:9]]
    idle = values[3] + (values[4] if len(values) > 4 else 0)
    return sum(values), idle


def read_cpu(prev):
    """Returns (per_core_percent, total_percent, new_state)."""
    total_line = None
    cores = []
    with open("/proc/stat") as fh:
        for line in fh:
            if not line.startswith("cpu"):
                break
            if line.startswith("cpu "):
                total_line = line
            elif line[3].isdigit():
                cores.append(line)
    if total_line is None:
        return [], 0.0, prev

    cur = {"total": _parse_cpu_line(total_line),
           "cores": [_parse_cpu_line(c) for c in cores]}

    def delta(a, b):
        dt = b[0] - a[0]
        di = b[1] - a[1]
        if dt <= 0:
            return 0.0
        return round(max(0.0, min(100.0, 100.0 * (dt - di) / dt)), 1)

    if prev is None:
        return [0.0] * len(cores), 0.0, cur

    per_core = []
    for i, core in enumerate(cur["cores"]):
        if i < len(prev["cores"]):
            per_core.append(delta(prev["cores"][i], core))
        else:
            per_core.append(0.0)
    return per_core, delta(prev["total"], cur["total"]), cur


def read_mem():
    info = {}
    with open("/proc/meminfo") as fh:
        for line in fh:
            key, _, rest = line.partition(":")
            if key in ("MemTotal", "MemAvailable"):
                info[key] = int(rest.split()[0])
    return {"total_kib": info.get("MemTotal", 0),
            "avail_kib": info.get("MemAvailable", 0)}


def read_disk(path="/"):
    """Disk usage with df's semantics, not statvfs' defaults.

    ``f_bavail`` excludes the blocks ext4 reserves for root (5% by default), so
    ``total - f_bavail`` overstates usage by that reserve: on this machine it
    reads 0.93 TB used / 25% where ``df`` says 0.74 TB / 22%. Send ``f_bfree``
    as ``free`` to match df, and keep the unprivileged figure as ``avail``.
    """
    try:
        st = os.statvfs(path)
    except OSError:
        return None
    total = st.f_frsize * st.f_blocks
    if total <= 0:
        return None
    return {"total_bytes": total,
            "free_bytes": st.f_frsize * st.f_bfree,
            "avail_bytes": st.f_frsize * st.f_bavail}


GPU_QUERY = ("utilization.gpu,utilization.memory,temperature.gpu,"
             "power.draw,clocks.sm,pstate")


def _gpu_from_fields(fields):
    """Map nvidia-smi CSV fields to our GPU dict; None if unusable."""
    def num(value):
        try:
            return float(value)
        except ValueError:
            return None

    def at(index):
        return num(fields[index]) if index < len(fields) else None

    util = at(0)
    if util is None:
        return None
    gpu = {"util": util,
           "mem_util": at(1) or 0.0,
           "temp_c": at(2) or 0.0,
           "power_w": at(3) or 0.0,
           "sm_mhz": at(4) or 0.0}
    pstate = fields[5] if len(fields) > 5 else ""
    if pstate and pstate not in ("N/A", "[N/A]"):
        gpu["pstate"] = pstate[:8]
    return gpu


def _gpu_from_line(line):
    line = line.strip()
    if not line or line.startswith("No devices"):
        return None
    return _gpu_from_fields([f.strip() for f in line.split(",")])


def read_gpu_once():
    """One-shot nvidia-smi query. Costs ~30 ms of CPU and a 21 MB exec."""
    cmd = ["nvidia-smi", "--query-gpu=" + GPU_QUERY,
           "--format=csv,noheader,nounits"]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=3.0)
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0 or not out.stdout.strip():
        return None
    return _gpu_from_line(out.stdout.splitlines()[0])


class GpuSampler:
    """Keep one `nvidia-smi -l N` process alive and read its latest line.

    Spawning nvidia-smi on every tick costs ~30 ms of CPU per node per second;
    a single looping process reports the same numbers for a fraction of that.
    Reads happen on a daemon thread so the push loop never blocks on the GPU.
    """

    #: A value older than this is treated as missing rather than reported as live.
    MAX_AGE = 3.0

    def __init__(self, interval=1.0):
        self.interval = max(1, int(round(interval)))
        self._proc = None
        self._lock = threading.Lock()
        self._latest = None
        self._at = 0.0
        self._stop = False
        self._thread = None

    def start(self):
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="gpu-sampler")
        self._thread.start()
        return self

    def _run(self):
        backoff = 1.0
        while not self._stop:
            cmd = ["nvidia-smi", "--query-gpu=" + GPU_QUERY,
                   "--format=csv,noheader,nounits",
                   "--loop=" + str(self.interval)]
            proc = None
            try:
                proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL,
                                        text=True, bufsize=1)
            except (OSError, ValueError):
                time.sleep(backoff)
                backoff = min(30.0, backoff * 2)
                continue
            self._proc = proc
            backoff = 1.0
            try:
                for line in proc.stdout:
                    gpu = _gpu_from_line(line)
                    if gpu is not None:
                        with self._lock:
                            self._latest = gpu
                            self._at = time.monotonic()
                    if self._stop:
                        break
            except (OSError, ValueError):
                pass
            finally:
                if proc.poll() is None:
                    proc.kill()
                try:
                    proc.wait(timeout=2)
                except subprocess.SubprocessError:
                    pass
                if self._proc is proc:
                    self._proc = None
            if not self._stop:
                time.sleep(1.0)   # nvidia-smi exited; retry shortly

    def latest(self):
        with self._lock:
            if self._latest is None:
                return None
            if time.monotonic() - self._at > self.MAX_AGE:
                return None
            return dict(self._latest)

    def stop(self):
        self._stop = True
        proc = self._proc
        if proc is not None and proc.poll() is None:
            proc.terminate()



def read_soc_temp():
    """Hottest ACPI thermal zone, in Celsius."""
    hottest = None
    for path in glob.glob("/sys/class/thermal/thermal_zone*/temp"):
        try:
            with open(path) as fh:
                value = int(fh.read().strip()) / 1000.0
        except (OSError, ValueError):
            continue
        if value > 0 and (hottest is None or value > hottest):
            hottest = value
    return round(hottest, 1) if hottest is not None else None


def _read_sys(path):
    try:
        with open(path) as fh:
            return fh.read().strip()
    except OSError:
        return ""


def read_net(prev, now):
    """Per-interface throughput in megabits/s plus link state."""
    stats = {}
    with open("/proc/net/dev") as fh:
        for line in fh.readlines()[2:]:
            name, _, rest = line.partition(":")
            name = name.strip()
            if not name.startswith(PHYS_PREFIX):
                continue
            fields = rest.split()
            if len(fields) < 9:
                continue
            stats[name] = (int(fields[0]), int(fields[8]))

    rows = []
    dt = (now - prev["t"]) if prev else 0.0
    for name in sorted(stats):
        rx, tx = stats[name]
        rx_mbps = tx_mbps = 0.0
        if prev and dt > 0 and name in prev["s"]:
            prx, ptx = prev["s"][name]
            rx_mbps = max(0.0, (rx - prx) * 8.0 / dt / 1e6)
            tx_mbps = max(0.0, (tx - ptx) * 8.0 / dt / 1e6)

        up = _read_sys(f"/sys/class/net/{name}/operstate") == "up"
        speed = 0
        raw = _read_sys(f"/sys/class/net/{name}/speed")
        try:
            speed = int(raw)
        except ValueError:
            speed = 0
        rows.append({
            "if": name,
            "rx_mbps": round(rx_mbps, 2),
            "tx_mbps": round(tx_mbps, 2),
            "up": up,
            "speed_mbps": speed if speed > 0 else 0,
        })
    return rows[:8], {"t": now, "s": stats}


def post(url, payload, headers, timeout):
    body = json.dumps(payload, separators=(",", ":")).encode()
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    for key, value in headers.items():
        req.add_header(key, value)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        resp.read(64)


def main(argv=None):
    ap = argparse.ArgumentParser(description="push Spark telemetry")
    ap.add_argument("--url", required=True)
    ap.add_argument("--interval", type=float, default=1.0)
    ap.add_argument("--node", default=socket.gethostname().split(".")[0])
    ap.add_argument("--disk-path", default="/")
    ap.add_argument("--timeout", type=float, default=2.5)
    ap.add_argument("--once", action="store_true", help="send one sample and exit")
    ap.add_argument("--no-gpu-loop", action="store_true",
                     help="spawn nvidia-smi every tick instead of once")
    args = ap.parse_args(argv)

    token = os.environ.get("SPARK_INGEST_TOKEN", "")
    headers = {}
    if token:
        headers["X-Ingest-Token"] = token
    cf_id = os.environ.get("CF_ACCESS_CLIENT_ID", "")
    cf_secret = os.environ.get("CF_ACCESS_CLIENT_SECRET", "")
    if cf_id and cf_secret:
        headers["CF-Access-Client-Id"] = cf_id
        headers["CF-Access-Client-Secret"] = cf_secret

    def on_signal(signum, frame):
        global STOP
        STOP = True

    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGTERM, on_signal)

    boot_id = _read_boot_id()
    session = os.urandom(4).hex()   # distinguishes this agent run from the last
    seq = 0
    prev_cpu = None
    prev_net = None
    next_t = time.monotonic()
    last_err = 0.0
    last_code = None

    _pc, _t, prev_cpu = read_cpu(prev_cpu)          # prime the counters
    _rows, prev_net = read_net(prev_net, time.monotonic())

    # One long-lived nvidia-smi replaces ~30 ms of process spawn per tick.
    sampler = None
    if not args.once and not args.no_gpu_loop:
        sampler = GpuSampler(args.interval).start()

    while not STOP:
        now = time.monotonic()
        per_core, total, prev_cpu = read_cpu(prev_cpu)
        net_rows, prev_net = read_net(prev_net, now)
        payload = {
            "node": args.node,
            "boot_id": boot_id,
            "session": session,
            "seq": seq,
            "cpu": {"total": total, "per_core": per_core,
                    "load1": round(os.getloadavg()[0], 2)},
            "mem": read_mem(),
            "net": net_rows,
        }
        gpu = sampler.latest() if sampler else read_gpu_once()
        if gpu:
            payload["gpu"] = gpu
        sip = read_soc_temp()
        if sip is not None:
            payload["temp_c"] = sip
        disk = read_disk(args.disk_path)
        if disk:
            payload["disk"] = disk

        try:
            post(args.url, payload, headers, args.timeout)
            last_code = 200
        except urllib.error.HTTPError as exc:
            if exc.code != last_code or time.monotonic() - last_err > 30:
                print(f"push rejected: HTTP {exc.code} {exc.reason}", flush=True)
            last_code = exc.code
            last_err = time.monotonic()
        except (urllib.error.URLError, OSError) as exc:
            if time.monotonic() - last_err > 30:
                print(f"push failed: {exc}", flush=True)
            last_code = None
            last_err = time.monotonic()

        seq += 1
        if args.once:
            break
        next_t += args.interval
        delay = next_t - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        else:
            next_t = time.monotonic()

    if sampler:
        sampler.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
