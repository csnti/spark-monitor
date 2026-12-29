#!/usr/bin/env python3
"""Synthetic node generator for UI testing.

Creates N fake nodes that push plausible 1 Hz telemetry, so the dashboard can be
exercised without a real cluster. Never point a real deployment at this.

    python3 fake_nodes.py --url http://127.0.0.1:8787/api/ingest --nodes 3
"""

from __future__ import annotations

import argparse
import json
import math
import random
import signal
import time
import urllib.request

STOP = False
CORES = 20


def sample(name, boot_id, seq, t):
    phase = hash(name) % 100 / 10.0
    gpu = 55 + 40 * math.sin(t / 37.0 + phase) + random.uniform(-4, 4)
    cpu = 25 + 20 * math.sin(t / 23.0 + phase) + random.uniform(-5, 5)
    per_core = [max(0.0, min(100.0, cpu + random.uniform(-25, 25))) for _ in range(CORES)]
    mem = 48 + 12 * math.sin(t / 90.0 + phase)
    return {
        "node": name,
        "boot_id": boot_id,
        "seq": seq,
        "gpu": {
            "util": round(max(0.0, min(100.0, gpu)), 1),
            "temp_c": round(48 + gpu * 0.22, 1),
            "power_w": round(18 + gpu * 0.9, 1),
        },
        "cpu": {"total": round(max(0.0, min(100.0, cpu)), 1),
                "per_core": [round(c, 1) for c in per_core]},
        "mem": {"total_kib": 131072000,
                "avail_kib": int(131072000 * (1 - mem / 100))},
        "disk": {"total_bytes": 3_700_000_000_000,
                 "free_bytes": int(3_700_000_000_000 * 0.42)},
    }


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8787/api/ingest")
    ap.add_argument("--nodes", type=int, default=3)
    ap.add_argument("--prefix", default="demo-")
    ap.add_argument("--token", default="")
    args = ap.parse_args(argv)

    def on_signal(signum, frame):
        global STOP
        STOP = True

    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGTERM, on_signal)

    names = [f"{args.prefix}{chr(97 + i)}" for i in range(args.nodes)]
    t0 = time.monotonic()
    seq = 0
    while not STOP:
        t = time.monotonic() - t0
        for name in names:
            body = json.dumps(sample(name, "demo-boot", seq, t)).encode()
            req = urllib.request.Request(args.url, data=body, method="POST")
            req.add_header("Content-Type", "application/json")
            if args.token:
                req.add_header("X-Ingest-Token", args.token)
            try:
                urllib.request.urlopen(req, timeout=2.0).read(32)
            except OSError:
                pass
        seq += 1
        time.sleep(max(0.0, 1.0 - (time.monotonic() - t0 - t)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
