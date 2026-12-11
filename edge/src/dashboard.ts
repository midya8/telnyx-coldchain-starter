// Live dashboard served by the function at GET /. Static HTML; it polls the read APIs
// with the token you paste in (kept in this browser's localStorage only).
// No build step and no dependencies, so it ships inside the function bundle.

export const DASHBOARD_HTML = /* html */ `<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Cold-chain fleet</title>
<style>
  :root { --bg:#0f1216; --panel:#171b21; --line:#262c35; --text:#e6e9ee; --muted:#8a94a3;
          --ok:#3fb68b; --warn:#e0a43a; --bad:#e5534b; --info:#5b9bd5; }
  @media (prefers-color-scheme: light) {
    :root { --bg:#f6f7f9; --panel:#fff; --line:#e3e6ea; --text:#1b1f24; --muted:#5f6b7a; }
  }
  * { box-sizing: border-box; }
  body { margin:0; font:14px/1.45 system-ui,-apple-system,Segoe UI,sans-serif; background:var(--bg); color:var(--text); }
  header { display:flex; gap:16px; align-items:center; padding:14px 20px; border-bottom:1px solid var(--line); flex-wrap:wrap; }
  h1 { font-size:16px; margin:0 12px 0 0; font-weight:600; }
  .stat { display:flex; flex-direction:column; min-width:110px; }
  .stat b { font-size:18px; font-variant-numeric:tabular-nums; }
  .stat span { color:var(--muted); font-size:12px; }
  .grow { flex:1; }
  input { background:var(--panel); color:var(--text); border:1px solid var(--line); border-radius:6px; padding:6px 8px; width:220px; }
  main { padding:16px 20px; display:grid; grid-template-columns:repeat(auto-fill,minmax(340px,1fr)); gap:14px; }
  .card { background:var(--panel); border:1px solid var(--line); border-radius:10px; padding:14px; }
  .row { display:flex; align-items:baseline; gap:10px; }
  .temp { font-size:34px; font-weight:600; font-variant-numeric:tabular-nums; }
  .badge { font-size:12px; padding:2px 8px; border-radius:999px; border:1px solid currentColor; }
  .ok { color:var(--ok); } .warn { color:var(--warn); } .bad { color:var(--bad); } .muted { color:var(--muted); } .info { color:var(--info); }
  .kv { display:grid; grid-template-columns:auto 1fr; gap:2px 12px; margin-top:8px; font-size:13px; }
  .kv span:nth-child(odd) { color:var(--muted); }
  svg { width:100%; height:70px; margin-top:8px; }
  ul { margin:8px 0 0; padding-left:16px; font-size:12px; color:var(--muted); max-height:96px; overflow:auto; }
  button { background:transparent; color:var(--info); border:1px solid var(--line); border-radius:6px; padding:4px 10px; cursor:pointer; }
  pre { white-space:pre-wrap; font-size:12px; background:var(--bg); border:1px solid var(--line); border-radius:6px; padding:8px; margin:8px 0 0; }
  #err { color:var(--bad); padding:0 20px; }
  a { color:var(--info); }
</style>
</head>
<body>
<header>
  <h1>Cold-chain fleet</h1>
  <div class="stat"><b id="s-devices">-</b><span>devices</span></div>
  <div class="stat"><b id="s-rpm">-</b><span>readings / min</span></div>
  <div class="stat"><b id="s-dup">-</b><span>duplicate rate (15 min)</span></div>
  <div class="stat"><b id="s-lag">-</b><span>ingest lag p50 / p95 / p99</span></div>
  <div class="stat"><b id="s-alerts">-</b><span>in alert</span></div>
  <div class="grow"></div>
  <input id="token" type="password" placeholder="read token" autocomplete="off">
</header>
<div id="err"></div>
<main id="cards"></main>
<script>
(function () {
  var tokenInput = document.getElementById("token");
  tokenInput.value = localStorage.getItem("cc_token") || "";
  tokenInput.addEventListener("change", function () { localStorage.setItem("cc_token", tokenInput.value); tick(); });

  function api(path) {
    return fetch(path, { headers: { authorization: "Bearer " + tokenInput.value } }).then(function (r) {
      if (!r.ok) throw new Error(path + " -> HTTP " + r.status);
      return r.json();
    });
  }
  function ago(s) { if (s === null || s === undefined) return "never"; return s < 120 ? s + "s ago" : Math.round(s / 60) + " min ago"; }
  function el(tag, cls, text) { var e = document.createElement(tag); if (cls) e.className = cls; if (text !== undefined) e.textContent = text; return e; }
  var alertClass = { ok: "ok", too_warm: "bad", too_cold: "info", sensor_fault: "warn" };

  // One series from the recent readings (temp_c, or accel_peak_g for a device without a
  // probe), with dashed lines at the alert thresholds.
  function spark(points, key, lines, pad) {
    var vals = points.map(function (p) { return p[key]; }).filter(function (v) { return typeof v === "number"; });
    var ns = "http://www.w3.org/2000/svg";
    var svg = document.createElementNS(ns, "svg");
    svg.setAttribute("viewBox", "0 0 300 70");
    svg.setAttribute("preserveAspectRatio", "none");
    if (vals.length < 2) return svg;
    var lo = Math.min.apply(null, vals.concat(lines.map(function (t) { return t - pad; })));
    var hi = Math.max.apply(null, vals.concat(lines.map(function (t) { return t + pad; })));
    if (key === "accel_peak_g") lo = 0;
    function y(t) { return 66 - ((t - lo) / (hi - lo || 1)) * 62; }
    lines.forEach(function (t) {
      var l = document.createElementNS(ns, "line");
      l.setAttribute("x1", 0); l.setAttribute("x2", 300); l.setAttribute("y1", y(t)); l.setAttribute("y2", y(t));
      l.setAttribute("stroke", "currentColor"); l.setAttribute("stroke-dasharray", "3 4"); l.setAttribute("opacity", "0.35");
      svg.appendChild(l);
    });
    var d = "";
    points.forEach(function (p, i) {
      if (typeof p[key] !== "number") return;
      var x = (i / (points.length - 1)) * 300;
      d += (d ? " L" : "M") + x.toFixed(1) + " " + y(p[key]).toFixed(1);
    });
    var path = document.createElementNS(ns, "path");
    path.setAttribute("d", d); path.setAttribute("fill", "none"); path.setAttribute("stroke", "var(--info)"); path.setAttribute("stroke-width", "2");
    svg.appendChild(path);
    return svg;
  }

  var cfg = { temp_low_c: 2, temp_high_c: 8, shock_g: 2.5 };
  var openDiag = {};

  function card(row, detail) {
    var c = el("div", "card");
    var head = el("div", "row");
    head.appendChild(el("strong", "", row.device_id + (row.label ? " - " + row.label : "")));
    var a = row.alert || "unknown";
    head.appendChild(el("span", "badge " + (alertClass[a] || "muted"), a.replace("_", " ")));
    var online = row.connectivity === "online";
    head.appendChild(el("span", "badge " + (online ? "ok" : row.connectivity === "offline" ? "bad" : "muted"), row.connectivity || "unknown"));
    c.appendChild(head);

    var l = row.latest || {};
    // A reading without temp_c comes from a device with no probe (the iPhone build): show its motion instead.
    var hasProbe = !row.latest || "temp_c" in l;
    var t = l.temp_c;
    var bigText = hasProbe
      ? (t === null || t === undefined ? "--" : t.toFixed(1) + " C")
      : (typeof l.accel_peak_g === "number" ? l.accel_peak_g.toFixed(2) + " g" : "no probe");
    var big = el("div", "row");
    big.appendChild(el("span", "temp", bigText));
    big.appendChild(el("span", "muted", ago(row.age_s)));
    c.appendChild(big);

    var kv = el("div", "kv");
    function add(k, v) { kv.appendChild(el("span", "", k)); kv.appendChild(typeof v === "string" ? el("span", "", v) : v); }
    add("signal", (l.rsrp_dbm !== null && l.rsrp_dbm !== undefined ? l.rsrp_dbm + " dBm RSRP" : "-") + (l.rat ? " / " + l.rat : ""));
    if (typeof l.accel_peak_g === "number") add("motion", l.accel_peak_g.toFixed(2) + " g peak since the previous reading (shock at " + cfg.shock_g + " g)");
    var fix = row.last_fix;
    if (fix) {
      var pos = el("span", "");
      var link = el("a", "", fix.lat.toFixed(5) + ", " + fix.lon.toFixed(5));
      link.href = "https://www.openstreetmap.org/?mlat=" + fix.lat + "&mlon=" + fix.lon + "#map=17/" + fix.lat + "/" + fix.lon;
      link.target = "_blank";
      link.rel = "noopener";
      pos.appendChild(link);
      pos.appendChild(document.createTextNode((typeof fix.pos_acc_m === "number" ? " \u00b1" + Math.round(fix.pos_acc_m) + " m" : "") +
        ", fix " + ago(Math.max(0, Math.round((Date.now() - fix.ts) / 1000)))));
      add("position", pos);
    }
    add("seq", row.seq ? row.seq.highest + " (gaps open " + row.seq.gaps_open + ", lost " + row.seq.lost + ")" : "-");
    add("queued on device", row.queue_depth === undefined ? "-" : String(row.queue_depth));
    if (row.last_15m) add("last 15 min", row.last_15m.accepted + " ok, " + row.last_15m.late + " late, " + row.last_15m.duplicate + " dup, " + row.last_15m.rejected + " rejected");
    if (detail && detail.sim) {
      var s = detail.sim;
      add("SIM", s.error ? "error: " + s.error : s.status + ", session " + (s.live_data_session || "?") +
        (s.consumed_bytes !== undefined ? ", " + (s.consumed_bytes / 1e6).toFixed(2) + " MB used" : ""));
    }
    c.appendChild(kv);
    if (detail && detail.state) {
      var rec = detail.state.recent;
      var hasTemp = rec.some(function (p) { return typeof p.temp_c === "number"; });
      var hasAccel = rec.some(function (p) { return typeof p.accel_peak_g === "number"; });
      c.appendChild(hasTemp || !hasAccel
        ? spark(rec, "temp_c", [cfg.temp_low_c, cfg.temp_high_c], 1)
        : spark(rec, "accel_peak_g", [cfg.shock_g], 0.5));
      var ul = el("ul");
      detail.state.transitions.slice(-6).reverse().forEach(function (tr) {
        var what = tr.kind === "event" ? tr.to : tr.kind + ": " + tr.from + " -> " + tr.to;
        ul.appendChild(el("li", tr.to === "shock" ? "warn" : "", new Date(tr.at).toLocaleTimeString() + "  " + what + (tr.detail ? " (" + tr.detail + ")" : "")));
      });
      c.appendChild(ul);
    }
    var btn = el("button", "", "diagnose");
    var out = el("pre");
    out.style.display = openDiag[row.device_id] ? "block" : "none";
    if (openDiag[row.device_id]) out.textContent = openDiag[row.device_id];
    btn.addEventListener("click", function () {
      api("/v1/devices/" + row.device_id + "/diagnose").then(function (d) {
        var txt = d.verdict.toUpperCase() + ": " + d.summary + "\\n" + d.checks.map(function (ch) {
          return "  [" + ch.status + "] " + ch.check + " - " + ch.detail;
        }).join("\\n") + (d.next_steps.length ? "\\nnext: " + d.next_steps.join(" ") : "");
        openDiag[row.device_id] = txt; out.textContent = txt; out.style.display = "block";
      }).catch(function (e) { out.textContent = String(e); out.style.display = "block"; });
    });
    c.appendChild(btn);
    c.appendChild(out);
    return c;
  }

  function tick() {
    if (!tokenInput.value) { document.getElementById("err").textContent = "Paste the read token (top right) to load data."; return; }
    Promise.all([api("/v1/fleet"), api("/v1/config")]).then(function (res) {
      var f = res[0]; cfg = res[1].alerts;
      document.getElementById("err").textContent = "";
      var s = f.summary;
      document.getElementById("s-devices").textContent = s.devices;
      document.getElementById("s-rpm").textContent = s.readings_per_min.last_1m;
      document.getElementById("s-dup").textContent = s.duplicate_rate_15m === null ? "-" : (s.duplicate_rate_15m * 100).toFixed(1) + "%";
      var lag = s.ingest_lag_ms;
      document.getElementById("s-lag").textContent = lag.p50 === null ? "-" : lag.p50 + " / " + lag.p95 + " / " + lag.p99 + " ms";
      document.getElementById("s-alerts").textContent = s.devices - (s.by_alert.ok || 0);
      return Promise.all(f.devices.map(function (row) {
        return api("/v1/devices/" + row.device_id).catch(function () { return null; }).then(function (d) { return card(row, d); });
      }));
    }).then(function (cards) {
      if (!cards) return;
      var main = document.getElementById("cards");
      main.replaceChildren.apply(main, cards);
    }).catch(function (e) { document.getElementById("err").textContent = String(e); });
  }
  tick();
  setInterval(tick, 3000);
})();
</script>
</body>
</html>
`;
