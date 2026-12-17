"""Lightweight self-contained Web Button Control UI served at GET /."""

CONTROL_UI_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>ED-Bridge Control Panel</title>
<style>
  :root {
    --bg: #0f1216;
    --panel: #171c22;
    --border: #28313c;
    --text: #e6edf3;
    --muted: #8b949e;
    --accent: #f0883e;
    --accent-hover: #ff9f5a;
    --ok: #3fb950;
    --warn: #d29922;
    --err: #f85149;
    --info: #58a6ff;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
    background: var(--bg); color: var(--text); line-height: 1.45;
  }
  header {
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
    gap: 1rem; padding: 1rem 1.5rem; background: var(--panel);
    border-bottom: 1px solid var(--border);
  }
  h1 { margin: 0; font-size: 1.25rem; letter-spacing: 0.04em; color: var(--accent); }
  .stats { display: flex; flex-wrap: wrap; gap: 0.75rem; font-size: 0.85rem; color: var(--muted); }
  .stats span b { color: var(--text); }
  .toolbar { display: flex; gap: 0.5rem; align-items: center; }
  input[type="password"] {
    background: var(--bg); color: var(--text); border: 1px solid var(--border);
    border-radius: 6px; padding: 0.35rem 0.6rem; font-size: 0.85rem; width: 170px;
  }
  button {
    background: var(--panel); color: var(--text); border: 1px solid var(--border);
    border-radius: 6px; padding: 0.35rem 0.7rem; font-size: 0.82rem; cursor: pointer;
  }
  button:hover { border-color: var(--accent); }
  button.primary { background: var(--accent); color: #111; border-color: var(--accent); font-weight: 600; }
  button.primary:hover { background: var(--accent-hover); }
  main {
    display: grid; grid-template-columns: repeat(auto-fit, minmax(460px, 1fr));
    gap: 1rem; padding: 1.25rem 1.5rem; max-width: 1600px; margin: 0 auto;
  }
  section {
    background: var(--panel); border: 1px solid var(--border);
    border-radius: 8px; padding: 1rem; overflow-x: auto;
  }
  section.wide { grid-column: 1 / -1; }
  h2 { margin: 0 0 0.75rem 0; font-size: 1rem; color: var(--text); }
  table { width: 100%; border-collapse: collapse; font-size: 0.85rem; }
  th, td { text-align: left; padding: 0.45rem 0.55rem; border-bottom: 1px solid var(--border); }
  th { color: var(--muted); font-weight: 600; font-size: 0.78rem; text-transform: uppercase; }
  .badge {
    display: inline-block; padding: 0.1rem 0.45rem; border-radius: 999px;
    font-size: 0.74rem; font-weight: 600;
  }
  .b-ok, .b-active { background: rgba(63,185,80,.18); color: var(--ok); }
  .b-warn, .b-paused, .b-skipped, .b-partial { background: rgba(210,153,34,.18); color: var(--warn); }
  .b-err, .b-error { background: rgba(248,81,73,.18); color: var(--err); }
  .b-info, .b-dry_run, .b-running { background: rgba(88,166,255,.18); color: var(--info); }
  .actions { display: flex; gap: 0.35rem; flex-wrap: wrap; }
  pre#output {
    background: var(--bg); border: 1px solid var(--border); border-radius: 6px;
    padding: 0.75rem; font-size: 0.8rem; max-height: 260px; overflow: auto; margin: 0;
  }
  .muted { color: var(--muted); }
</style>
</head>
<body>
<header>
  <div>
    <h1>ED-BRIDGE</h1>
    <div class="stats" id="status-bar">Loading...</div>
  </div>
  <div class="toolbar">
    <input type="password" id="api-token" placeholder="API token (optional)" />
    <button id="save-token">Save</button>
    <button class="primary" id="refresh-btn">Refresh</button>
  </div>
</header>

