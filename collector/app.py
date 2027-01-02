#!/usr/bin/env python3
"""spark-monitor collector.

Ingests 1 Hz telemetry pushed by cluster nodes and rebroadcasts it to browsers
as Server-Sent Events. Standard library only: no pip install, no third-party
supply chain to audit.

    python3 app.py --port 8787 --ingest-token "$SPARK_INGEST_TOKEN"

Endpoints
    POST /api/ingest     node -> collector   (auth: X-Ingest-Token)
    GET  /api/stream     browser SSE, one snapshot event per second
    GET  /api/snapshot   browser JSON, latest state
    GET  /api/health     liveness probe
    GET  /               static files from --static-dir (local development)
"""

from __future__ import annotations

import argparse
import hmac
import json
import math
import os
import queue
import re
import signal
import sys
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MAX_BODY = 32 * 1024
MAX_NODES = 32
MAX_STREAMS = 64          # concurrent SSE viewers; each holds a thread + queue
NODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$")


def load_aliases(pairs=(), path=None):
    """Build {real_name: published_name} from `REAL=SHOWN` strings and a file.

    Aliases keep real hostnames (which are derived from hardware addresses on
    these machines) off the wire, out of the static bundle and off any
    screenshot. The collector still accepts only real names from agents, so the
    allowlist continues to work; only the published copy is renamed.
    """
    raw = list(pairs)
    if path:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.split("#", 1)[0].strip()
                if line:
                    raw.append(line)

    aliases = {}
    for item in raw:
        real, sep, shown = item.partition("=")
        real, shown = real.strip(), shown.strip()
        if not sep or not real or not shown:
            raise SystemExit(f"bad alias {item!r}: expected REAL=SHOWN")
        if not NODE_RE.fullmatch(real) or not NODE_RE.fullmatch(shown):
            raise SystemExit(f"bad alias name in {item!r}")
        if shown in aliases.values():
            raise SystemExit(f"alias {shown!r} assigned to two nodes")
        aliases[real] = shown
    return aliases


def pseudonym_suffix(index):
    """0 -> 'a', 25 -> 'z', 26 -> 'aa' (bijective base 26, never collides)."""
    out = ""
    index += 1
    while index:
        index, rem = divmod(index - 1, 26)
        out = chr(ord("a") + rem) + out
    return out


