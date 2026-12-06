MESH_VIEW_HTML = """<!doctype html>
<html lang="uk">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Mesh View — HiveMind</title>
<style>
  :root { --bg:#f6f7f9; --card:#fff; --ink:#1d2430; --muted:#6b7380; --line:#d9dde3;
          --hive:#1f3b73; --relay:#2a9d8f; --scout:#e9a03b; --striker:#c8553d;
          --active:#3c8d5a; --degraded:#d08c00; --down:#c0c4ca; --bad:#d62828; --accent:#1d63c9; }
  * { box-sizing:border-box; }
  body { margin:0; font:14px/1.45 "Segoe UI", system-ui, sans-serif; background:var(--bg); color:var(--ink); }
  header { display:flex; flex-wrap:wrap; gap:16px; align-items:baseline; padding:14px 20px;
           background:var(--card); border-bottom:1px solid var(--line); }
  header h1 { font-size:18px; margin:0; }
  header .pill { padding:2px 10px; border-radius:12px; background:#eef2f7; font-weight:600; }
  header .ok { background:#e5f4e4; color:#256b3a; } header .warn { background:#fbebeb; color:#a12a2a; }
  main { display:grid; grid-template-columns:minmax(0,1fr) 340px; gap:16px; padding:16px 20px; }
  @media (max-width: 900px) { main { grid-template-columns:1fr; } }
  .card { background:var(--card); border:1px solid var(--line); border-radius:10px; padding:14px; }
  svg { width:100%; height:auto; display:block; }
  h2 { font-size:14px; margin:0 0 10px; text-transform:uppercase; letter-spacing:.04em; color:var(--muted); }
  .btns { display:grid; grid-template-columns:1fr 1fr; gap:8px; }
  button { font:inherit; font-weight:600; padding:9px 8px; border-radius:8px; border:1px solid var(--line);
           background:#fff; cursor:pointer; }
  button:hover { border-color:var(--accent); color:var(--accent); }
  button.current { background:var(--accent); color:#fff; border-color:var(--accent); }
  button:disabled { opacity:.5; cursor:wait; }
  label { display:block; margin-top:10px; color:var(--muted); font-size:12px; }
  input { width:100%; font:inherit; padding:7px 8px; border:1px solid var(--line); border-radius:8px; }
  table { width:100%; border-collapse:collapse; }
  td { padding:5px 0; border-bottom:1px solid #eef0f3; }
  td:last-child { text-align:right; font-weight:600; font-variant-numeric:tabular-nums; }
  .legend { display:flex; flex-wrap:wrap; gap:14px; margin-top:8px; color:var(--muted); font-size:12px; }
  .legend i { display:inline-block; width:18px; height:0; border-top:3px solid; vertical-align:middle; margin-right:5px; }
  .phase { margin:4px 0; }
  #status, #dstatus { margin-top:10px; min-height:20px; color:var(--muted); }
  .row { display:grid; grid-template-columns:1fr 1fr 1fr; gap:6px; margin-top:6px; }
  .row input { padding:6px; }
  .btns3 { display:grid; grid-template-columns:1fr 1fr; gap:6px; margin-top:8px; }
  .ev { margin:3px 0; font-size:12px; line-height:1.35; }
  .ev b { font-variant-numeric:tabular-nums; }
  .ev.degraded, .ev.emulated, .ev.zone, .ev.replan { color:#9a6400; }
  .ev.down, .ev.isolated { color:var(--bad); }
  .ev.recovered, .ev.reachable, .ev.healed, .ev.restored { color:#256b3a; }
  .check { display:flex; gap:8px; align-items:center; margin-top:10px; color:var(--ink); font-size:13px; }
  .check input { width:auto; }
</style>
</head>
<body>
<header>
  <h1>Mesh View — <span id="hive">HiveMind</span></h1>
  <span>топологія <span class="pill" id="kind">—</span></span>
  <span>версія <span class="pill" id="ver">0</span></span>
  <span class="pill" id="conv">—</span>
  <span>стан рою <span class="pill" id="hstate">—</span></span>
  <span>зв'язки <span class="pill" id="counts">—</span></span>
</header>
<main>
  <section class="card">
    <svg id="graph" viewBox="0 0 900 560" role="img" aria-label="Граф рою"></svg>
    <div class="legend">
      <span><i style="border-color:var(--active)"></i>Active (q ≥ 0,3)</span>
      <span><i style="border-color:var(--degraded);border-top-style:dashed"></i>Degraded</span>
      <span><i style="border-color:var(--down);border-top-style:dotted"></i>Down</span>
      <span><i style="border-color:var(--bad)"></i>дрон без зв'язку з HiveMind</span>
      <span>подвійне коло — хаб</span>
      <span><i style="border-color:#e05a5a;border-top-style:dashed"></i>зона РЕБ</span>
    </div>
  </section>
  <aside>
    <div class="card">
      <h2>Перебудувати топологію</h2>
      <div class="btns">
        <button data-kind="mesh">Mesh</button>
        <button data-kind="star">Star</button>
        <button data-kind="double-star">Double star</button>
        <button data-kind="tree">Tree</button>
      </div>
      <label for="hubs">Хаби для double star (через кому, порожньо — усі Relay)</label>
      <input id="hubs" placeholder="R1,R2">
      <div id="status"></div>
    </div>
    <div class="card" style="margin-top:16px">
      <h2>Деградація зв'язків</h2>
      <div class="row"><input id="la" placeholder="R1"><input id="lb" placeholder="S2"><input id="lq" placeholder="якість 0.25"></div>
      <div class="btns3">
        <button id="bdeg">Погіршити</button><button id="bcut">Обірвати (100 % втрат)</button>
        <button id="brest">Відновити</button><button id="ball">Відновити все</button>
      </div>
      <label class="check"><input type="checkbox" id="heal" checked> Самовідновлення топології</label>
      <div id="dstatus"></div>
    </div>
    <div class="card" style="margin-top:16px">
      <h2>Події</h2>
      <div id="events">поки немає</div>
    </div>
    <div class="card" style="margin-top:16px">
      <h2>Метрики зараз</h2>
      <table id="metrics"></table>
    </div>
    <div class="card" style="margin-top:16px">
      <h2>Остання перебудова</h2>
      <div id="last">ще не було</div>
    </div>
  </aside>
</main>
<script>
const COLORS = {Hive:"var(--hive)", Relay:"var(--relay)", Scout:"var(--scout)", Striker:"var(--striker)"};
const LINK = {Active:["var(--active)",""], Degraded:["var(--degraded)","7 5"], Down:["var(--down)","2 5"]};
const svg = document.getElementById("graph");
let busy = false;

function el(name, attrs, text) {
  const e = document.createElementNS("http://www.w3.org/2000/svg", name);
  for (const k in attrs) e.setAttribute(k, attrs[k]);
  if (text !== undefined) e.textContent = text;
  return e;
}

function draw(data) {
  svg.replaceChildren();
  const pts = data.nodes.filter(n => n.xy);
  if (!pts.length) return;
  const zones = (data.zones || []).filter(z => z.xy);
  const xs = pts.map(n => n.xy[0]).concat(zones.flatMap(z => [z.xy[0] - z.radiusKm, z.xy[0] + z.radiusKm]));
  const ys = pts.map(n => n.xy[1]).concat(zones.flatMap(z => [z.xy[1] - z.radiusKm, z.xy[1] + z.radiusKm]));
  const minX = Math.min(...xs), maxX = Math.max(...xs), minY = Math.min(...ys), maxY = Math.max(...ys);
  const W = 900, H = 560, P = 60;
  const s = Math.min((W - 2*P) / Math.max(maxX - minX, 1), (H - 2*P) / Math.max(maxY - minY, 1));
  const ox = (W - (maxX - minX) * s) / 2, oy = (H - (maxY - minY) * s) / 2;
  const pos = {};
  for (const n of pts) pos[n.id] = [ox + (n.xy[0] - minX) * s, H - (oy + (n.xy[1] - minY) * s)];
  for (const z of zones) {
    const cx = ox + (z.xy[0] - minX) * s, cy = H - (oy + (z.xy[1] - minY) * s);
    svg.append(el("circle", {cx, cy, r: z.radiusKm * s, fill:"#e05a5a", "fill-opacity":.12, stroke:"#e05a5a",
                              "stroke-width":2, "stroke-dasharray":"8 6"}));
    svg.append(el("text", {x:cx, y:cy - z.radiusKm * s - 6, "text-anchor":"middle", "font-size":12, "font-weight":700,
                           fill:"#c03a3a"}, "РЕБ " + z.radiusKm.toFixed(1) + " км"));
  }
  for (const l of data.links) {
    if (!pos[l.a] || !pos[l.b]) continue;
    const [x1, y1] = pos[l.a], [x2, y2] = pos[l.b];
    const [c, dash] = LINK[l.state] || LINK.Down;
    svg.append(el("line", {x1, y1, x2, y2, stroke:c, "stroke-width": l.state === "Down" ? 1.5 : 1.5 + 3 * l.quality,
                            "stroke-dasharray":dash, "stroke-linecap":"round", opacity: l.planned ? 1 : .45}));
    if (l.state !== "Down") {
      const mx = (x1 + x2) / 2, my = (y1 + y2) / 2;
      svg.append(el("rect", {x:mx-17, y:my-9, width:34, height:17, rx:4, fill:"#fff", opacity:.9}));
      svg.append(el("text", {x:mx, y:my+4, "text-anchor":"middle", "font-size":11,
                             fill: l.manual || l.jammed ? "#c03a3a" : "#555", "font-weight": l.manual || l.jammed ? 700 : 400},
                             l.quality.toFixed(2)));
    }
  }
  for (const n of pts) {
    const [x, y] = pos[n.id];
    const r = n.type === "Hive" ? 17 : 13;
    if (n.hub) svg.append(el("circle", {cx:x, cy:y, r:r+6, fill:"none", stroke:COLORS[n.type], "stroke-width":2}));
    svg.append(el(n.type === "Hive" ? "rect" : "circle", n.type === "Hive"
      ? {x:x-r, y:y-r, width:2*r, height:2*r, rx:4, fill:COLORS[n.type], stroke:"#fff", "stroke-width":3}
      : {cx:x, cy:y, r, fill:COLORS[n.type], stroke: n.reachable ? "#fff" : "var(--bad)", "stroke-width": n.reachable ? 3 : 4}));
    svg.append(el("text", {x, y:y-r-10, "text-anchor":"middle", "font-size":13, "font-weight":700,
                           fill: n.reachable ? "#1d2430" : "var(--bad)"}, n.id));
  }
}

function metricsTable(m) {
  const rows = [["Зв'язків", m.links], ["Покриття рою", Math.round(m.coverage * 100) + " %"],
    ["Недосяжні дрони", m.unreachable.length ? m.unreachable.join(", ") : "немає"],
    ["Мости (без резерву)", m.bridges], ["Точки зчленування", m.articulationPoints.join(", ") || "немає"],
    ["Середня кількість хопів", m.avgHops], ["Макс. хопів", m.maxHops],
    ["Середня P маршруту", m.avgRouteQuality], ["Мінімальна P", m.minRouteQuality]];
  return rows.map(([k, v]) => `<tr><td>${k}</td><td>${v}</td></tr>`).join("");
}

function lastHtml(r) {
  if (!r) return "ще не було";
  const ph = r.phases.map(p => `<div class="phase">фаза <b>${p.phase}</b>: доставлено ${p.delivered.length}/${p.targets}` +
    `${p.failed.length ? " (решта синхронізується зі звітів: " + p.failed.join(", ") + ")" : ""}, ${Math.round(p.elapsedMs)} мс</div>`).join("");
  const why = {heal: "самовідновлення", "ew-zone": "зміна зон РЕБ", restore: "відновлення після деградації"}[r.reason];
  return `<div><b>v${r.version} · ${r.kind}</b>${r.hubs.length ? " · хаби " + r.hubs.join(", ") : ""}${why ? " · " + why : ""}</div>${ph}` +
    `<div class="phase">зв'язків: ${r.before.links} → ${r.after.links}, покриття ${Math.round(r.before.coverage*100)} % → ${Math.round(r.after.coverage*100)} %</div>` +
    `<div class="phase">${r.converged ? "рій прийшов до плану" : "рій ще синхронізується"} за ${(r.totalMs/1000).toFixed(1)} с</div>`;
}

async function refresh() {
  try {
    const data = await (await fetch("/api/v1/mesh/view-data")).json();
    draw(data);
    const t = data.topology;
    document.getElementById("hive").textContent = data.hiveId;
    document.getElementById("hstate").textContent = data.hiveState;
    document.getElementById("kind").textContent = t.plan.kind;
    document.getElementById("ver").textContent = t.version;
    const conv = document.getElementById("conv");
    conv.textContent = t.converged ? "відповідає плану" : "синхронізується…";
    conv.className = "pill " + (t.converged ? "ok" : "warn");
    document.getElementById("metrics").innerHTML = metricsTable(t.live);
    document.getElementById("last").innerHTML = lastHtml(data.lastRebuild);
    const c = {Active:0, Degraded:0, Down:0};
    data.links.forEach(l => c[l.state] = (c[l.state] || 0) + 1);
    document.getElementById("counts").textContent = `${c.Active} active · ${c.Degraded} degraded · ${c.Down} down`;
    const d = data.degradation || {events: []};
    document.getElementById("heal").checked = !!d.autoHeal;
    document.getElementById("events").innerHTML = d.events.length ? d.events.map(e =>
      `<div class="ev ${e.kind}"><b>${e.time.slice(11, 19)}</b> ${e.text}</div>`).join("") : "поки немає";
    document.querySelectorAll("button[data-kind]").forEach(b => b.classList.toggle("current", b.dataset.kind === t.plan.kind));
  } catch (e) { document.getElementById("status").textContent = "HiveMind не відповідає"; }
}

document.querySelectorAll("button[data-kind]").forEach(b => b.addEventListener("click", async () => {
  if (busy) return;
  busy = true;
  const buttons = document.querySelectorAll("button");
  buttons.forEach(x => x.disabled = true);
  const status = document.getElementById("status");
  status.textContent = "перебудова в " + b.dataset.kind + "…";
  const body = {kind: b.dataset.kind};
  const hubs = document.getElementById("hubs").value.split(",").map(s => s.trim()).filter(Boolean);
  if (b.dataset.kind === "double-star" && hubs.length) body.hubs = hubs;
  try {
    const r = await fetch("/api/v1/mesh/topology/rebuild", {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(body)});
    const j = await r.json();
    status.textContent = r.ok ? `готово: v${j.version}, ${(j.totalMs/1000).toFixed(1)} с` : "помилка: " + j.detail;
  } catch (e) { status.textContent = "помилка: " + e; }
  buttons.forEach(x => x.disabled = false);
  busy = false;
  refresh();
}));

async function api(method, url, body) {
  const r = await fetch(url, {method, headers:{"Content-Type":"application/json"}, body: body ? JSON.stringify(body) : undefined});
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(j.detail || r.status);
  return j;
}
function pair() {
  const a = document.getElementById("la").value.trim() || "R1", b = document.getElementById("lb").value.trim() || "S2";
  return [a, b];
}
async function act(fn, msg) {
  const st = document.getElementById("dstatus");
  try { await fn(); st.textContent = msg; } catch (e) { st.textContent = "помилка: " + e.message; }
  refresh();
}
document.getElementById("bdeg").onclick = () => { const [a, b] = pair();
  const q = parseFloat(document.getElementById("lq").value || "0.25");
  act(() => api("POST", "/api/v1/mesh/degradation/links", {a, b, qualityFactor: q}), `${a} – ${b}: якість ×${q}`); };
document.getElementById("bcut").onclick = () => { const [a, b] = pair();
  act(() => api("POST", "/api/v1/mesh/degradation/links", {a, b, lossRate: 1}), `${a} – ${b}: 100 % втрат`); };
document.getElementById("brest").onclick = () => { const [a, b] = pair();
  act(() => api("DELETE", `/api/v1/mesh/degradation/links/${a}/${b}`), `${a} – ${b}: відновлено`); };
document.getElementById("ball").onclick = () => act(() => api("DELETE", "/api/v1/mesh/degradation/links"), "усі зв'язки відновлено");
document.getElementById("heal").onchange = (e) => act(() => api("PUT", "/api/v1/mesh/degradation/policy", {autoHeal: e.target.checked}),
  e.target.checked ? "самовідновлення увімкнено" : "самовідновлення вимкнено");

refresh();
setInterval(refresh, 1500);
</script>
</body>
</html>
"""