<main>
  <section class="wide">
    <h2>Routes (Manual Triggers)</h2>
    <table>
      <thead><tr><th>Route</th><th>Mode</th><th>Schedule / Debounce</th><th>Status</th><th>Actions</th></tr></thead>
      <tbody id="routes-body"></tbody>
    </table>
  </section>

  <section>
    <h2>Active Timers</h2>
    <table>
      <thead><tr><th>Name</th><th>Owner</th><th>Schedule</th><th>Next Run (UTC)</th><th>Runs</th><th>Action</th></tr></thead>
      <tbody id="timers-body"></tbody>
    </table>
  </section>

  <section>
    <h2>Registered Targets</h2>
    <table>
      <thead><tr><th>Target</th><th>Plugin</th><th>Tags</th><th>State</th></tr></thead>
      <tbody id="targets-body"></tbody>
    </table>
  </section>

  <section class="wide">
    <h2>Last Action / Dry-Run Output</h2>
    <pre id="output" class="muted">Click "Trigger Now" or "Dry Run" on any route to inspect results.</pre>
  </section>

  <section class="wide">
    <h2>Recent Run History</h2>
    <table>
      <thead><tr><th>Time (UTC)</th><th>Route</th><th>Trigger</th><th>Status</th><th>In / Out</th><th>Duration</th><th>Error</th></tr></thead>
      <tbody id="history-body"></tbody>
    </table>
  </section>
</main>

<script>
const tokenInput = document.getElementById("api-token");
tokenInput.value = localStorage.getItem("edbridge_api_token") || "";
document.getElementById("save-token").onclick = () => {
  localStorage.setItem("edbridge_api_token", tokenInput.value.trim());
  refreshAll();
};

function headers() {
  const h = { "Content-Type": "application/json" };
  const t = localStorage.getItem("edbridge_api_token");
  if (t) h["Authorization"] = "Bearer " + t;
  return h;
}

async function api(path, opts = {}) {
  const res = await fetch(path, { ...opts, headers: headers() });
  const text = await res.text();
  let data;
  try { data = JSON.parse(text); } catch { data = { raw: text }; }
  if (!res.ok) throw new Error(data.error || ("HTTP " + res.status));
  return data;
}

function el(tag, text, cls) {
  const node = document.createElement(tag);
  if (text !== undefined && text !== null) node.textContent = String(text);
  if (cls) node.className = cls;
  return node;
}

function badge(text, kind) {
  return el("span", text, "badge b-" + kind);
}

function setOutput(obj) {
  const out = document.getElementById("output");
  out.classList.remove("muted");
  out.textContent = typeof obj === "string" ? obj : JSON.stringify(obj, null, 2);
}

async function triggerRoute(routeId, dryRun) {
  try {
    setOutput("Running " + routeId + (dryRun ? " (dry run)..." : "..."));
    const data = await api("/api/v1/routes/" + encodeURIComponent(routeId) + "/trigger", {
      method: "POST",
      body: JSON.stringify({ force: true, dry_run: dryRun }),
    });
    setOutput(data);
    await refreshAll();
  } catch (err) {
    setOutput("Error: " + err.message);
  }
}

async function toggleRoute(routeId, paused) {
  try {
    const action = paused ? "resume" : "pause";
    await api("/api/v1/routes/" + encodeURIComponent(routeId) + "/" + action, { method: "POST" });
    await refreshAll();
  } catch (err) {
    setOutput("Error: " + err.message);
  }
}

async function fireTimer(timerId) {
  try {
    const data = await api("/api/v1/timers/" + encodeURIComponent(timerId) + "/fire", { method: "POST" });
    setOutput(data);
    await refreshAll();
  } catch (err) {
    setOutput("Error: " + err.message);
  }
}

