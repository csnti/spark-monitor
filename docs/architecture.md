# spark-monitor architecture

![component diagram](architecture.svg)

Open `architecture.svg` in a browser for the full picture; this file is the
same thing in text form plus the detail the drawing leaves out.

## In one sentence

Three agents **push** samples to one collector; the collector **serves** them
through a single **outbound** tunnel; the page itself is static files on S3
behind CloudFront.

```
  CLUSTER NODES (3)                  COLLECTOR HOST (x86, always on)
  ┌───────────────────────┐         ┌───────────────────────────────────────┐
  │ spark-a               │         │  127.0.0.1:8787   ← cloudflared       │
  │ spark-b               │  POST   │  192.168.1.x:8787 ← agents            │
  │ spark-c               │ ──────► │                                       │
  │                       │  1 Hz   │  ┌─────────────────────────────────┐  │
  │ agent spark_push.py   │  1.5KB  │  │ POST /api/ingest   token+allow  │  │
  └───────────────────────┘         │  ├─────────────────────────────────┤  │
        reads /proc /sys             │  │ ring buffer  300/node, RAM only │  │
        nvidia-smi                   │  ├─────────────────────────────────┤  │
        never listens                │  │ GET /api/stream   SSE, 1 Hz     │  │
                                     │  │ GET /api/snapshot one JSON doc  │  │
                                     │  │ GET /api/health   uptime only   │  │
                                     │  └─────────────────────────────────┘  │
                                     └───────────────┬───────────────────────┘
                                                     │ cloudflared, outbound only
                                    ═════════════════╪═══════════════════════
                                       internet      │  (nothing listens here)
                                                     ▼
                                     ┌───────────────────────────┐
                                     │ Cloudflare edge           │
                                     │ api.spark.example.com     │
                                     │ Access: SSO / one-time PIN│
                                     └───────────┬───────────────┘
                                                 │ SSE over TLS
                                     ┌───────────▼───────────────┐     ┌──────────────────┐
                                     │ browser: app.js           │◄────│ S3 + CloudFront  │
                                     │ EventSource, 1 panel/node  │     │ app.spark...     │
                                     └───────────────────────────┘     │ private + OAC    │
                                                                       └──────────────────┘
```

## Components

| # | Component | Runs on | Job | Listens on | Connects out to |
| --- | --- | --- | --- | --- | --- |
| 1 | `agent/spark_push.py` | each cluster node | sample CPU, memory, disk, per-link network, GPU once a second and POST it | nothing | collector, over the LAN |
| 2 | `collector/app.py` | x86 Linux host | validate, rename to a pseudonym, buffer, fan out | `:8787` on LAN + loopback | nothing |
| 3 | `cloudflared` | same x86 host | hold outbound tunnel to Cloudflare | nothing | Cloudflare edge, 443 |
| 4 | Cloudflare Access | Cloudflare edge | authenticate the browser, gate ingest | 443 | collector via tunnel |
| 5 | S3 + CloudFront + OAC | AWS | serve `index.html`, `app.js`, `app.css`, `config.js` | 443 | — |
| 6 | browser | your laptop | open one SSE stream, render one panel per node | — | API via Cloudflare, assets via CloudFront |

## API surface

| Method | Path | Who may call it | Auth | Body |
| --- | --- | --- | --- | --- |
| `POST` | `/api/ingest` | agents | `X-Ingest-Token` + node allowlist (+ Cloudflare service token if it crosses the internet) | one sample, ≤ 32 KB |
| `GET` | `/api/stream` | the dashboard | Cloudflare Access session | — |
| `GET` | `/api/snapshot` | the dashboard | Cloudflare Access session | — |
| `GET` | `/api/health` | anyone who can reach the port | none — uptime only, no telemetry | — |

`/api/health` is deliberately unauthenticated and deliberately boring. On the
LAN port it is readable without a token; it exposes nothing but an uptime.

## One second in the life of a sample

1. Each agent reads `/proc/stat`, `/proc/meminfo`, `/proc/net/dev`,
   `/sys/class/net/*`, `/sys/class/thermal/*` and one persistent `nvidia-smi`.
2. It POSTs one JSON object to `http://<collector>:8787/api/ingest`.
3. The collector checks the token, the node allowlist, the per-node rate limit
   and the sequence number, then replaces the real hostname with its published
   pseudonym (`spark-a`, `spark-b`, …) and drops `boot_id`/`session`. The
   real-name → pseudonym map is the collector's only file on disk; telemetry
   itself stays in RAM.
4. The sample lands in that node's ring buffer (300 samples, in RAM only) and
   updates the node's all-time GPU/SoC temperature extrema, which the panels
   print next to the 2-minute temperature chart.
5. Every second the collector fans the merged snapshot out to every open SSE
   stream; each browser renders it.

## Trust boundaries

| Boundary | What crosses | Control |
| --- | --- | --- |
| node → collector | metrics JSON | ingest token + allowlist + rate limit + replay check |
| browser → Cloudflare → collector | SSE | Cloudflare Access (SSO / one-time PIN), CORS allowlist |
| cloudflared → Cloudflare | one outbound TLS/QUIC connection | tunnel token, no inbound port, no DNS A record |
| browser → CloudFront → S3 | static files | OAC, private bucket, public access block |
| collector → browser | metrics under pseudonyms (`spark-a`, …) | real hostnames and `boot_id`/`session` never published |
| collector → cluster | nothing | no SSH keys, no cluster credentials |

## Deployment status

The design above is what `deploy/install.sh` sets up. The collector and the
agents are plain processes: unless you install the systemd units, they stop when
their host reboots. Nothing in this repository is enabled by default.
