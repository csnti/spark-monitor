#!/usr/bin/env python3
"""Generate docs/architecture.svg.

Kept in the repo so the diagram can be regenerated instead of hand-edited.
Coordinates are deliberate: this is a layout, not a graph engine.

    python3 tools/make-diagram.py
"""

import pathlib

W, H = 1520, 900
BG = "#ffffff"
INK = "#111827"
DIM = "#6b7280"
LINE = "#cbd5e1"
HOME = "#f8fafc"

parts = []
add = parts.append


def esc(s):
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def label(x, y, text, size=12, color=DIM, weight="400", anchor="start"):
    add(f'<text x="{x}" y="{y}" font-size="{size}" fill="{color}" '
        f'font-weight="{weight}" text-anchor="{anchor}">{esc(text)}</text>')


def box(x, y, w, h, title, lines=(), stroke=LINE, fill=HOME,
        title_size=15, accent=None):
    add(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="10" '
        f'fill="{fill}" stroke="{stroke}" stroke-width="1.5"/>')
    if accent:
        add(f'<rect x="{x}" y="{y}" width="5" height="{h}" rx="2.5" '
            f'fill="{accent}"/>')
    label(x + 18, y + 28, title, title_size, INK, "600")
    ty = y + 50
    for line in lines:
        label(x + 18, ty, line, 12.5)
        ty += 19


def arrow(x1, y1, x2, y2, label_text=None, color="#475569"):
    add(f'<line x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" stroke="{color}" '
        f'stroke-width="1.8" marker-end="url(#head)"/>')
    if label_text:
        label((x1 + x2) / 2, (y1 + y2) / 2 - 8, label_text, 11.5,
              anchor="middle")


add(f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" '
    f'viewBox="0 0 {W} {H}" font-family="ui-sans-serif, -apple-system, '
    f'Segoe UI, Roboto, Helvetica, Arial, sans-serif">')
add('<defs><marker id="head" viewBox="0 0 10 10" refX="9" refY="5" '
    'markerWidth="7" markerHeight="7" orient="auto-start-reverse">'
    '<path d="M 0 0 L 10 5 L 0 10 z" fill="#475569"/></marker></defs>')
add(f'<rect width="{W}" height="{H}" fill="{BG}"/>')

# ---- header -------------------------------------------------------------
label(44, 44, "spark-monitor  ·  components and data flow", 22, INK, "700")
label(44, 68, "1 Hz telemetry, push-only: nothing on the cluster or the "
              "collector accepts a connection from the internet.", 13)

# ---- cluster nodes ------------------------------------------------------
label(44, 112, "CLUSTER NODES  ·  one agent each", 11, DIM, "700")
node_names = ["spark-a", "spark-b", "spark-c"]
node_boxes = []
for i, name in enumerate(node_names):
    y = 126 + i * 120
    box(44, y, 300, 104, name,
        ["agent  spark_push.py", "DGX Spark · GB10"],
        accent="#76b900")
    node_boxes.append(y)

label(44, 500, "Each agent samples CPU, memory, disk, network and GPU", 11.5)
label(44, 518, "once a second, then POSTs. It never listens.", 11.5)

# ---- collector ----------------------------------------------------------
CX, CY, CW, CH = 430, 126, 460, 500
box(CX, CY, CW, CH, "Collector host  ·  x86 Linux  ·  always on",
    stroke="#94a3b8", fill="#f1f5f9")
label(CX + 18, CY + 52,
      "192.168.1.x  (LAN for agents)   ·   127.0.0.1:8787 (tunnel)", 11.5)

rows = [
    ("POST /api/ingest", "token  ·  allowlist  ·  replay check  ·  pseudonym"),
    ("ring buffer", "300 samples per node, RAM only, no database"),
    ("GET /api/stream", "Server-Sent Events, one frame per second"),
    ("GET /api/snapshot", "the same payload as one JSON document"),
    ("GET /api/health", "uptime only, no telemetry"),
]
for i, (title, sub) in enumerate(rows):
    y = CY + 76 + i * 66
    add(f'<rect x="{CX + 18}" y="{y}" width="{CW - 36}" height="54" rx="7" '
        f'fill="#ffffff" stroke="{LINE}"/>')
    label(CX + 32, y + 22, title, 13, INK, "600")
    label(CX + 32, y + 40, sub, 11.5)

label(CX + 18, CY + 420, "Holds no credentials and writes nothing to disk:", 11.5)
label(CX + 18, CY + 438, "a compromise can serve wrong numbers, not persist.", 11.5)

# ---- cloudflared --------------------------------------------------------
box(930, 190, 196, 104, "cloudflared",
    ["outbound QUIC only", "no listening port"],
    stroke="#94a3b8", accent="#2563eb")

# ---- cloudflare ---------------------------------------------------------
box(1180, 150, 300, 150, "Cloudflare edge",
    ["api.spark.example.com", "Access: SSO / one-time PIN", "TLS terminates here"],
    stroke="#94a3b8", accent="#f59e0b")

# ---- browser ------------------------------------------------------------
box(1180, 330, 300, 150, "Your browser",
    ["EventSource keeps SSE open", "renders 3 panels at 1 Hz"],
    stroke="#94a3b8", accent="#b98bff")

# ---- static front-end ---------------------------------------------------
box(1180, 510, 300, 170, "S3 + CloudFront",
    ["app.spark.example.com", "private bucket, read via OAC",
     "index.html · app.js · app.css"],
    stroke="#94a3b8", accent="#45b1e8")

# ---- arrows -------------------------------------------------------------
for y in node_boxes:
    arrow(344, y + 52, CX - 12, y + 52)
label(350, 148, "HTTP POST", 10.5)
label(350, 164, "1 Hz · 1.5 KB/s", 10.5)

arrow(CX + CW + 6, 242, 930, 242)
arrow(1126, 242, 1180, 225)
label(1153, 208, "tunnel", 11, anchor="middle")
arrow(1330, 300, 1330, 330)
label(1338, 320, "SSE over TLS", 11)
arrow(1330, 510, 1330, 480)
label(1338, 500, "static files", 11)

# ---- boundary -----------------------------------------------------------
add('<line x1="1150" y1="96" x2="1150" y2="700" stroke="#e2e8f0" '
    'stroke-width="2" stroke-dasharray="8 6"/>')
label(1150, 712, "internet boundary · no inbound port", 10.5, "#9ca3af",
      anchor="middle")

# ---- footnote -----------------------------------------------------------
add(f'<rect x="44" y="726" width="1436" height="122" rx="10" '
    f'fill="#fffbeb" stroke="#fcd34d"/>')
label(64, 752, "Reading the diagram", 13, "#92400e", "700")
label(64, 776, "The only crossing of the internet boundary is the outbound "
               "tunnel: the collector host never accepts an inbound connection.",
      12.5, "#92400e")
label(64, 798, "Agents push to the collector over the LAN; the browser pulls "
               "assets from CloudFront and a single SSE stream through "
               "Cloudflare Access.", 12.5, "#92400e")
label(64, 826, "The browser only ever sees spark-a / spark-b / spark-c. "
               "Real hostnames stay on the collector, which publishes pseudonyms.",
      12.5, "#92400e")

add("</svg>")

out = pathlib.Path(__file__).resolve().parent.parent / "docs" / "architecture.svg"
out.parent.mkdir(parents=True, exist_ok=True)
out.write_text("\n".join(parts))
print(f"wrote {out}")