class Naming:
    """Turn real node names into publishable pseudonyms: spark-a, spark-b, ...

    On a DGX Spark the hostname is derived from a hardware address, so it is
    identifying: it can pin a panel to a physical machine and survives across
    reboots. A dashboard that is shared publicly (screenshot, demo, stream) must
    therefore never carry one. This class is the only place a real name is
    translated, and the translation is one-way.

    Explicit `REAL=SHOWN` pins win. Every other node is assigned the lowest free
    pseudonym in first-seen order and the mapping is written to `state_path`, so
    a restart resumes the same letters instead of renumbering the cluster. With
    `obfuscate=False` the real name is published unchanged, which is only safe
    on a dashboard nobody outside the LAN can see.
    """

    def __init__(self, aliases=None, obfuscate=True, state_path=None,
                 prefix="spark-"):
        self.prefix = prefix
        self.obfuscate = obfuscate
        self.state_path = state_path
        self._lock = threading.Lock()
        self._explicit = dict(aliases or {})
        self._shown: dict[str, str] = {}          # real -> published
        self._taken = set(self._explicit.values())
        self._warned = False
        self._load()

    # ---- persistence ---------------------------------------------------
    def _warn(self, message):
        if not self._warned:
            self._warned = True
            print(f"naming: {message}", file=sys.stderr, flush=True)

    def _load(self):
        if not self.state_path:
            return
        try:
            with open(self.state_path, encoding="utf-8") as fh:
                data = json.load(fh)
        except FileNotFoundError:
            return
        except (OSError, ValueError) as exc:
            self._warn(f"ignoring unreadable {self.state_path}: {exc}")
            return
        mapping = data.get("nodes") if isinstance(data, dict) else None
        if not isinstance(mapping, dict):
            self._warn(f"{self.state_path} has no 'nodes' object; starting fresh")
            return
        for real, shown in mapping.items():
            if (isinstance(real, str) and isinstance(shown, str)
                    and NODE_RE.fullmatch(real) and NODE_RE.fullmatch(shown)
                    and shown not in self._taken):
                self._shown[real] = shown
                self._taken.add(shown)

    def _save(self):
        if not self.state_path:
            return
        tmp = self.state_path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"nodes": dict(sorted(self._shown.items()))},
                          fh, indent=2, sort_keys=True)
                fh.write("\n")
            os.replace(tmp, self.state_path)
        except OSError as exc:
            self._warn(f"cannot persist {self.state_path}: {exc}")
            try:
                os.unlink(tmp)
            except OSError:
                pass

    # ---- translation ---------------------------------------------------
    def _free_label(self):
        index = 0
        while True:
            candidate = self.prefix + pseudonym_suffix(index)
            # Never hand out a name that is (or could become) a real hostname.
            if (candidate not in self._taken
                    and candidate not in self._shown
                    and candidate not in self._explicit):
                return candidate
            index += 1

    def publish(self, real):
        """Published name for a real node name; stable for the process."""
        with self._lock:
            shown = self._explicit.get(real) or self._shown.get(real)
            if shown is not None:
                return shown
            if not self.obfuscate:
                self._shown[real] = real
                return real
            shown = self._free_label()
            self._shown[real] = shown
            self._taken.add(shown)
            self._save()
            return shown

    def label(self, real):
        """Sort key that groups panels in pseudonym order."""
        return self.publish(real)

    def summary(self):
        if not self.obfuscate:
            return "REAL NAMES (not safe to share)"
        where = self.state_path or "memory only"
        return (f"pseudonyms {self.prefix}a… ({len(self._explicit)} pinned, "
                f"state {where})")


def _num(value, lo, hi, name):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number")
    out = float(value)
    if not math.isfinite(out) or not lo <= out <= hi:
        raise ValueError(f"{name} out of range")
    return out


def _pct(used, total):
    return round(100.0 * used / total, 1) if total else 0.0


