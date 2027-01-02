# spark-monitor

A 1 Hz resource monitor for a DGX Spark / GB10 cluster, equivalent to the NVIDIA
Sync Resource Monitor but viewable from any browser. Static front-end on S3,
backend on a separate host that has **no SSH access to the cluster**, updates
pushed over Server-Sent Events.

```
   spark-a / spark-b / spark-c       x86 LAN host (always on)
   (cluster nodes, one agent each)   192.168.1.x
        │                                 │
        │  push 1 Hz, ~1.5 KB/s           │
        └────────────────────────────────►┌───────────────────────┐
                                          │ collector :8787       │
                                          │ (LAN + loopback)      │
                                          │        │              │
                                          │        ▼              │
                                          │ cloudflared (out only)│
                                          └───────────┬───────────┘
                                                      │ tunnel
                                    api.spark.example.com (Access: Allow)
                                                      │
  browser ◄── app.spark.example.com ── CloudFront+OAC ── S3 ◄────┘
              (static HTML/JS, private bucket)      EventSource
```

![Component diagram: agents, collector, tunnel, Cloudflare Access, S3 and
CloudFront, with the single outbound crossing at the internet boundary](docs/architecture.svg)

Three properties fall out of this shape:

1. **No inbound ports anywhere.** Nodes dial the collector over the LAN; the
   collector host dials out to Cloudflare; only Cloudflare's edge accepts
   connections from the internet.
2. **The backend cannot reach the cluster.** It holds no SSH keys and no cluster
   credentials. Node tokens are write-only: a stolen one can inject fake samples
   for one node, nothing else.
3. **The front-end is disposable static code.** No secret ever ships to the
   browser, and the bucket is not publicly readable.

Full component diagram, endpoint table and trust boundaries:
[`docs/architecture.svg`](docs/architecture.svg) (open in a browser) and
[`docs/architecture.md`](docs/architecture.md).

## Why the collector lives off the cluster

The collector itself is cheap (25.8 MB RSS, 0.2 % CPU) but it does not belong on
a machine that is also doing GPU work: it holds the only listening socket, the
SSE fan-out threads and the ring buffers, and it would restart every time that
node is rebooted for a workload. Moving it to an always-on x86 box decouples the
dashboard's uptime from the cluster's.

The real per-node cost is the **agent**, not the collector, and it used to be one
`nvidia-smi` spawn per node per second (~30 ms of CPU and a 21 MB exec each time).
The agent now keeps a single `nvidia-smi -l 1` process alive and reads its last
line, which measured 0.07 s vs 0.32 s of CPU over 10 s — about 4.5× less, and no
repeated 21 MB process. `--no-gpu-loop` restores the old behaviour.

---

## Why static S3 + CloudFront + OAC

The front-end is four small files (`index.html`, `app.js`, `app.css` and a
generated `config.js`), so
caching and hosting cost nothing. The real question is how the browser reaches
the API without weakening the security model.

| Option | Verdict |
| --- | --- |
| **S3 (private) + CloudFront + OAC** | **Chosen.** TLS end to end, bucket cannot be read directly, no IP of yours anywhere, immutable caching for assets, `ResponseHeadersPolicy` for CSP/HSTS. |
| S3 website endpoint behind Cloudflare "Flexible" | Rejected: Cloudflare→origin would be plaintext HTTP, so anything on that hop could rewrite the JS that runs in your authenticated page. |
| S3 + CloudFront + Cloudflare in front | Works, but a second CDN hop buys nothing here: S3/CloudFront exposes no home IP, and Cloudflare is already the only path to the API. |
| Cloudflare Worker doing path routing (single origin) | Genuinely nice UX (no CORS) but adds a component plus a secret to manage. Keep as an upgrade path if cross-origin ever becomes annoying. |

`app.spark.example.com` and `api.spark.example.com` are **same-site** (one
registrable domain), so the Cloudflare Access cookie is sent on cross-origin
`EventSource` requests with `withCredentials`, and the auth boundary stays where
it belongs — on the API. The static page is public *code*; the data is not.

One-time UX cost: the browser needs an Access session on the API hostname, so
the page links to `https://api.spark.example.com/api/snapshot` — open it once,
authenticate, and the live stream then works indefinitely (until the Access
session expires).

## Trust boundaries