async function refreshAll() {
  try {
    const [status, routes, timers, targets, history] = await Promise.all([
      api("/api/v1/status"),
      api("/api/v1/routes"),
      api("/api/v1/timers"),
      api("/api/v1/targets"),
      api("/api/v1/history?limit=25"),
    ]);

    const sb = document.getElementById("status-bar");
    sb.replaceChildren(
      el("span", status.name + " v" + status.version),
      el("span", "Uptime: " + status.uptime_seconds + "s"),
      el("span", "Plugins: " + status.plugins),
      el("span", "Targets: " + status.targets),
      el("span", "Routes: " + status.routes),
      el("span", "Timers: " + status.timers),
    );

    const rb = document.getElementById("routes-body");
    rb.replaceChildren(...routes.routes.map(r => {
      const tr = document.createElement("tr");
      tr.appendChild(el("td", r.route_id));
      tr.appendChild(el("td", r.mode + (r.mode === "timed" ? " (" + r.action + ")" : "")));
      const sched = r.cron || (r.interval_seconds ? r.interval_seconds + "s" : "") ||
                    (r.debounce_seconds ? "debounce " + r.debounce_seconds + "s" : "immediate");
      tr.appendChild(el("td", sched));
      const st = !r.enabled ? badge("disabled", "warn") : (r.paused ? badge("paused", "paused") : badge("active", "ok"));
      const stTd = document.createElement("td"); stTd.appendChild(st); tr.appendChild(stTd);

      const act = el("div", "", "actions");
      const btnNow = el("button", "Trigger Now", "primary");
      btnNow.onclick = () => triggerRoute(r.route_id, false);
      const btnDry = el("button", "Dry Run");
      btnDry.onclick = () => triggerRoute(r.route_id, true);
      const btnTog = el("button", r.paused ? "Resume" : "Pause");
      btnTog.onclick = () => toggleRoute(r.route_id, r.paused);
      act.append(btnNow, btnDry, btnTog);
      const actTd = document.createElement("td"); actTd.appendChild(act); tr.appendChild(actTd);
      return tr;
    }));

    const tb = document.getElementById("timers-body");
    tb.replaceChildren(...timers.timers.map(t => {
      const tr = document.createElement("tr");
      tr.appendChild(el("td", t.name));
      tr.appendChild(el("td", t.owner_id));
      tr.appendChild(el("td", t.schedule_spec));
      tr.appendChild(el("td", t.next_run_at ? t.next_run_at.replace("T", " ").slice(0, 19) : "-"));
      tr.appendChild(el("td", t.run_count));
      const btn = el("button", "Fire Now");
      btn.onclick = () => fireTimer(t.timer_id);
      const td = document.createElement("td"); td.appendChild(btn); tr.appendChild(td);
      return tr;
    }));

    const tgb = document.getElementById("targets-body");
    tgb.replaceChildren(...targets.targets.map(t => {
      const tr = document.createElement("tr");
      tr.appendChild(el("td", t.target_id));
      tr.appendChild(el("td", t.plugin));
      tr.appendChild(el("td", (t.tags || []).join(", ") || "-"));
      const td = document.createElement("td");
      td.appendChild(t.enabled ? badge("enabled", "ok") : badge("disabled", "warn"));
      tr.appendChild(td);
      return tr;
    }));

    const hb = document.getElementById("history-body");
    hb.replaceChildren(...history.history.map(h => {
      const tr = document.createElement("tr");
      tr.appendChild(el("td", (h.created_at || "").replace("T", " ").slice(0, 19)));
      tr.appendChild(el("td", h.route_id));
      tr.appendChild(el("td", h.trigger_mode));
      const td = document.createElement("td"); td.appendChild(badge(h.status, h.status)); tr.appendChild(td);
      tr.appendChild(el("td", h.events_in + " / " + h.messages_out));
      tr.appendChild(el("td", Number(h.duration_ms || 0).toFixed(1) + " ms"));
      tr.appendChild(el("td", h.error || "-"));
      return tr;
    }));
  } catch (err) {
    document.getElementById("status-bar").textContent = "Error: " + err.message;
  }
}

document.getElementById("refresh-btn").onclick = refreshAll;
refreshAll();
setInterval(refreshAll, 5000);
</script>
</body>
</html>
"""