def parse_sample(payload):
    """Validate one node sample. Raises ValueError on anything unexpected."""
    if not isinstance(payload, dict):
        raise ValueError("payload must be an object")

    node = payload.get("node")
    if not isinstance(node, str) or not NODE_RE.fullmatch(node):
        raise ValueError("invalid node name")
    seq = payload.get("seq")
    if isinstance(seq, bool) or not isinstance(seq, int) or seq < 0:
        raise ValueError("invalid seq")

    sample = {
        "node": node,
        "seq": seq,
        "t": round(time.time(), 3),
        "boot_id": str(payload.get("boot_id") or "")[:64],
        "session": str(payload.get("session") or "")[:32],
    }

    gpu = payload.get("gpu")
    if isinstance(gpu, dict):
        item = {"util": _num(gpu.get("util"), 0, 100, "gpu.util")}
        for key, hi in (("mem_util", 100), ("temp_c", 200),
                        ("power_w", 2000), ("sm_mhz", 10000)):
            if gpu.get(key) is not None:
                item[key] = _num(gpu[key], 0, hi, "gpu." + key)
        pstate = gpu.get("pstate")
        if isinstance(pstate, str) and 0 < len(pstate) <= 8:
            item["pstate"] = pstate
        sample["gpu"] = item

    cpu = payload.get("cpu")
    if isinstance(cpu, dict):
        cores = cpu.get("per_core")
        if not isinstance(cores, list) or len(cores) > 128:
            raise ValueError("cpu.per_core must be a short list")
        item = {
            "total": _num(cpu.get("total"), 0, 100, "cpu.total"),
            "per_core": [_num(c, 0, 100, "cpu.per_core") for c in cores],
        }
        if cpu.get("load1") is not None:
            item["load1"] = _num(cpu["load1"], 0, 10000, "cpu.load1")
        sample["cpu"] = item

    mem = payload.get("mem")
    if isinstance(mem, dict):
        total = _num(mem.get("total_kib"), 1, 1e12, "mem.total_kib")
        avail = _num(mem.get("avail_kib"), 0, total, "mem.avail_kib")
        sample["mem"] = {
            "total_kib": total,
            "avail_kib": avail,
            "used_pct": _pct(total - avail, total),
        }

    disk = payload.get("disk")
    if isinstance(disk, dict):
        total = _num(disk.get("total_bytes"), 1, 1e18, "disk.total_bytes")
        free = _num(disk.get("free_bytes"), 0, total, "disk.free_bytes")
        used = total - free
        item = {"total_bytes": total, "free_bytes": free}
        avail = disk.get("avail_bytes")
        if avail is not None:
            # Newer agents: `free` is df's free (including root-reserved blocks)
            # and `avail` is what an unprivileged process can still write.
            avail = _num(avail, 0, total, "disk.avail_bytes")
            item["avail_bytes"] = avail
            item["used_pct"] = _pct(used, used + avail)   # df's Use%
        else:
            # Older agents sent only the unprivileged free figure.
            item["used_pct"] = _pct(used, total)
        sample["disk"] = item

    net = payload.get("net")
    if isinstance(net, list):
        rows = []
        for row in net[:8]:
            if not isinstance(row, dict):
                continue
            name = row.get("if")
            if not isinstance(name, str) or not NODE_RE.fullmatch(name):
                continue
            rows.append({
                "if": name,
                "rx_mbps": _num(row.get("rx_mbps"), 0, 1e7, "net.rx_mbps"),
                "tx_mbps": _num(row.get("tx_mbps"), 0, 1e7, "net.tx_mbps"),
                "up": bool(row.get("up")),
                "speed_mbps": int(_num(row.get("speed_mbps"), 0, 1e6, "net.speed_mbps")),
            })
        if rows:
            sample["net"] = rows

    temp = payload.get("temp_c")
    if temp is not None:
        sample["temp_c"] = _num(temp, -40, 200, "temp_c")

    if not any(k in sample for k in ("gpu", "cpu", "mem", "disk")):
        raise ValueError("sample carries no metrics")
    return sample


class NodeState:
    __slots__ = ("samples", "last_rx", "last_seq", "session_key",
                 "gpu_min", "gpu_max", "soc_min", "soc_max")

    def __init__(self, history):
        self.samples = deque(maxlen=history)
        self.last_rx = 0.0
        self.last_seq = -1
        self.session_key = ""
        # All-time extrema since this collector first saw the node. Kept for the
        # process lifetime only: temperatures are telemetry and never go to disk.
        self.gpu_min = self.gpu_max = None
        self.soc_min = self.soc_max = None

    def track_temps(self, gpu_c, soc_c):
        if gpu_c is not None:
            self.gpu_min = gpu_c if self.gpu_min is None else min(self.gpu_min, gpu_c)
            self.gpu_max = gpu_c if self.gpu_max is None else max(self.gpu_max, gpu_c)
        if soc_c is not None:
            self.soc_min = soc_c if self.soc_min is None else min(self.soc_min, soc_c)
            self.soc_max = soc_c if self.soc_max is None else max(self.soc_max, soc_c)