| Boundary | What crosses it | Control |
| --- | --- | --- |
| node → Cloudflare → collector | metrics JSON, 1 Hz | service token (Access Service Auth) **plus** `X-Ingest-Token` |
| browser → Cloudflare → collector | SSE stream | Access Allow policy (SSO / one-time PIN), CORS allowlist |
| browser → CloudFront → S3 | static files | OAC, private bucket, public access block |
| collector → cluster | nothing | no route, no keys, no client |

Hardening already applied in code:

- strict schema validation on ingest; unknown fields dropped, no strings
  interpreted as paths or commands, 32 KB cap, per-node rate limit, node
  allowlist, monotonic `seq` + `boot_id` replay rejection;
- bounded in-memory ring buffer (300 samples/node, 32 nodes max), **no telemetry
  on disk** — restart loses history by design; the only file written is the
  real-name → pseudonym map, which carries neither metrics nor secrets;
- published names are pseudonyms assigned by the collector, so a real hostname
  cannot reach the browser or a screenshot;
- staleness derived from *receipt* time, so node clock skew cannot fake liveness;
- stdlib-only Python on both ends: no pip dependencies, no supply chain.

### What each node reports (1 Hz)

| Resource | Source | Notes |
| --- | --- | --- |
| GPU utilisation, SM clock, pstate | `nvidia-smi` | `memory.used` is `N/A` on GB10 |
| GPU temperature / power draw | `nvidia-smi` | device-level, not chassis input power |
| CPU total + per-core | `/proc/stat` deltas | 20 Arm cores, hover a bar for the value |
| Load average | `os.getloadavg()` | 1-minute |
| Unified memory used / total | `/proc/meminfo` | one pool shared by CPU and GPU |
| Disk used / total | `statvfs("/")` | NVMe root |
| SoC temperature | hottest ACPI thermal zone | labelled `soc` |
| Per-link throughput, state, speed | `/proc/net/dev`, `/sys/class/net` | 4× 200 Gb ConnectX-7 plus Wi-Fi |

## Node names and panels

Every node gets its own panel, ordered by its published label: `spark-a`,
`spark-b`, … `spark-z`, `spark-aa`. The layout uses one column per panel and
scrolls sideways rather than stacking, so the whole cluster stays on one row at
any window size.

Those labels are pseudonyms the collector assigns at ingest:

| Situation | Published as |
| --- | --- |
| first node to report after a fresh start | `spark-a` |
| each further new node | `spark-b`, `spark-c`, … `spark-d` onward |
| node pinned with `SPARK_ALIASES` / `--alias` | the pinned label |
| `SPARK_NO_OBFUSCATE=1` / `--no-obfuscate` | the real hostname — private dashboards only |

This is on by default because a DGX Spark hostname is derived from its hardware
address: it pins a panel to a physical machine and survives reboots, which is
exactly what you do not want in a screenshot, a demo stream or a public link.
The browser, the SSE stream and the JSON API only ever carry pseudonyms;
`boot_id` and `session` are dropped for the same reason (they exist only for
replay detection). Real hostnames are still what agents authenticate with, so
`SPARK_NODES` keeps working unchanged.

The mapping is the collector's only on-disk state
(`/var/lib/spark-monitor/aliases.json` under systemd, via `StateDirectory`;
`SPARK_ALIAS_STATE` elsewhere). It is a plain
`{"nodes": {"real-host": "spark-a"}}` object with no telemetry and no secrets.
Consequences worth knowing:

- **Lost state file → letters reassign** in the order nodes next report. Pin the
  important ones with `SPARK_ALIASES` if a panel must stay tied to one machine.
- **Labels are not recycled**: a node that has been silent for an hour leaves
  the dashboard, but its letter stays reserved, so panels do not swap
  identities mid-session.
- **Existing panels keep their letter** when a new node joins; it takes the next
  free one.
- A node whose real name is itself `spark-b` still works: the manager skips
  labels that are in use, so two machines can never share a published name.

Check it per change:

```bash
python3 tools/test_collector.py                                   # 19 checks
curl -s localhost:8787/api/snapshot | grep -c '"node":"node-1"'   # expect 0
```

## Local quick start

```bash
cd ~/opencode/spark-monitor
./scripts/dev.sh                 # collector + this machine's real agent
# open http://127.0.0.1:8787/ — this machine appears as spark-a
```

To view from another machine on the LAN:

```bash
HOST=0.0.0.0 PORT=8787 ./scripts/dev.sh
# then open http://<this-host-ip>:8787/
```

