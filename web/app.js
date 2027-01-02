/* Spark cluster dashboard. External file so the page can keep
   script-src 'self' with no 'unsafe-inline'. */
(function () {
  "use strict";

  var CFG = window.SPARK_CONFIG || {};
  var API = String(CFG.apiBase || "").replace(/\/+$/, "");
  var STREAM = API + "/api/stream";
  var SIGNIN = API ? API + "/api/snapshot" : "";

  var grid = document.getElementById("grid");
  var empty = document.getElementById("empty");
  var statusEl = document.getElementById("status");
  var statusText = statusEl.querySelector("span");
  var footEl = document.getElementById("foot-note");
  var cards = new Map();
  var lastTs = 0;
  var MAX_POINTS = 120;

  // One panel per node, ordered by the collector's published pseudonym:
  // spark-a, spark-b, … spark-z, spark-aa. This file is served publicly from
  // CloudFront, so no real node name may appear here — the browser only ever
  // receives pseudonyms. Names outside that pattern sort last, alphabetically,
  // so a hand-pinned label cannot push the cluster out of order.
  function pseudonymRank(name) {
    var m = /^spark-([a-z]+)$/.exec(String(name));
    if (!m) return 0;
    var n = 0;
    for (var i = 0; i < m[1].length; i++) {
      n = n * 26 + (m[1].charCodeAt(i) - 96);
    }
    return n;
  }

  var COLOR = { gpu: "#76b900", cpu: "#45b1e8", mem: "#b98bff", soc: "#f0a33c" };
  var TEMP_LO = 20;      // hard floor for the temperature axis, °C
  var TEMP_HI = 100;     // hard ceiling, °C

  // The temperature axis adapts to what the node has actually reported, padded
  // and snapped to 5 °C, so a 57–72 °C band is legible instead of a flat line
  // near the bottom of a fixed 20–100 °C scale. Cross-node comparison is served
  // by the numbers in the legend.
  function tempBounds(series) {
    var vals = [];
    series.forEach(function (s) { vals = vals.concat(s.values || []); });
    if (!vals.length) return [TEMP_LO, TEMP_HI];
    var lo = Math.min.apply(null, vals);
    var hi = Math.max.apply(null, vals);
    lo = Math.max(TEMP_LO, Math.floor((lo - 4) / 5) * 5);
    hi = Math.min(TEMP_HI, Math.ceil((hi + 4) / 5) * 5);
    if (hi - lo < 20) hi = Math.min(TEMP_HI, lo + 20);
    if (hi - lo < 20) lo = Math.max(TEMP_LO, hi - 20);
    return [lo, hi];
  }

  function setStatus(kind, text) {
    statusEl.className = "status" + (kind ? " " + kind : "");
    statusText.textContent = text;
  }

  function fmtPct(v) {
    return v === null || v === undefined ? "–" : Math.round(v) + "%";
  }

  function fmtNum(v, digits, unit) {
    return v === null || v === undefined ? "–" : v.toFixed(digits) + unit;
  }

  // /proc/meminfo is in KiB; browsers and the DGX spec sheet both say "GB",
  // so use binary units (GiB) and label them GB, like `free -g`.
  function gib(kib) { return kib / 1048576; }

  function fmtGib(kib, digits) {
    return kib === null || kib === undefined ? "–" : gib(kib).toFixed(digits) + " GB";
  }

  function fmtTB(bytes) {
    return bytes === null || bytes === undefined
      ? "–" : (bytes / 1099511627776).toFixed(2) + " TB";
  }

  function fmtRate(mbps) {
    if (mbps === null || mbps === undefined) return "–";
    if (mbps >= 1000) return (mbps / 1000).toFixed(2) + " Gb/s";
    return mbps.toFixed(mbps < 10 ? 2 : 1) + " Mb/s";
  }

  function drawChart(canvas, series, lo, hi, unit, fill) {
    var dpr = window.devicePixelRatio || 1;
    var w = canvas.clientWidth || 200;
    var h = canvas.clientHeight || 112;
    if (canvas.width !== Math.round(w * dpr) || canvas.height !== Math.round(h * dpr)) {
      canvas.width = Math.round(w * dpr);
      canvas.height = Math.round(h * dpr);
    }
    var ctx = canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);

    // Reference grid at quarter steps between the axis limits.
    ctx.strokeStyle = "rgba(255,255,255,.055)";
    ctx.lineWidth = 1;
    [0, 0.25, 0.5, 0.75, 1].forEach(function (f) {
      var gy = Math.round(h - 1 - f * (h - 6)) + 0.5;
      ctx.beginPath();
      ctx.moveTo(0, gy);
      ctx.lineTo(w, gy);
      ctx.stroke();
    });

    ctx.fillStyle = "rgba(139,152,169,.65)";
    ctx.font = "9px ui-sans-serif, system-ui, sans-serif";
    ctx.textAlign = "left";
    ctx.fillText(hi + unit, 2, 9);
    ctx.fillText(lo + unit, 2, h - 2);
    ctx.textAlign = "right";
    ctx.fillText("2 min", w - 2, h - 2);

    var pad = 4;
    var span = (hi - lo) || 1;
    var yOf = function (v) {
      var clamped = Math.max(0, Math.min(1, (v - lo) / span));
      return h - pad - clamped * (h - 2 * pad - 2);
    };

    series.forEach(function (s) {
      var values = s.values || [];
      if (!values.length) return;
      var step = w / Math.max(1, values.length - 1);
      var i, px, py;

      if (fill) {
        ctx.beginPath();
        for (i = 0; i < values.length; i++) {
          px = i * step; py = yOf(values[i]);
          if (i === 0) ctx.moveTo(px, py); else ctx.lineTo(px, py);
        }
        ctx.lineTo(w, h - pad);
        ctx.lineTo(0, h - pad);
        ctx.closePath();
        ctx.fillStyle = s.color + "1f";
        ctx.fill();
      }

      ctx.beginPath();
      for (i = 0; i < values.length; i++) {
        px = i * step; py = yOf(values[i]);
        if (i === 0) ctx.moveTo(px, py); else ctx.lineTo(px, py);
      }
      ctx.strokeStyle = s.color;
      ctx.lineWidth = 1.6;
      ctx.lineJoin = "round";
      ctx.stroke();

      // Live-feed marker: the newest sample, so the current value is visible
      // even when the line is flat.
      ctx.beginPath();
      ctx.arc((values.length - 1) * step, yOf(values[values.length - 1]), 2.6, 0, Math.PI * 2);
      ctx.fillStyle = s.color;
      ctx.fill();
    });
  }

  function makeCard(name) {
    var el = document.createElement("article");
    el.className = "card";
    el.dataset.node = name;
    el.innerHTML =
      '<div class="card-head">' +
        '<div class="node-id"><span class="dot"></span><h2></h2></div>' +
        '<span class="age">–</span>' +
      '</div>' +
      '<div class="panel-body">' +
        '<div class="sec gpu-sec">' +
          '<div class="sec-head"><span>GPU</span><span class="gpu-sub">–</span></div>' +
          '<div class="gpu-stats">' +
            '<div class="stat"><b class="gpu-util">–</b><span>util</span></div>' +
            '<div class="stat"><b class="power">–</b><span>power</span></div>' +
          '</div>' +
          '<div class="chart-head"><span>temperature · °c</span></div>' +
          '<canvas class="spark" height="112"></canvas>' +
          '<div class="temp-legend">' +
            '<div class="trow"><i class="sw sw-gpu"></i><span class="t-name">GPU</span>' +
              '<b class="t-now gpu-t">–</b><span class="t-mm gpu-mm">–</span></div>' +
            '<div class="trow"><i class="sw sw-soc"></i><span class="t-name">SoC</span>' +
              '<b class="t-now soc-t">–</b><span class="t-mm soc-mm">–</span></div>' +
          '</div>' +
        '</div>' +
        '<div class="sec cpu-sec">' +
          '<div class="sec-head"><span>CPU</span><span class="cpu-sub">–</span></div>' +
          '<div class="bar"><i class="cpu-bar"></i></div>' +
          '<div class="cores"></div>' +
          '<canvas class="spark sm" height="44"></canvas>' +
        '</div>' +
        '<div class="sec">' +
          '<div class="sec-head"><span>Memory</span><span class="mem-val">–</span></div>' +
          '<div class="bar"><i class="mem-bar"></i></div>' +
        '</div>' +
        '<div class="sec">' +
          '<div class="sec-head"><span>Disk · root</span><span class="disk-val">–</span></div>' +
          '<div class="bar"><i class="disk-bar"></i></div>' +
        '</div>' +
        '<div class="sec">' +
          '<div class="sec-head"><span>Network</span><span class="net-sum">–</span></div>' +
          '<div class="net-rows"></div>' +
        '</div>' +
      '</div>';

    var refs = {
      el: el,
      name: el.querySelector("h2"),
      age: el.querySelector(".age"),
      gpuUtil: el.querySelector(".gpu-util"),
      gpuSub: el.querySelector(".gpu-sub"),
      gpuSpark: el.querySelector(".gpu-sec canvas"),
      power: el.querySelector(".power"),
      gpuT: el.querySelector(".gpu-t"),
      gpuMM: el.querySelector(".gpu-mm"),
      socT: el.querySelector(".soc-t"),
      socMM: el.querySelector(".soc-mm"),
      cpuSub: el.querySelector(".cpu-sub"),
      cpuBar: el.querySelector(".cpu-bar"),
      cpuSpark: el.querySelector(".cpu-sec canvas"),
      cores: el.querySelector(".cores"),
      memVal: el.querySelector(".mem-val"),
      memBar: el.querySelector(".mem-bar"),
      diskVal: el.querySelector(".disk-val"),
      diskBar: el.querySelector(".disk-bar"),
      netSum: el.querySelector(".net-sum"),
      netRows: el.querySelector(".net-rows"),
      hist: { gpu: [], cpu: [], gpuT: [], socT: [] },
      coreEls: []
    };
    refs.name.textContent = name;
    return refs;
  }

  function ensureCores(refs, count) {
    while (refs.coreEls.length < count) {
      var b = document.createElement("i");
      refs.cores.appendChild(b);
      refs.coreEls.push(b);
    }
  }

  function pushHist(arr, value) {
    if (typeof value !== "number" || !isFinite(value)) return arr;
    arr.push(value);
    if (arr.length > MAX_POINTS) arr.shift();
    return arr;
  }

  function updateNet(refs, node) {
    var rows = (node.net || []).filter(function (r) { return r.up; }).slice(0, 6);
    var rx = 0, tx = 0;
    rows.forEach(function (r) { rx += r.rx_mbps; tx += r.tx_mbps; });

    refs.netSum.textContent = rows.length
      ? "↓ " + fmtRate(rx) + "  ↑ " + fmtRate(tx)
      : "no links up";

    refs.netRows.textContent = "";
    rows.forEach(function (r) {
      var row = document.createElement("div");
      row.className = "net-row";

      var name = document.createElement("span");
      name.className = "if";
      name.textContent = r["if"];
      name.title = r.speed_mbps
        ? r["if"] + " · " + fmtRate(r.speed_mbps) + " link"
        : r["if"];

      var down = document.createElement("span");
      down.className = "down";
      down.textContent = "↓ " + fmtRate(r.rx_mbps);

      var up = document.createElement("span");
      up.className = "up";
      up.textContent = "↑ " + fmtRate(r.tx_mbps);

      row.appendChild(name);
      row.appendChild(down);
      row.appendChild(up);
      refs.netRows.appendChild(row);
    });
  }

  function updateCard(refs, node) {
    refs.el.classList.toggle("stale", !!node.stale);
    refs.age.textContent = node.stale ? "stale " + Math.round(node.age_s) + "s" : "live";

    if (node.gpu) {
      refs.gpuUtil.textContent = fmtPct(node.gpu.util);
      var gpuBits = [];
      if (node.gpu.pstate) gpuBits.push(node.gpu.pstate);
      if (node.gpu.sm_mhz) gpuBits.push(Math.round(node.gpu.sm_mhz) + " MHz");
      refs.gpuSub.textContent = gpuBits.length ? gpuBits.join(" · ") : "–";
      refs.power.textContent = fmtNum(node.gpu.power_w, 0, " W");
      pushHist(refs.hist.gpu, node.gpu.util);
      pushHist(refs.hist.gpuT, node.gpu.temp_c);
    } else {
      refs.gpuUtil.textContent = "n/a";
      refs.gpuSub.textContent = "no GPU";
      refs.power.textContent = "–";
    }

    // Temperatures: live value plus the all-time min/max the collector has
    // seen for this node since it started.
    pushHist(refs.hist.socT, node.temp_c);
    var temps = node.temps || {};
    refs.gpuT.textContent = fmtTemp(node.gpu && node.gpu.temp_c);
    refs.socT.textContent = fmtTemp(node.temp_c);
    refs.gpuMM.textContent = fmtRange(temps.gpu);
    refs.socMM.textContent = fmtRange(temps.soc);
    refs.gpuMM.title = refs.socMM.title =
      "all-time minimum and maximum since the collector started";

    if (node.cpu) {
      pushHist(refs.hist.cpu, node.cpu.total);
      refs.cpuSub.textContent = fmtPct(node.cpu.total) +
        (node.cpu.load1 !== undefined ? " · load " + node.cpu.load1.toFixed(2) : "");
      refs.cpuBar.style.width = Math.max(1, node.cpu.total) + "%";

      var cores = node.cpu.per_core || [];
      ensureCores(refs, cores.length);
      for (var i = 0; i < refs.coreEls.length; i++) {
        var v = cores[i];
        refs.coreEls[i].style.height =
          (v === undefined ? 1 : Math.max(1, Math.round(v / 100 * 20))) + "px";
        refs.coreEls[i].style.opacity = v === undefined ? "0.15" : "0.85";
        refs.coreEls[i].title = v === undefined ? "" : "cpu" + i + " · " + v.toFixed(0) + "%";
      }
    }

    if (node.mem) {
      var usedKib = node.mem.total_kib - node.mem.avail_kib;
      refs.memVal.textContent = fmtGib(usedKib, 1) + " / " +
        fmtGib(node.mem.total_kib, 1) + " · " + fmtPct(node.mem.used_pct);
      refs.memBar.style.width = Math.max(1, node.mem.used_pct) + "%";
    }

    if (node.disk) {
      refs.diskVal.textContent = fmtTB(node.disk.total_bytes - node.disk.free_bytes) +
        " / " + fmtTB(node.disk.total_bytes) + " · " + fmtPct(node.disk.used_pct);
      refs.diskVal.title = node.disk.avail_bytes === undefined
        ? ""
        : fmtTB(node.disk.avail_bytes) + " writable by this user";
      refs.diskBar.style.width = Math.max(1, node.disk.used_pct) + "%";
    }

    updateNet(refs, node);
    redrawTemps(refs);
    drawChart(refs.cpuSpark, [{ values: refs.hist.cpu, color: COLOR.cpu }],
              0, 100, "%", true);
  }

  function redrawTemps(refs) {
    var series = [
      { values: refs.hist.gpuT, color: COLOR.gpu },
      { values: refs.hist.socT, color: COLOR.soc }
    ];
    var bounds = tempBounds(series);
    drawChart(refs.gpuSpark, series, bounds[0], bounds[1], "°", false);
  }

  function fmtTemp(v) {
    return v === null || v === undefined ? "–" : Math.round(v) + " °C";
  }

  function fmtRange(t) {
    if (!t || t.min === undefined || t.max === undefined) return "–";
    return Math.round(t.min) + "–" + Math.round(t.max) + " °C";
  }

  function nodeId(node) {
    // The collector identifies nodes with "node"; keep "name" as a fallback.
    return node.node || node.name || "unknown";
  }

  function orderNodes(nodes) {
    var rank = function (node) {
      var r = pseudonymRank(nodeId(node));
      // Unranked names (pinned or legacy) sort after every pseudonym.
      return r === 0 ? 1e9 : r;
    };
    return nodes.slice().sort(function (a, b) {
      var diff = rank(a) - rank(b);
      if (diff) return diff;
      return String(nodeId(a)).localeCompare(String(nodeId(b)));
    });
  }

  function apply(snap) {
    setStatus("live", "live");
    lastTs = Date.now();

    var c = snap.cluster || {};
    document.getElementById("t-nodes").textContent =
      (c.nodes_live || 0) + "/" + (c.nodes_total || 0);
    document.getElementById("t-gpu").textContent =
      c.gpu_util_avg === null || c.gpu_util_avg === undefined
        ? "–" : Math.round(c.gpu_util_avg) + "%";
    document.getElementById("t-ram").textContent = fmtGib(c.mem_total_kib, 1);
    document.getElementById("t-power").textContent =
      c.power_w_sum === null || c.power_w_sum === undefined
        ? "–" : Math.round(c.power_w_sum) + " W";

    var nodes = orderNodes(snap.nodes || []);
    if (!nodes.length) {
      empty.hidden = false;
      grid.style.removeProperty("--cols");
      return;
    }
    empty.hidden = true;
    // One column per node, so every machine gets its own panel and the row
    // scrolls sideways rather than stacking when the window is narrow.
    grid.style.setProperty("--cols", String(nodes.length));

    var seen = new Set();
    nodes.forEach(function (node) {
      var id = nodeId(node);
      seen.add(id);
      var refs = cards.get(id);
      if (!refs) {
        refs = makeCard(id);
        cards.set(id, refs);
        grid.appendChild(refs.el);
        if (node.history) {
          refs.hist.gpu = (node.history.gpu || []).slice(-MAX_POINTS);
          refs.hist.cpu = (node.history.cpu || []).slice(-MAX_POINTS);
          refs.hist.gpuT = (node.history.gpu_temp || []).slice(-MAX_POINTS);
          refs.hist.socT = (node.history.soc_temp || []).slice(-MAX_POINTS);
        }
      }
      updateCard(refs, node);
    });

    cards.forEach(function (refs, name) {
      if (!seen.has(name)) {
        refs.el.remove();
        cards.delete(name);
      }
    });

    // Keep the DOM in the same order as the sorted list, including when a node
    // appears late or the order list changes.
    var want = nodes.map(nodeId);
    var have = Array.prototype.map.call(
      grid.querySelectorAll("article.card"),
      function (el) { return el.dataset.node; });
    if (want.join() !== have.join()) {
      want.forEach(function (id) {
        var refs = cards.get(id);
        if (refs) grid.appendChild(refs.el);
      });
    }
  }

  var retryTimer = null;

  function connect() {
    if (retryTimer) {
      clearTimeout(retryTimer);
      retryTimer = null;
    }
    setStatus("", "connecting");

    var es;
    try {
      es = API ? new EventSource(STREAM, { withCredentials: true })
               : new EventSource(STREAM);
    } catch (err) {
      retry();
      return;
    }

    es.addEventListener("snapshot", function (ev) {
      try {
        apply(JSON.parse(ev.data));
      } catch (err) {
        // Surface real rendering bugs instead of silently showing a partial view.
        console.error("snapshot render failed", err);
      }
    });
    es.onopen = function () { setStatus("live", "live"); };
    es.onerror = function () {
      es.close();
      retry();
    };
  }

  function retry() {
    setStatus("err", "reconnecting");
    if (API) {
      footEl.innerHTML = 'API <a href="' + SIGNIN + '" target="_blank" rel="noreferrer">' +
        API + "</a> · open once to authenticate through Cloudflare Access";
    } else {
      footEl.textContent = "stream: " + STREAM + " (unreachable)";
    }
    retryTimer = setTimeout(connect, 3000);
  }

  var resizeTimer = null;
  window.addEventListener("resize", function () {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(function () {
      cards.forEach(function (refs) {
        redrawTemps(refs);
        drawChart(refs.cpuSpark, [{ values: refs.hist.cpu, color: COLOR.cpu }],
                  0, 100, "%", true);
      });
    }, 120);
  });

  setInterval(function () {
    if (!lastTs) return;
    var age = (Date.now() - lastTs) / 1000;
    if (age > 5 && statusEl.className.indexOf("live") !== -1) {
      setStatus("err", "no data " + Math.round(age) + "s");
    }
  }, 1000);

  footEl.textContent = "stream: " + STREAM;
  connect();
})();