class Store:
    def __init__(self, history=300, stale_after=4.0, min_interval=0.15,
                 allowed=None, forget_after=3600.0, naming=None):
        self._lock = threading.Lock()
        self._nodes: dict[str, NodeState] = {}
        self._subs: set[queue.Queue] = set()
        self._stopping = threading.Event()
        self.history = history
        self.stale_after = stale_after
        self.min_interval = min_interval
        self.forget_after = forget_after
        self.allowed = set(allowed or ())
        # Secure default: a Store that is handed no namer still never
        # publishes a real hostname.
        self.naming = naming or Naming()

    # ---- lifecycle ----------------------------------------------------
    def stop(self):
        self._stopping.set()
        for q in list(self._subs):
            try:
                q.put_nowait(None)
            except queue.Full:
                pass

    @property
    def stopping(self):
        return self._stopping.is_set()

    def subscribe(self):
        """Register an SSE listener, or None when the stream cap is reached."""
        q: queue.Queue = queue.Queue(maxsize=1)
        with self._lock:
            if len(self._subs) >= MAX_STREAMS:
                return None
            self._subs.add(q)
        return q

    def unsubscribe(self, q):
        with self._lock:
            self._subs.discard(q)

    # ---- ingest -------------------------------------------------------
    def ingest(self, payload):
        """Returns (status, body) for the HTTP response."""
        sample = parse_sample(payload)
        node = sample["node"]
        now = time.time()

        if self.allowed and node not in self.allowed:
            return 403, {"error": "unknown node"}

        with self._lock:
            st = self._nodes.get(node)
            if st is None:
                if len(self._nodes) >= MAX_NODES:
                    return 503, {"error": "node limit reached"}
                st = self._nodes[node] = NodeState(self.history)

            if st.last_rx and now - st.last_rx < self.min_interval:
                return 429, {"error": "too fast"}

            # Sequence must advance within one agent run. A new run (restart,
            # reboot) carries a new key and legitimately resets the counter.
            key = sample["session"] or sample["boot_id"]
            if key and st.session_key == key and sample["seq"] <= st.last_seq:
                return 409, {"error": "duplicate or replayed sample"}

            st.session_key = key
            st.last_seq = sample["seq"]
            st.last_rx = now
            # Only the published pseudonym leaves this process; boot_id and
            # session exist solely for replay detection above.
            sample["node"] = self.naming.publish(node)
            sample.pop("boot_id", None)
            sample.pop("session", None)
            st.track_temps((sample.get("gpu") or {}).get("temp_c"),
                           sample.get("temp_c"))
            st.samples.append(sample)

        return 200, {"ok": True}

    # ---- read ---------------------------------------------------------
    def snapshot(self, history=False, now=None):
        now = now if now is not None else time.time()
        out = []
        with self._lock:
            # Publish order, not ingest order: the browser's panels must not
            # reshuffle when a node reboots or the real names sort differently.
            ordered = sorted(self._nodes.items(),
                             key=lambda kv: self.naming.label(kv[0]))
            for _real, st in ordered:
                if not st.samples:
                    continue
                item = dict(st.samples[-1])
                age = round(now - st.last_rx, 2)
                if age > self.forget_after:
                    continue
                item["age_s"] = age
                item["stale"] = age > self.stale_after
                temps = {}
                if st.gpu_min is not None:
                    temps["gpu"] = {"min": round(st.gpu_min, 1),
                                    "max": round(st.gpu_max, 1)}
                if st.soc_min is not None:
                    temps["soc"] = {"min": round(st.soc_min, 1),
                                    "max": round(st.soc_max, 1)}
                if temps:
                    item["temps"] = temps
                if history:
                    tail = list(st.samples)[-120:]
                    item["history"] = {
                        "gpu": [s["gpu"]["util"] for s in tail if "gpu" in s],
                        "cpu": [s["cpu"]["total"] for s in tail if "cpu" in s],
                        "mem": [s["mem"]["used_pct"] for s in tail if "mem" in s],
                        "gpu_temp": [s["gpu"]["temp_c"] for s in tail
                                     if "temp_c" in s.get("gpu", {})],
                        "soc_temp": [s["temp_c"] for s in tail if "temp_c" in s],
                    }
                out.append(item)

        live = [n for n in out if not n["stale"]]
        gpus = [n["gpu"]["util"] for n in live if "gpu" in n]
        # power_w / mem are optional per sample: an agent that reports no GPU
        # power (or none at all) must not take the fan-out thread down.
        watts = [n["gpu"]["power_w"] for n in live
                 if n.get("gpu", {}).get("power_w") is not None]
        mem_total = sum(n["mem"]["total_kib"] for n in live if "mem" in n)
        mem_used = sum(n["mem"]["total_kib"] - n["mem"]["avail_kib"]
                       for n in live if "mem" in n)
        return {
            "ts": round(now, 3),
            "cluster": {
                "nodes_total": len(out),
                "nodes_live": len(live),
                "gpu_util_avg": round(sum(gpus) / len(gpus), 1) if gpus else None,
                "power_w_sum": round(sum(watts), 1) if watts else None,
                "mem_total_kib": mem_total or None,
                "mem_used_kib": mem_used if mem_total else None,
            },
            "nodes": out,
        }

    # ---- fan-out ------------------------------------------------------
    def broadcast_loop(self, interval=1.0):
        while not self._stopping.wait(interval):
            snap = self.snapshot()
            with self._lock:
                subs = list(self._subs)
            for q in subs:
                try:
                    q.put_nowait(snap)
                except queue.Full:
                    try:
                        q.get_nowait()
                    except queue.Empty:
                        pass
                    try:
                        q.put_nowait(snap)
                    except queue.Full:
                        pass


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "spark-monitor"

    def version_string(self):
        return self.server_version

    def log_message(self, fmt, *args):
        if self.server.verbose:
            sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    # ---- helpers ------------------------------------------------------
    def _cors(self):
        origin = self.headers.get("Origin")
        allowed = self.server.cors_origins
        if origin and origin in allowed:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Credentials", "true")
            self.send_header("Vary", "Origin")

    def _json(self, status, obj):
        body = json.dumps(obj, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def _event(self, name, obj):
        payload = json.dumps(obj, separators=(",", ":")).encode()
        self.wfile.write(b"event: " + name.encode() + b"\ndata: " + payload + b"\n\n")
        self.wfile.flush()

    def _check_token(self):
        expected = self.server.ingest_token
        if not expected:
            return True
        given = self.headers.get("X-Ingest-Token") or ""
        try:
            return hmac.compare_digest(given, expected)
        except TypeError:
            return False

    # ---- routes -------------------------------------------------------
    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers",
                         "Content-Type, X-Ingest-Token")
        self.send_header("Access-Control-Max-Age", "600")
        self.send_header("Content-Length", "0")
        self._cors()
        self.end_headers()

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/api/stream":
            return self._stream()
        if path == "/api/snapshot":
            return self._json(200, self.server.store.snapshot(history=True))
        if path == "/api/health":
            return self._json(200, {"ok": True,
                                    "uptime_s": round(time.time() - self.server.started, 1)})
        return self._static(path)

    def do_POST(self):
        if self.path.split("?", 1)[0] != "/api/ingest":
            return self._json(404, {"error": "not found"})

        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            return self._json(411, {"error": "content-length required"})
        if length < 2 or length > MAX_BODY:
            self.close_connection = True
            return self._json(413, {"error": "body size"})
        if not self._check_token():
            self.close_connection = True
            return self._json(401, {"error": "bad token"})

        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            return self._json(400, {"error": "invalid json"})

        try:
            status, body = self.server.store.ingest(payload)
        except ValueError as exc:
            # Validation failures are the client's fault: answer 400 instead of
            # letting the exception close the connection with no response.
            return self._json(400, {"error": str(exc)[:80]})
        return self._json(status, body)

    def _stream(self):
        store = self.server.store
        q = store.subscribe()
        if q is None:
            return self._json(503, {"error": "too many streams"})

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self._cors()
        self.end_headers()
        self.close_connection = True

        try:
            self._event("snapshot", store.snapshot(history=True))
            while not store.stopping:
                try:
                    snap = q.get(timeout=15.0)
                except queue.Empty:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                    continue
                if snap is None:
                    break
                self._event("snapshot", snap)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            store.unsubscribe(q)

    def _static(self, path):
        root = self.server.static_dir
        if not root:
            return self._json(404, {"error": "not found"})
        rel = "index.html" if path in ("", "/") else path.lstrip("/")
        target = os.path.normpath(os.path.join(root, rel))
        if not target.startswith(os.path.abspath(root) + os.sep):
            return self._json(403, {"error": "forbidden"})
        if not os.path.isfile(target):
            return self._json(404, {"error": "not found"})

        ctype = "text/html; charset=utf-8"
        if target.endswith(".js"):
            ctype = "application/javascript; charset=utf-8"
        elif target.endswith(".css"):
            ctype = "text/css; charset=utf-8"
        elif target.endswith(".json"):
            ctype = "application/json"

        with open(target, "rb") as fh:
            body = fh.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main(argv=None):
    ap = argparse.ArgumentParser(description="spark-monitor collector")
    ap.add_argument("--host", default="127.0.0.1",
                    help="bind address (keep loopback behind the tunnel)")
    ap.add_argument("--port", type=int, default=8787)
    ap.add_argument("--ingest-token", default=os.environ.get("SPARK_INGEST_TOKEN", ""))
    ap.add_argument("--static-dir", default=None,
                    help="serve web/ for local development")
    ap.add_argument("--cors-origin", action="append", default=[],
                    help="allowed browser origin (repeatable)")
    ap.add_argument("--node", action="append", default=[],
                    help="node allowlist (repeatable, real names)")
    ap.add_argument("--alias", action="append", default=[], metavar="REAL=SHOWN",
                    help="pin a node to a specific published name (repeatable)")
    ap.add_argument("--alias-file", default=None,
                    help="file of REAL=SHOWN lines, # comments allowed")
    ap.add_argument("--alias-state", default=None,
                    help="JSON file remembering auto-assigned pseudonyms")
    ap.add_argument("--pseudonym-prefix", default="spark-",
                    help="prefix for auto-assigned names (default spark-)")
    ap.add_argument("--no-obfuscate", action="store_true",
                    help="publish real hostnames; only for a private dashboard")
    ap.add_argument("--stale-after", type=float, default=4.0)
    ap.add_argument("--forget-after", type=float, default=3600.0,
                    help="drop a node that has not reported for this many seconds")
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args(argv)

    if not NODE_RE.fullmatch(args.pseudonym_prefix + "a"):
        raise SystemExit(f"bad pseudonym prefix {args.pseudonym_prefix!r}")

    aliases = load_aliases(args.alias, args.alias_file)
    naming = Naming(aliases=aliases, obfuscate=not args.no_obfuscate,
                    state_path=args.alias_state,
                    prefix=args.pseudonym_prefix)
    store = Store(stale_after=args.stale_after, allowed=args.node,
                  forget_after=args.forget_after, naming=naming)

    httpd = Server((args.host, args.port), Handler)
    httpd.store = store
    httpd.ingest_token = args.ingest_token
    httpd.cors_origins = set(args.cors_origin)
    httpd.static_dir = os.path.abspath(args.static_dir) if args.static_dir else None
    httpd.started = time.time()
    httpd.verbose = args.verbose

    threading.Thread(target=store.broadcast_loop, daemon=True).start()

    def shutdown(signum, frame):
        store.stop()
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)

    print(f"spark-monitor listening on {args.host}:{args.port}"
          f" (ingest auth: {'on' if args.ingest_token else 'OFF'}"
          f", naming: {naming.summary()})", flush=True)
    try:
        httpd.serve_forever(poll_interval=0.5)
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