Three synthetic nodes, useful for checking the panel layout and ordering:

```bash
python3 tools/fake_nodes.py --nodes 3 --token dev-token
# panels appear as spark-a, spark-b, spark-c, whatever the fake names are
```

Or keep it on loopback and add an NVIDIA Sync **Custom App** on port 8787
(`ExecStart`-style script: `exec python3 ~/opencode/spark-monitor/collector/app.py --port 8787 --static-dir ~/opencode/spark-monitor/web`) —
Sync tunnels it to `localhost:8787` on your laptop with no LAN exposure.

## Deploy

Three machines, three roles: the **collector** on an always-on x86 LAN host, an
**agent** on each cluster node, and **S3 + CloudFront** for the static page.
`deploy/install.sh` is idempotent, so upgrading is just re-running it.

### 1. Collector host (x86, always on, on the same LAN as the nodes)

Copy the repo to the machine, then:

```bash
sudo ./deploy/install.sh collector
```

That creates the `spark` system user, installs `/opt/spark-monitor`, generates
`/etc/spark-monitor/collector.env` (mode 0640, group `spark`) and enables
`spark-collector.service` with a hardened unit (`ProtectSystem=strict`,
`PrivateDevices`, `@system-service` syscall filter, `Capabilities=` empty).

Edit the env file — this is the only place the token exists:

```bash
sudoedit /etc/spark-monitor/collector.env
```

```ini
SPARK_BIND=0.0.0.0                     # loopback only if agents are co-located
SPARK_PORT=8787
SPARK_INGEST_TOKEN=<64 hex chars>       # agents must send this
SPARK_CORS_ORIGIN=https://app.spark.example.com
SPARK_NODES="node-1 node-2 node-3"                              # real hostnames
SPARK_ALIAS_STATE=/var/lib/spark-monitor/aliases.json           # label memory
#SPARK_ALIASES="node-1=spark-a node-2=spark-b node-3=spark-c"   # optional pins
```

Then restart and prove it:

```bash
sudo systemctl restart spark-collector
curl -s localhost:8787/api/health
```

Every node is published under a pseudonym — `spark-a`, `spark-b`, `spark-c`, …
in the order the nodes first report — so the dashboard and its JSON API are safe
to screenshot, stream or share publicly. The real hostnames stay on the
collector (still required by `SPARK_NODES`), never leave it, and the mapping is
kept in `SPARK_ALIAS_STATE` so a restart resumes the same letters instead of
renumbering the cluster. Details and failure modes: [Node names and
panels](#node-names-and-panels).

Restrict the port to your LAN, so the only non-loopback reachable service on
this host is the collector and only from your subnet:

```bash
sudo ufw allow from 192.168.1.0/24 to any port 8787 proto tcp
sudo ufw deny 8787/tcp
```

`PrivateDevices=yes` means the collector cannot touch the GPU even if asked —
that is the point: it is a relay, not a monitored node.

### 2. Each cluster node

```bash
sudo ./deploy/install.sh agent
sudoedit /etc/spark-monitor/agent.env
```

```ini
SPARK_COLLECTOR_URL=http://192.168.1.50:8787/api/ingest   # collector's LAN IP
SPARK_INGEST_TOKEN=<same value as the collector>
```

```bash
sudo systemctl restart spark-agent
journalctl -u spark-agent -n 20 --no-pager
```

Nodes talk **HTTP over the LAN**, not through Cloudflare: the payload never
leaves your network, so there is nothing to protect in transit there, and the
ingest hostname stays reserved for off-LAN or relocated agents.

`spark-agent.service` deliberately omits `PrivateDevices` and the syscall
filter — `nvidia-smi` needs `/dev/nvidiactl` and issues driver ioctls.

### 3. Cloudflare Tunnel (on the collector host)

```bash
cloudflared tunnel login
cloudflared tunnel create spark-monitor
cloudflared tunnel route dns spark-monitor api.spark.example.com
cloudflared tunnel route dns spark-monitor ingest.spark.example.com
sudo install -m 0644 edge/config.yml /etc/cloudflared/config.yml
sudo cloudflared service install
```

The packaged service runs `cloudflared` as its own unprivileged user with the
tunnel token, so there is no long-lived credential file to protect beyond
`/etc/cloudflared/`.

Access, in this order:

1. `api.spark.example.com` — application, **Allow** policy for your email,
   one-time PIN (or SSO).
2. `ingest.spark.example.com` — application, **Service Auth** policy bound to a
   service token you create under *Service credentials*.
3. Turn on **Strict service token authentication**
   (Zero Trust → Access settings) so machine requests get `401`, not a login
   redirect.
4. Enable **Protect with Access** on both tunnel routes.

### 4. S3 + CloudFront

```bash
BUCKET=spark-monitor-web
aws s3api create-bucket --bucket "$BUCKET" --region us-east-1
aws s3api put-public-access-block --bucket "$BUCKET" \
  --public-access-block-configuration \
  BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
# Create the distribution with OAC in the console, then paste the policy:
sed -e "s/BUCKET_NAME/$BUCKET/" -e "s/ACCOUNT_ID/<acct>/" \
    -e "s/DISTRIBUTION_ID/<dist>/" deploy/bucket-policy.json > /tmp/policy.json
aws s3api put-bucket-policy --bucket "$BUCKET" --policy file:///tmp/policy.json

aws cloudfront create-response-headers-policy --response-headers-policy file://deploy/response-headers.json

./deploy/s3-sync.sh "$BUCKET" https://api.spark.example.com
```

Set the distribution's default root object to `index.html`, attach the response
headers policy, and invalidate after publishing:

```bash
aws cloudfront create-invalidation --distribution-id <dist> --paths /index.html /config.js
```

The meta CSP in `index.html` is a fallback for local dev. The CloudFront policy
above is the authoritative one — tighten `connect-src` there, not in the page.

### 5. Verify end to end

```bash
# on the collector: all three nodes, fresh samples
curl -s localhost:8787/api/snapshot | python3 -m json.tool | head -20

# from anywhere: the API is reachable only through Access
curl -s -o /dev/null -w '%{http_code}\n' https://api.spark.example.com/api/snapshot   # 302/401
```

Open `https://app.spark.example.com/`. The footer links to the API; open that
once to establish the Access session, and the stream connects. If it shows
`3/3` but the panels are stale, the tunnel is up but the collectors' `--node`
allowlist or `SPARK_INGEST_TOKEN` does not match the agents.

## Operational notes

- **Memory is shown in GB (binary, i.e. GiB)** as `used / total`, per node and
  summed in the header. A 128 GB GB10 configuration reports ~121.7 GB usable,
  since some of the unified pool is reserved. Switch `gib()` in `web/app.js` to
  `/ 1e6` if you prefer decimal GB (`free -H` style).
- **Disk figures follow `df`.** `used` is total minus free, where free includes
  the 5 % ext4 reserves for root, and the percentage is
  `used / (used + available)` — so the panel and `df` agree instead of the
  reserve showing up as ~200 GB of phantom usage. The section tooltip shows the
  space actually writable by the agent's user.
- **Temperatures** are graphed, not just counted: each panel plots GPU and SoC
  °C over the last 2 minutes on an axis that adapts to what that node actually
  reports, with a live marker on the newest sample. The legend under the chart
  shows the current reading and the all-time `min–max` the collector has seen
  for that node. Extrema live in memory alongside the ring buffer, so they
  reset when the collector restarts — same rule as history, and the reason no
  telemetry ever reaches disk. GPU utilisation moved out of the chart into the
  panel's stat row, so the wide green number is usage and the chart is purely
  thermal.
- **Stale nodes** stay on the dashboard with an amber border after 4 missed
  samples, mirroring Sync's "Telemetry Unavailable" behaviour. History gaps are
  never interpolated.
- **VRAM is absent on purpose.** GB10 uses unified memory; `nvidia-smi` reports
  `N/A` for framebuffer usage, so the card shows a single memory figure.
- **Cost**: S3 + CloudFront for two small objects is cents per month at any
  realistic traffic; Cloudflare Zero Trust is free up to 50 users; the collector
  uses ~30 MB RAM.
- **Bandwidth**: one SSE connection per tab carries ~2–8 KB/s for 8 nodes,
  independent of viewer count (the fan-out is server-side, one sample per
  second total).

## Deliberate limits

- No historical retention, no alerting, no on-demand probing of nodes — anything
  that needs to *ask* the cluster would reintroduce the access path we removed.
- No write path: the collector accepts only metrics-shaped JSON and stores
  nothing durable, so it is not a useful pivot even if compromised.
- If you later need history or alerts, add Prometheus + `dcgm-exporter` on the
  nodes rather than growing this service.
