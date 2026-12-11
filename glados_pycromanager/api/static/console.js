// Glados API web test console. Every capability of the API has a control here;
// the "All endpoints" tab additionally renders a form for every OpenAPI route.
import { GladosClient, decodeRawImage, typedArray } from "/static/glados.js";

// Every HTTP/WS operation the curated tabs exercise. The "All endpoints" tab marks
// these, and tests/test_api_console_coverage.py checks it lists every route.
export const CURATED = [
  "GET /ping", "GET /status", "GET /capabilities", "GET /events", "WS /events",
  "POST /snap", "GET /exposure", "PUT /exposure", "GET /stages", "GET /stage/xy", "PUT /stage/xy",
  "GET /stage/z", "PUT /stage/z", "GET /config-groups", "GET /config-groups/{group}",
  "PUT /config-groups/{group}", "GET /devices", "GET /devices/{device}/properties",
  "GET /devices/{device}/properties/{prop}", "PUT /devices/{device}/properties/{prop}",
  "GET /roi", "PUT /roi", "DELETE /roi", "GET /pixel-size",
  "GET /live", "PUT /live", "POST /mda", "GET /mda", "DELETE /mda", "GET /mda/last", "GET /mda/last/frame", "GET /mda/last/metadata",
  "GET /images/latest", "GET /images/latest/metadata", "GET /images/snap", "WS /stream/frames",
  "GET /recipes/examples", "POST /recipes/load", "POST /recipes/run", "POST /recipes/stop",
  "GET /recipes/state", "GET /recipes/variables", "GET /recipes/variables/{name}",
  "PUT /recipes/variables/{name}", "GET /recipes/core-variables",
  "GET /rt/methods", "GET /rt/running", "GET /rt/{function}", "PUT /rt/{function}/params",
  "POST /rt/{function}/activate", "POST /rt/{function}/deactivate", "GET /rt/{function}/result",
  "GET /rt/{function}/result/image",
  "GET /napari/layers", "GET /napari/layers/{name}/data", "PUT /napari/layers/{name}",
  "PUT /napari/layers/{name}/vector", "DELETE /napari/layers/{name}", "GET /napari/dims", "PUT /napari/dims",
  "GET /signals", "POST /signals/{name}", "POST /exec",
];

const $ = (id) => document.getElementById(id);
const enc = encodeURIComponent;
const store = {
  get(k, d) { try { return localStorage.getItem(k) ?? d; } catch { return d; } },
  set(k, v) { try { localStorage.setItem(k, v); } catch { /* private mode */ } },
};

const g = new GladosClient("", store.get("glados.token", ""));
let lastStatus = null;

// ------------------------------------------------------------------ helpers

function show(id, value, isError = false) {
  const el = $(id);
  if (!el) return;
  el.textContent = typeof value === "string" ? value : JSON.stringify(value, null, 2);
  el.classList.toggle("err", isError);
}

// Run an async action, show its result (or error) in an output box.
async function act(outId, fn) {
  try {
    const r = await fn();
    if (r !== undefined) show(outId, r);
    return r;
  } catch (e) {
    show(outId, e.message || String(e), true);
    return undefined;
  }
}

function on(id, fn) { $(id)?.addEventListener("click", (e) => { e.preventDefault(); fn(e); }); }
function num(id) { const v = $(id).value; return v === "" ? null : Number(v); }

function percentiles(data, lo = 0.005, hi = 0.995) {
  const n = data.length;
  const step = Math.max(1, Math.floor(n / 20000));
  const sample = [];
  for (let i = 0; i < n; i += step) { const v = data[i]; if (Number.isFinite(v)) sample.push(v); }
  if (!sample.length) return [0, 1];
  sample.sort((a, b) => a - b);
  const a = sample[Math.floor(lo * (sample.length - 1))];
  let b = sample[Math.floor(hi * (sample.length - 1))];
  if (b <= a) b = a + 1;
  return [a, b];
}

// Draw a 2-D (or the first plane of an n-D) grayscale image on a canvas.
function drawImage(canvas, img, { auto = true, min = 0, max = 65535 } = {}) {
  const w = img.width, h = img.height;
  const plane = img.data.subarray ? img.data.subarray(0, w * h) : img.data;
  let lo = min, hi = max;
  if (auto) [lo, hi] = percentiles(plane);
  canvas.width = w; canvas.height = h;
  const ctx = canvas.getContext("2d");
  const out = ctx.createImageData(w, h);
  const scale = 255 / (hi - lo || 1);
  for (let i = 0, j = 0; i < w * h; i++, j += 4) {
    let v = (plane[i] - lo) * scale;
    v = v < 0 ? 0 : v > 255 ? 255 : v;
    out.data[j] = out.data[j + 1] = out.data[j + 2] = v; out.data[j + 3] = 255;
  }
  ctx.putImageData(out, 0, 0);
  return [lo, hi];
}

function imgSummary(img) {
  const plane = img.data;
  let mn = Infinity, mx = -Infinity, sum = 0;
  for (let i = 0; i < plane.length; i++) { const v = plane[i]; if (v < mn) mn = v; if (v > mx) mx = v; sum += v; }
  return { shape: img.shape, dtype: img.dtype, frame: img.frame, min: mn, max: mx, mean: +(sum / plane.length).toFixed(2) };
}

function download(path, name) {
  // Through fetch so the token header is sent; then a blob link.
  g.request("GET", path, { raw: true }).then((r) => {
    const a = document.createElement("a");
    a.href = URL.createObjectURL(new Blob([r.bytes], { type: r.contentType }));
    a.download = name; a.click(); setTimeout(() => URL.revokeObjectURL(a.href), 2000);
  }).catch((e) => alert(e.message));
}

// ------------------------------------------------------------- connection

$("tokenInput").value = g.token;
$("tokenInput").addEventListener("change", () => {
  g.token = $("tokenInput").value.trim(); store.set("glados.token", g.token);
  startEvents(); startStream(); refreshStatus();
});
on("themeBtn", () => {
  const root = document.documentElement;
  const dark = root.dataset.theme ? root.dataset.theme === "dark"
    : matchMedia("(prefers-color-scheme: dark)").matches;
  root.dataset.theme = dark ? "light" : "dark";
  store.set("glados.theme", root.dataset.theme);
});
if (store.get("glados.theme")) document.documentElement.dataset.theme = store.get("glados.theme");

function setChip(id, text, onState = false) { const c = $(id); c.textContent = text; c.classList.toggle("on", !!onState); }

async function refreshStatus() {
  try {
    const s = await g.get("/status");
    lastStatus = s;
    $("connDot").className = "dot ok";
    $("connText").textContent = `connected · pid ${s.pid}${s.has_gui ? "" : " · headless"}`;
    setChip("stBackend", `backend ${s.backend ?? "–"}`);
    setChip("stLive", `live ${s.live ? "ON" : "off"}`, s.live);
    setChip("stMda", `MDA ${s.mda ? "running" : "idle"}`, s.mda);
    const hw = s.hardware || {};
    setChip("stExposure", `exposure ${hw.exposure_ms ?? "–"} ms`);
    setChip("stRoi", `ROI ${hw.roi ? hw.roi.join(",") : "–"}`);
    const r = s.recipe;
    setChip("stRecipe", r ? `recipe ${r.full_run_ongoing ? `running ${r.position != null ? (r.position + 1) + "/" + r.positions : ""}` : r.loaded ? "loaded" : "none"}` : "recipe –", r?.full_run_ongoing);
    setChip("stRt", `RT ${s.rt_running.length ? s.rt_running.map((f) => f.split(".")[0]).join(", ") : "none"}`, s.rt_running.length);
    setChip("stFrames", `frames ${s.frames}`);
    if (hw.exposure_ms != null && document.activeElement !== $("expInput") && !$("expInput").value) $("expInput").value = hw.exposure_ms;
  } catch (e) {
    $("connDot").className = e.status === 401 ? "dot warn" : "dot bad";
    $("connText").textContent = e.status === 401 ? "token required" : `not connected (${e.message})`;
  }
}
let statusTimer = null;
function scheduleStatus() { clearTimeout(statusTimer); statusTimer = setTimeout(refreshStatus, 150); }
setInterval(refreshStatus, 3000);

// ------------------------------------------------------------------ tabs

document.querySelectorAll("#tabs button").forEach((b) => b.addEventListener("click", () => {
  document.querySelectorAll("#tabs button").forEach((x) => x.classList.toggle("active", x === b));
  document.querySelectorAll(".tab").forEach((t) => t.classList.toggle("active", t.id === `tab-${b.dataset.tab}`));
  store.set("glados.tab", b.dataset.tab);
  onTabShown(b.dataset.tab);
}));
const tabLoaded = new Set();
function onTabShown(tab) {
  if (tabLoaded.has(tab)) return;
  tabLoaded.add(tab);
  if (tab === "hardware") { loadConfigGroups(); loadDevices(); readXY(); readZ(); act("roiOut", readRoi); }
  if (tab === "recipes") { loadExamples(); loadRecipeState(); loadVariables(); }
  if (tab === "rt") loadRtMethods();
  if (tab === "napari") loadLayers();
  if (tab === "mda") act("mdaLastOut", loadLast);
  if (tab === "all") buildEndpointList();
}

// ---------------------------------------------------------------- events

let evSub = null, evPaused = false;
const evList = $("evList");
const EV_MAX = 400;
const evHandlers = [];
function onEvent(fn) { evHandlers.push(fn); }

function startEvents() {
  evSub?.close();
  evSub = g.subscribe((ev) => {
    for (const fn of evHandlers) { try { fn(ev); } catch (e) { console.error(e); } }
    if (ev.topic === "api" && ev.type === "heartbeat") return;
    if (evPaused) return;
    const hidden = $("evFilter").value.split(",").map((s) => s.trim()).filter(Boolean);
    const name = `${ev.topic}.${ev.type}`;
    if (hidden.some((h) => name === h || ev.topic === h || name.startsWith(h + "."))) return;
    const li = document.createElement("li");
    if (ev.type === "error" || ev.data?.status === "error") li.classList.add("error");
    if (ev.type?.includes("abort")) li.classList.add("aborted");
    const t = ev.t ? new Date(ev.t * 1000).toLocaleTimeString() : "";
    const brief = summarizeEvent(ev);
    li.innerHTML = `<span class="t">${t}</span><span class="n"></span> <span class="b"></span>`;
    li.querySelector(".n").textContent = name;
    li.querySelector(".b").textContent = brief;
    li.addEventListener("click", () => {
      const pre = li.querySelector("pre");
      if (pre) { pre.remove(); return; }
      const p = document.createElement("pre"); p.textContent = JSON.stringify(ev, null, 2); li.appendChild(p);
    });
    evList.prepend(li);
    while (evList.children.length > EV_MAX) evList.lastChild.remove();
  }, "", { onState: (s) => { $("evState").className = s === "open" ? "dot ok" : "dot bad"; } });
}
function summarizeEvent(ev) {
  const d = ev.data || {};
  if (ev.topic === "frame") return `#${d.counter} ${d.shape?.join("×") ?? ""}`;
  if (ev.topic === "recipe" && ev.type === "node") return `${d.name} → ${d.status}`;
  if (ev.topic === "acq") return `${d.mode} ${d.on ? "on" : "off"}`;
  if (ev.topic === "log") return `${d.name}: ${d.message}`.slice(0, 120);
  if (ev.topic === "rt" && ev.type === "result") return d.function ?? "";
  const s = JSON.stringify(d);
  return s.length > 90 ? s.slice(0, 90) + "…" : s;
}
on("evPause", () => { evPaused = !evPaused; $("evPause").textContent = evPaused ? "Resume" : "Pause"; });
on("evClear", () => { evList.innerHTML = ""; });
onEvent((ev) => {
  if (["acq", "mda", "recipe", "rt", "hardware", "config", "roi", "stage", "api"].includes(ev.topic) && ev.type !== "heartbeat") scheduleStatus();
});

// ------------------------------------------------------- request log

const rqList = $("rqList");
let selectedReq = null, cgLang = "python";
g.onRequest = (entry) => {
  const li = document.createElement("li");
  li.innerHTML = `<span class="m"></span><span class="s"></span><span class="p"></span><span class="ms"></span>`;
  li.querySelector(".m").textContent = entry.method;
  const s = li.querySelector(".s"); s.textContent = entry.status || "ERR"; s.className = `s ${entry.status && entry.status < 400 ? "ok" : "bad"}`;
  li.querySelector(".p").textContent = entry.url.replace(location.origin, "").replace("/api/v1", "") + (entry.json ? " " + JSON.stringify(entry.json) : "");
  li.querySelector(".ms").textContent = `${entry.ms.toFixed(0)} ms`;
  li.addEventListener("click", () => {
    rqList.querySelectorAll(".sel").forEach((x) => x.classList.remove("sel"));
    li.classList.add("sel"); selectedReq = entry; $("codegen").classList.remove("hidden"); renderCode();
  });
  rqList.prepend(li);
  while (rqList.children.length > 200) rqList.lastChild.remove();
};
on("rqClear", () => { rqList.innerHTML = ""; $("codegen").classList.add("hidden"); });
on("rqToggle", () => { $("rqBody").classList.toggle("collapsed"); });
document.querySelectorAll("#codegen [data-lang]").forEach((b) => b.addEventListener("click", () => {
  cgLang = b.dataset.lang;
  document.querySelectorAll("#codegen [data-lang]").forEach((x) => x.classList.toggle("active", x === b));
  renderCode();
}));
on("cgCopy", () => navigator.clipboard?.writeText($("cgOut").textContent));

function pyLiteral(v) {
  return JSON.stringify(v, null, 0).replace(/\btrue\b/g, "True").replace(/\bfalse\b/g, "False").replace(/\bnull\b/g, "None");
}
function matLiteral(v) {
  if (v === null || v === undefined) return "[]";
  if (typeof v === "boolean") return v ? "true" : "false";
  if (typeof v === "number") return String(v);
  if (typeof v === "string") return `'${v.replace(/'/g, "''")}'`;
  if (Array.isArray(v)) return v.every((x) => typeof x === "number") ? `[${v.join(" ")}]` : `{${v.map(matLiteral).join(", ")}}`;
  return `struct(${Object.entries(v).map(([k, x]) => `'${k}', ${typeof x === "object" && !Array.isArray(x) && x ? matLiteral(x) : Array.isArray(x) && !x.every((y) => typeof y === "number") ? `{${matLiteral(x)}}` : matLiteral(x)}`).join(", ")})`;
}
function renderCode() {
  const e = selectedReq; if (!e) return;
  const path = new URL(e.url, location.href).pathname.replace("/api/v1", "");
  const q = e.query ? Object.fromEntries(Object.entries(e.query).filter(([, v]) => v !== undefined && v !== null && v !== "")) : {};
  const qs = Object.keys(q).length ? "?" + new URLSearchParams(q).toString() : "";
  let code = "";
  if (cgLang === "python") {
    const fn = { GET: "get", PUT: "put", POST: "post", DELETE: "delete" }[e.method];
    const args = [`"${path}"`];
    if (e.json !== undefined && fn !== "get" && fn !== "delete") args.push(pyLiteral(e.json));
    for (const [k, v] of Object.entries(q)) args.push(`${k}=${pyLiteral(isNaN(v) || v === "" ? v : Number(v))}`);
    code = `from glados_pycromanager.api.client import GladosClient\n\ng = GladosClient.connect()\nresult = g.${fn}(${args.join(", ")})`;
    if (e.contentType && !e.contentType.startsWith("application/json")) code = `from glados_pycromanager.api.client import GladosClient\n\ng = GladosClient.connect()\nimage, frame = g._image("${path}"${Object.entries(q).filter(([k]) => k !== "format").map(([k, v]) => `, ${k}=${pyLiteral(v)}`).join("")})`;
  } else if (cgLang === "matlab") {
    const params = Object.keys(q).length ? `struct(${Object.entries(q).map(([k, v]) => `'${k}', ${matLiteral(isNaN(v) || v === "" ? v : Number(v))}`).join(", ")})` : "struct()";
    if (e.contentType && !e.contentType.startsWith("application/json")) {
      code = `g = glados.Client.connect();\nimg = g.getImage('${path}', ${params});`;
    } else {
      code = `g = glados.Client.connect();\nr = g.request('${e.method}', '${path}', ${e.json !== undefined ? matLiteral(e.json) : "[]"}, ${params});`;
    }
  } else if (cgLang === "curl") {
    const tok = g.token ? ` -H "Authorization: Bearer ${g.token}"` : "";
    const body = e.json !== undefined ? ` -H "Content-Type: application/json" -d '${JSON.stringify(e.json)}'` : "";
    code = `curl -X ${e.method}${tok}${body} "${location.origin}/api/v1${path}${qs}"`;
  } else {
    code = `import { GladosClient } from "${location.origin}/static/glados.js";\nconst g = new GladosClient("${location.origin}"${g.token ? `, "${g.token}"` : ""});\nconst r = await g.request("${e.method}", "${path}", { ${Object.keys(q).length ? `query: ${JSON.stringify(q)}, ` : ""}${e.json !== undefined ? `json: ${JSON.stringify(e.json)}` : ""} });`;
  }
  $("cgOut").textContent = code;
}

// ------------------------------------------------------------ live view

let stream = null, lastFrameCounter = 0, fpsCount = 0, fpsT0 = performance.now(), fps = 0, liveImg = null;
function startStream() {
  stream?.close(); stream = null;
  if (!$("streamOn").checked) return;
  stream = g.streamFrames((img) => {
    liveImg = img;
    const auto = $("autoContrast").checked;
    const [lo, hi] = drawImage($("liveCanvas"), img, { auto, min: num("cMin") ?? 0, max: num("cMax") ?? 65535 });
    if (auto) { $("cMin").value = Math.round(lo); $("cMax").value = Math.round(hi); }
    fpsCount++;
    const now = performance.now();
    if (now - fpsT0 > 1000) { fps = fpsCount * 1000 / (now - fpsT0); fpsCount = 0; fpsT0 = now; }
    lastFrameCounter = img.counter;
    $("liveInfo").textContent = `#${img.counter} · ${img.width}×${img.height} ${img.dtype} · ${img.source ?? ""} · ${fps.toFixed(1)} fps`;
  }, { maxHz: num("streamHz") || 15, bin: num("streamBin") || 1 });
}
["streamOn", "streamHz", "streamBin"].forEach((id) => $(id).addEventListener("change", startStream));
$("liveCanvas").addEventListener("mousemove", (e) => {
  if (!liveImg) return;
  const r = e.target.getBoundingClientRect();
  const x = Math.floor((e.clientX - r.left) / r.width * liveImg.width);
  const y = Math.floor((e.clientY - r.top) / r.height * liveImg.height);
  if (x >= 0 && y >= 0 && x < liveImg.width && y < liveImg.height) $("pixelReadout").textContent = `(${x}, ${y}) = ${liveImg.data[y * liveImg.width + x]}`;
});
on("liveOn", () => act("latestOut", () => g.put("/live", { on: true, wait: true })));
on("liveOff", () => act("latestOut", () => g.put("/live", { on: false, wait: true })));
on("liveStateBtn", () => act("latestOut", () => g.get("/live")));

on("snapBtn", () => act("snapOut", async () => {
  const r = await g.post("/snap", { exposure_ms: num("snapExposure"), show_in_napari: $("snapShow").checked });
  const img = await g.image("/images/snap");
  drawImage($("snapCanvas"), img);
  return { ...r, ...imgSummary(img) };
}));
document.querySelectorAll("[data-dl]").forEach((b) => b.addEventListener("click", () => download(b.dataset.dl, b.dataset.name)));

let latestCounter = null;
on("latestBtn", () => act("latestOut", async () => {
  const img = await g.image("/images/latest"); latestCounter = img.frame;
  drawImage($("latestCanvas"), img); return imgSummary(img);
}));
on("nextBtn", () => act("latestOut", async () => {
  const after = latestCounter ?? lastFrameCounter ?? 0;
  const img = await g.image("/images/latest", { after, timeout: 10 }); latestCounter = img.frame;
  drawImage($("latestCanvas"), img); return { after, ...imgSummary(img) };
}));
on("latestMetaBtn", () => act("latestOut", () => g.get("/images/latest/metadata")));

// ------------------------------------------------------------- hardware

on("expSet", () => act("expOut", () => g.put("/exposure", { exposure_ms: num("expInput") })));
on("expGet", () => act("expOut", async () => { const r = await g.get("/exposure"); $("expInput").value = r.exposure_ms; return r; }));
on("pxGet", () => act("expOut", () => g.get("/pixel-size")));

async function readXY() {
  return act("xyOut", async () => {
    const r = await g.get("/stage/xy");
    $("xyReadout").textContent = r.x == null ? "no XY" : `${r.x.toFixed(1)}\n${r.y.toFixed(1)}`;
    return r;
  });
}
async function readZ() {
  return act("zOut", async () => {
    const r = await g.get("/stage/z", { device: $("zDevice").value || undefined });
    $("zReadout").textContent = r.z == null ? "no Z" : `z ${r.z.toFixed(2)}`; return r;
  });
}
document.querySelectorAll("[data-jog]").forEach((b) => b.addEventListener("click", () => act("xyOut", async () => {
  const [dx, dy] = b.dataset.jog.split(",").map(Number); const step = num("xyStep") || 10;
  const r = await g.put("/stage/xy", { x: dx * step, y: dy * step, relative: true });
  $("xyReadout").textContent = `${r.x.toFixed(1)}\n${r.y.toFixed(1)}`; return r;
})));
on("xyGet", readXY);
on("stagesGet", () => act("xyOut", () => g.get("/stages")));
on("xyGo", () => act("xyOut", async () => { const r = await g.put("/stage/xy", { x: num("xyX"), y: num("xyY") }); readXY(); return r; }));
on("zUp", () => act("zOut", async () => { const r = await g.put("/stage/z", { z: num("zStep") || 1, relative: true, device: $("zDevice").value || null }); $("zReadout").textContent = `z ${r.z.toFixed(2)}`; return r; }));
on("zDown", () => act("zOut", async () => { const r = await g.put("/stage/z", { z: -(num("zStep") || 1), relative: true, device: $("zDevice").value || null }); $("zReadout").textContent = `z ${r.z.toFixed(2)}`; return r; }));
on("zGet", readZ);
on("zGo", () => act("zOut", async () => { const r = await g.put("/stage/z", { z: num("zAbs"), device: $("zDevice").value || null }); $("zReadout").textContent = `z ${r.z.toFixed(2)}`; return r; }));

async function loadConfigGroups() {
  return act("cfgOut", async () => {
    const groups = await g.get("/config-groups");
    const box = $("cfgList"); box.innerHTML = ""; box.classList.remove("muted");
    for (const grp of groups) {
      const label = document.createElement("label");
      label.textContent = grp.group + " ";
      const sel = document.createElement("select");
      for (const p of ["", ...grp.presets]) { const o = document.createElement("option"); o.value = o.textContent = p; sel.appendChild(o); }
      sel.value = grp.current ?? "";
      sel.addEventListener("change", () => act("cfgOut", async () => {
        const r = await g.put(`/config-groups/${enc(grp.group)}`, { preset: sel.value });
        sel.value = r.current ?? ""; return r;
      }));
      const info = document.createElement("button"); info.textContent = "↻"; info.className = "ghost"; info.title = "GET this group";
      info.addEventListener("click", (e) => { e.preventDefault(); act("cfgOut", async () => { const r = await g.get(`/config-groups/${enc(grp.group)}`); sel.value = r.current ?? ""; return r; }); });
      label.append(sel, info); box.appendChild(label);
    }
    return undefined;
  });
}
on("cfgRefresh", loadConfigGroups);
onEvent((ev) => { if (ev.topic === "config" && tabLoaded.has("hardware")) loadConfigGroups(); });

async function readRoi() {
  const r = await g.get("/roi");
  $("roiX").value = r.x; $("roiY").value = r.y; $("roiW").value = r.width; $("roiH").value = r.height; return r;
}
on("roiGet", () => act("roiOut", readRoi));
on("roiSet", () => act("roiOut", () => g.put("/roi", { x: num("roiX"), y: num("roiY"), width: num("roiW"), height: num("roiH") })));
on("roiClear", () => act("roiOut", async () => { const r = await g.del("/roi"); await readRoi(); return r; }));

async function loadDevices() {
  return act("propOut", async () => {
    const devs = await g.get("/devices");
    const sel = $("devSelect"); const prev = sel.value; sel.innerHTML = "";
    for (const d of devs) { const o = document.createElement("option"); o.value = d.device; o.textContent = d.device; sel.appendChild(o); }
    if (prev && devs.some((d) => d.device === prev)) sel.value = prev;
    await loadProperties(); return undefined;
  });
}
async function loadProperties() {
  const dev = $("devSelect").value; if (!dev) return;
  const props = await g.get(`/devices/${enc(dev)}/properties`);
  const tbody = $("propTable").querySelector("tbody"); tbody.innerHTML = "";
  const filt = $("propFilter").value.toLowerCase();
  for (const p of props) {
    if (filt && !p.name.toLowerCase().includes(filt)) continue;
    const tr = document.createElement("tr"); if (p.read_only) tr.className = "ro";
    const td = (t) => { const c = document.createElement("td"); if (t !== undefined) c.textContent = t; return c; };
    tr.appendChild(td(p.name));
    const vc = td(); let input;
    if (p.read_only) vc.textContent = p.value;
    else if (p.kind === "enum" && p.options?.length) {
      input = document.createElement("select");
      for (const o of p.options) { const op = document.createElement("option"); op.value = op.textContent = o; input.appendChild(op); }
      input.value = p.value;
    } else { input = document.createElement("input"); input.value = p.value; }
    if (input) vc.appendChild(input);
    tr.appendChild(vc);
    tr.appendChild(td(p.kind === "range" ? `${p.min} – ${p.max}` : p.read_only ? "read-only" : "enum"));
    const ac = td();
    if (input) {
      const b = document.createElement("button"); b.textContent = "Set";
      b.addEventListener("click", () => act("propOut", async () => { const r = await g.put(`/devices/${enc(dev)}/properties/${enc(p.name)}`, { value: input.value }); input.value = r.value; return r; }));
      const rd = document.createElement("button"); rd.textContent = "↻"; rd.className = "ghost";
      rd.addEventListener("click", () => act("propOut", async () => { const r = await g.get(`/devices/${enc(dev)}/properties/${enc(p.name)}`); input.value = r.value; return r; }));
      ac.append(b, rd);
    }
    tr.appendChild(ac); tbody.appendChild(tr);
  }
}
on("devRefresh", loadDevices);
$("devSelect").addEventListener("change", () => act("propOut", loadProperties));
$("propFilter").addEventListener("input", () => act("propOut", loadProperties));

// ------------------------------------------------------------------ MDA

// "r2 p r1 z t" or "tpcz" -> ["r2","p","r1","z","t"] / ["t","p","c","z"]
function mdaLoopOrder() {
  const out = [];
  for (const part of ($("mdaOrder").value || "tpcz").split(/[\s,>]+/).filter(Boolean)) {
    if (/^r\d+$/.test(part)) out.push(part); else out.push(...part);
  }
  return out;
}
// "r1=10, r2=3:5" -> {r1: {count: 10}, r2: {count: 3, interval_s: 5}}
function mdaRepeats() {
  const out = {};
  for (const part of $("mdaRepeats").value.split(",").map((s) => s.trim()).filter(Boolean)) {
    const m = part.match(/^(r\d+)\s*=\s*(\d+)(?:\s*:\s*([\d.]+))?$/);
    if (!m) throw new Error(`repeats: cannot read "${part}" (use r1=10 or r1=10:5)`);
    out[m[1]] = { count: Number(m[2]), interval_s: m[3] ? Number(m[3]) : 0 };
  }
  return out;
}
function mdaSequence() {
  if ($("mdaRawToggle").checked) return JSON.parse($("mdaJson").value);
  const seq = { axis_order: mdaLoopOrder().filter((t) => !/^r\d+$/.test(t)).join("") || "tpcz" };
  if ($("mdaT").checked) seq.time_plan = { interval: num("mdaTInt") ?? 0, loops: num("mdaTLoops") ?? 1 };
  if ($("mdaZ").checked) seq.z_plan = { range: num("mdaZRange") ?? 0, step: num("mdaZStep") ?? 1 };
  if ($("mdaC").checked) {
    const presets = $("mdaCPresets").value.split(",").map((s) => s.trim()).filter(Boolean);
    const exp = num("mdaCExp");
    seq.channels = presets.map((c) => ({ group: $("mdaCGroup").value || "Channel", config: c, ...(exp ? { exposure: exp } : {}) }));
  }
  if ($("mdaP").checked) {
    seq.stage_positions = $("mdaPList").value.split("\n").map((l) => l.split(",").map(Number)).filter((p) => p.length >= 2 && p.every(Number.isFinite))
      .map(([x, y, z]) => (z === undefined ? { x, y } : { x, y, z }));
  }
  return seq;
}
$("mdaRawToggle").addEventListener("change", () => {
  const raw = $("mdaRawToggle").checked;
  if (raw) {
    $("mdaRawToggle").checked = false;  // build from the form fields
    const seq = mdaSequence();
    $("mdaRawToggle").checked = true;
    $("mdaJson").value = JSON.stringify(seq, null, 2);
  }
  $("mdaJson").classList.toggle("hidden", !raw); $("mdaForm").classList.toggle("hidden", raw);
});
on("mdaPAdd", async () => { const r = await g.get("/stage/xy"); $("mdaPList").value += `${$("mdaPList").value && !$("mdaPList").value.endsWith("\n") ? "\n" : ""}${r.x}, ${r.y}`; $("mdaP").checked = true; });

let mdaTotal = null, mdaFrames = 0;
on("mdaStart", () => act("mdaOut", async () => {
  const body = { sequence: mdaSequence(), layer_name: $("mdaLayer").value || null, exposure_ms: num("mdaExp") };
  if ($("mdaFolder").value) body.save = { folder: $("mdaFolder").value, name: $("mdaName").value || "api_test" };
  body.store_metadata = $("mdaStoreMeta").checked;
  if ($("mdaArmOnce").checked) body.arm_once = true;
  const repeats = mdaRepeats();
  if (Object.keys(repeats).length) { body.repeats = repeats; body.loop_order = mdaLoopOrder(); }
  const r = await g.post("/mda", body);
  mdaTotal = r.events; mdaFrames = 0; $("mdaBar").style.width = "0%";
  return r;
}));
on("mdaCancel", () => act("mdaOut", () => g.del("/mda")));
on("mdaState", () => act("mdaOut", () => g.get("/mda")));
onEvent((ev) => {
  if (ev.topic === "frame" && ev.type === "mda" && mdaTotal) {
    // frame events are rate limited; the counter difference gives the true progress
    g.get("/mda").then((s) => { const n = s.last?.frames_received ?? 0; $("mdaBar").style.width = `${Math.min(100, 100 * n / mdaTotal)}%`; }).catch(() => {});
  }
  if (ev.topic === "mda" && ev.type === "finished") {
    $("mdaBar").style.width = "100%"; show("mdaOut", ev);
    if (tabLoaded.has("mda")) act("mdaLastOut", loadLast);
  }
});

async function loadLast() {
  const r = await g.get("/mda/last");
  const box = $("mdaSliders"); box.innerHTML = "";
  const sliders = [];
  if (r.kind === "ndtiff" && r.axes) {
    for (const [axis, values] of Object.entries(r.axes)) {
      const vals = Array.isArray(values) ? values : [values];
      sliders.push({ axis, vals });
    }
  } else if (r.kind === "zarr" && r.shape) {
    r.shape.slice(0, -2).forEach((n, i) => sliders.push({ axis: `index${i}`, vals: [...Array(n).keys()] }));
  }
  for (const s of sliders) {
    const label = document.createElement("label");
    const range = document.createElement("input"); range.type = "range"; range.min = 0; range.max = s.vals.length - 1; range.value = 0;
    const val = document.createElement("span"); val.textContent = s.vals[0];
    range.addEventListener("input", () => { val.textContent = s.vals[range.value]; showLastFrame(r.kind, sliders); });
    s.range = range; label.append(`${s.axis} `, range, val); box.appendChild(label);
  }
  if (r.kind) showLastFrame(r.kind, sliders);
  return r;
}
let lastFrameReq = 0;
async function showLastFrame(kind, sliders) {
  const id = ++lastFrameReq;
  const query = {};
  if (kind === "ndtiff") for (const s of sliders) query[s.axis] = s.vals[s.range.value];
  else query.index = sliders.map((s) => s.range.value).join(",");
  try {
    const img = await g.image("/mda/last/frame", query);
    if (id !== lastFrameReq) return;
    drawImage($("mdaCanvas"), img); show("mdaFrameOut", { query, ...imgSummary(img) });
  } catch (e) { show("mdaFrameOut", e.message, true); }
}
on("mdaLast", () => act("mdaLastOut", loadLast));
on("mdaLastMeta", () => act("mdaLastOut", async () => {
  const r = await g.get("/mda/last/metadata", { frames: true });
  const { device_properties, ...summary } = r.summary;
  return { ...summary, device_properties: `${Object.keys(device_properties || {}).length} devices (in the file)`,
           columns: r.columns, first_rows: (r.rows || []).slice(0, 5) };
}));

// -------------------------------------------------------------- recipes

async function loadExamples() {
  return act("recipeOut", async () => {
    const ex = await g.get("/recipes/examples");
    const sel = $("recipeExamples"); sel.innerHTML = "";
    for (const e of ex) { const o = document.createElement("option"); o.value = e.path; o.textContent = e.name; sel.appendChild(o); }
    if (ex.length && !$("recipePath").value) $("recipePath").value = ex[0].path;
    return undefined;
  });
}
$("recipeExamples").addEventListener("change", () => { $("recipePath").value = $("recipeExamples").value; });
on("recipeExamplesBtn", loadExamples);
function renderNodes(state) {
  const tbody = $("nodeTable").querySelector("tbody"); tbody.innerHTML = "";
  for (const n of state.nodes || []) {
    const tr = document.createElement("tr"); tr.dataset.node = n.name;
    tr.innerHTML = "<td></td><td></td><td></td>";
    tr.children[0].textContent = n.name; tr.children[1].textContent = n.type;
    tr.children[2].textContent = n.status; tr.children[2].className = `status-${n.status}`;
    tbody.appendChild(tr);
  }
}
async function loadRecipeState() { return act("recipeOut", async () => { const s = await g.get("/recipes/state"); renderNodes(s); return { ...s, nodes: `${s.nodes.length} nodes` }; }); }
on("recipeLoad", () => act("recipeOut", async () => { const s = await g.post("/recipes/load", { path: $("recipePath").value }); renderNodes(s); return { ...s, nodes: `${s.nodes.length} nodes` }; }));
on("recipeRun", () => act("recipeOut", async () => { const s = await g.post("/recipes/run", { mode: $("recipeMode").value }); renderNodes(s); return { ...s, nodes: `${s.nodes.length} nodes` }; }));
on("recipeStop", () => act("recipeOut", async () => { const s = await g.post("/recipes/stop"); renderNodes(s); return { ...s, nodes: `${s.nodes.length} nodes` }; }));
on("recipeState", loadRecipeState);
onEvent((ev) => {
  if (ev.topic !== "recipe") return;
  if (ev.type === "node") {
    const tr = $("nodeTable").querySelector(`tr[data-node="${CSS.escape(ev.data.name)}"]`);
    if (tr) { tr.children[2].textContent = ev.data.status; tr.children[2].className = `status-${ev.data.status}`; }
  } else if (tabLoaded.has("recipes")) {
    loadRecipeState();
    if (ev.type === "variable_set") loadVariables();
  }
});

async function loadVariables() {
  return act("recipeOut", async () => {
    const vars = await g.get("/recipes/variables");
    const tbody = $("varTable").querySelector("tbody"); tbody.innerHTML = "";
    for (const v of vars) {
      const tr = document.createElement("tr");
      tr.innerHTML = "<td></td><td></td><td></td><td></td>";
      tr.children[0].textContent = v.name;
      const input = document.createElement("input"); input.value = JSON.stringify(v.value); tr.children[1].appendChild(input);
      tr.children[2].textContent = (v.type || []).join(", ");
      const b = document.createElement("button"); b.textContent = "Set";
      b.addEventListener("click", () => act("recipeOut", () => g.put(`/recipes/variables/${enc(v.name)}`, { value: parseLoose(input.value) })));
      tr.children[3].appendChild(b); tbody.appendChild(tr);
    }
    return undefined;
  });
}
function parseLoose(s) { try { return JSON.parse(s); } catch { return s; } }
on("varRefresh", loadVariables);
on("varSet", () => act("recipeOut", async () => { const r = await g.put(`/recipes/variables/${enc($("varName").value)}`, { value: parseLoose($("varValue").value) }); loadVariables(); return r; }));
on("varGetOne", () => act("recipeOut", () => g.get(`/recipes/variables/${enc($("varName").value)}`)));
on("coreVarRefresh", () => act("coreVarOut", () => g.get("/recipes/core-variables")));

// ----------------------------------------------------------- RT analysis

let rtMethods = [], rtSelected = null;
async function loadRtMethods() {
  return act("rtOut", async () => {
    rtMethods = await g.get("/rt/methods");
    const tbody = $("rtTable").querySelector("tbody"); tbody.innerHTML = "";
    for (const m of rtMethods) {
      const tr = document.createElement("tr"); tr.className = "clickable" + (m.function === rtSelected ? " sel" : "");
      tr.innerHTML = "<td></td><td></td><td></td>";
      tr.children[0].textContent = m.display_name; tr.children[1].textContent = m.function;
      tr.children[2].textContent = m.running ? "running" : ""; tr.children[2].className = m.running ? "status-running" : "";
      tr.addEventListener("click", () => selectRt(m.function));
      tbody.appendChild(tr);
    }
    if (rtSelected) selectRt(rtSelected, false);
    return undefined;
  });
}
function selectRt(fn, rerender = true) {
  rtSelected = fn;
  const m = rtMethods.find((x) => x.function === fn); if (!m) return;
  $("rtTitle").textContent = `${m.display_name}${m.running ? " (running)" : ""}`;
  $("rtTable").querySelectorAll("tr").forEach((tr) => tr.classList.toggle("sel", tr.children[1]?.textContent === fn));
  if (!rerender) return;
  const form = $("rtParams"); form.innerHTML = "";
  for (const kw of m.kwargs) {
    const label = document.createElement("label"); label.textContent = kw.display_name || kw.name; label.title = kw.description;
    let input;
    const current = m.params[kw.name];
    if (kw.choices) { input = document.createElement("select"); for (const c of kw.choices) input.add(new Option(c, c)); input.value = String(current ?? kw.default ?? kw.choices[0]); }
    else if (kw.type === "bool") { input = document.createElement("input"); input.type = "checkbox"; input.checked = String(current ?? kw.default).toLowerCase() === "true"; }
    else { input = document.createElement("input"); input.className = "txt"; input.value = current ?? kw.default ?? ""; if (kw.type === "int" || kw.type === "float") input.type = "number"; input.step = "any"; }
    input.dataset.kw = kw.name; input.dataset.type = kw.type || "";
    const parts = [label, input];
    if (kw.description) { const d = document.createElement("div"); d.className = "desc"; d.textContent = kw.description; parts.push(d); }
    for (const p of parts) p.dataset.row = kw.name;
    form.append(...parts);
    input.addEventListener("change", () => rtApplyVisibility(m));
  }
  if (!m.kwargs.length) form.innerHTML = '<span class="muted">no parameters</span>';
  rtApplyVisibility(m);
}
// Mirror of autonomous/kwarg_conditions.py's visible_if rule: every key must match,
// a list matches any value, a hidden controller hides its dependents; a list of
// condition objects is an OR of them.
function rtApplyVisibility(m) {
  const values = {}; $("rtParams").querySelectorAll("[data-kw]").forEach((i) => { values[i.dataset.kw] = i.type === "checkbox" ? String(i.checked) : i.value; });
  const byName = Object.fromEntries(m.kwargs.map((k) => [k.name, k]));
  const norm = (v, t) => t === "bool" ? String(v).toLowerCase() === "true" : (t === "int" || t === "float") ? Number(v) : String(v);
  const memo = {};
  const visible = (name, seen = new Set()) => {
    if (name in memo) return memo[name];
    const kw = byName[name]; if (!kw || !kw.visible_if) return (memo[name] = true);
    if (seen.has(name)) return false; seen.add(name);
    const met = (conds) => Object.entries(conds).every(([ctrl, want]) => {
      const c = byName[ctrl]; if (!c) return true;
      if (!visible(ctrl, seen)) return false;
      const options = Array.isArray(want) ? want : [want];
      return options.some((o) => norm(o, c.type) === norm(values[ctrl] ?? c.default, c.type));
    });
    const alts = (Array.isArray(kw.visible_if) ? kw.visible_if : [kw.visible_if]).filter((a) => a && Object.keys(a).length);
    return (memo[name] = !alts.length || alts.some(met));
  };
  $("rtParams").querySelectorAll("[data-row]").forEach((el) => { el.style.display = visible(el.dataset.row) ? "" : "none"; });
}
function rtParams() {
  const out = {};
  $("rtParams").querySelectorAll("[data-kw]").forEach((i) => { out[i.dataset.kw] = i.type === "checkbox" ? i.checked : i.value; });
  return out;
}
on("rtRefresh", loadRtMethods);
on("rtRunning", () => act("rtOut", () => g.get("/rt/running")));
on("rtActivate", () => act("rtOut", async () => { const r = await g.post(`/rt/${enc(rtSelected)}/activate`, { params: rtParams() }); loadRtMethods(); return r; }));
on("rtDeactivate", () => act("rtOut", async () => { const r = await g.post(`/rt/${enc(rtSelected)}/deactivate`); loadRtMethods(); return r; }));
on("rtSetParams", () => act("rtOut", () => g.put(`/rt/${enc(rtSelected)}/params`, { params: rtParams() })));
on("rtInfo", () => act("rtOut", () => g.get(`/rt/${enc(rtSelected)}`)));
on("rtResult", () => act("rtOut", () => g.get(`/rt/${enc(rtSelected)}/result`)));
on("rtResultImg", () => act("rtOut", async () => { const img = await g.image(`/rt/${enc(rtSelected)}/result/image`); drawImage($("rtCanvas"), img); return imgSummary(img); }));
onEvent((ev) => {
  if (ev.topic === "rt" && ev.type === "result" && ev.data.function === rtSelected) show("rtOut", ev.data);
  if (ev.topic === "rt" && (ev.type === "activated" || ev.type === "deactivated") && tabLoaded.has("rt")) loadRtMethods();
});

// --------------------------------------------------------------- napari

async function loadLayers() {
  return act("layerOut", async () => {
    const layers = await g.get("/napari/layers");
    const tbody = $("layerTable").querySelector("tbody"); tbody.innerHTML = "";
    for (const l of layers) {
      const tr = document.createElement("tr");
      tr.innerHTML = "<td></td><td></td><td></td><td></td><td></td>";
      tr.children[0].textContent = l.name; tr.children[1].textContent = l.kind;
      tr.children[2].textContent = Array.isArray(l.shape) ? l.shape.join("×") : l.shape; tr.children[3].textContent = l.dtype ?? "";
      if (["image", "labels", "fastimage"].includes(l.kind)) {
        const b = document.createElement("button"); b.textContent = "Preview";
        b.addEventListener("click", () => act("layerOut", async () => {
          const idx = Array.isArray(l.shape) && l.shape.length > 2 ? Array(l.shape.length - 2).fill(0).join(",") : undefined;
          const img = await g.image(`/napari/layers/${enc(l.name)}/data`, { index: idx });
          drawImage($("layerCanvas"), img); return imgSummary(img);
        }));
        tr.children[4].appendChild(b);
      }
      const d = document.createElement("button"); d.textContent = "✕"; d.className = "ghost danger"; d.title = "Remove layer";
      d.addEventListener("click", () => act("layerOut", async () => { const r = await g.del(`/napari/layers/${enc(l.name)}`); loadLayers(); return r; }));
      tr.children[4].appendChild(d); tbody.appendChild(tr);
    }
    return undefined;
  });
}
on("layersRefresh", loadLayers);
onEvent((ev) => { if (ev.topic === "napari" && tabLoaded.has("napari")) loadLayers(); });
on("dimsGet", () => act("layerOut", () => g.get("/napari/dims")));
on("dimsSet", () => act("layerOut", () => g.put("/napari/dims", {
  axes: $("dimsAxes").value.split(",").map(Number), values: $("dimsValues").value.split(",").map(Number) })));

on("upFileBtn", () => act("upOut", async () => {
  const f = $("upFile").files[0]; if (!f) throw new Error("choose a file");
  const r = await g.uploadLayerFile($("upName").value, f, { kind: $("upKind").value, colormap: $("upCmap").value || undefined });
  return r;
}));
on("patBtn", () => act("upOut", async () => {
  const n = Math.max(8, Math.min(4096, num("patSize") || 256));
  const data = new Uint16Array(n * n); const type = $("patType").value;
  for (let y = 0; y < n; y++) for (let x = 0; x < n; x++) {
    const dx = x - n / 2, dy = y - n / 2, r = Math.sqrt(dx * dx + dy * dy);
    data[y * n + x] = type === "rings" ? 2000 + 1500 * Math.cos(r / 6) : type === "gradient" ? (x + y) * 60000 / (2 * n) : Math.random() * 4000 + 1000;
  }
  drawImage($("layerCanvas"), { width: n, height: n, data });
  const r = await g.putLayer($("upName").value, data, [n, n], "uint16", { kind: $("upKind").value, colormap: $("upCmap").value || undefined });
  return r;
}));
on("ptsBtn", () => act("upOut", async () => {
  const n = num("ptsN") || 25; const size = lastStatus?.hardware?.image_shape || [512, 512];
  const pts = Array.from({ length: n }, () => [Math.random() * size[0], Math.random() * size[1]]);
  return g.put(`/napari/layers/${enc($("upName").value + " points")}/vector`, { kind: "points", data: pts, face_color: "yellow", size: 8 });
}));

// -------------------------------------------------------- signals & system

on("sigSend", () => act("sigOut", () => g.post(`/signals/${enc($("sigName").value)}`, { value: parseLoose($("sigValue").value), as_variable: $("sigVar").checked })));
on("sigList", () => act("sigOut", () => g.get("/signals")));
on("execRun", () => act("execOut", () => g.post("/exec", { code: $("execCode").value })));
on("sysPing", () => act("sysOut", () => g.get("/ping")));
on("sysStatus", () => act("sysOut", () => g.get("/status")));
on("sysCaps", () => act("sysOut", async () => { const c = await g.get("/capabilities"); $("execNote").textContent = c.exec_enabled ? "exec is enabled." : "exec is disabled (api_config.allow_exec)."; return c; }));
on("sysPoll", () => act("sysOut", async () => {
  const { last_seq } = await g.get("/events");
  return g.get("/events", { since: Math.max(0, last_seq - 20), timeout: 5 });
}));

// ------------------------------------------------------- all endpoints

let spec = null;
function resolveRef(schema) {
  let s = schema; let guard = 0;
  while (s && s.$ref && guard++ < 10) s = s.$ref.split("/").slice(1).reduce((o, k) => o[k], spec);
  return s || {};
}
function exampleFor(schema, depth = 0) {
  const s = resolveRef(schema);
  if (depth > 5) return null;
  if (s.default !== undefined) return s.default;
  if (s.example !== undefined) return s.example;
  if (s.anyOf) return exampleFor(s.anyOf.find((x) => x.type !== "null") || s.anyOf[0], depth + 1);
  if (s.enum) return s.enum[0];
  switch (s.type) {
    case "object": {
      const out = {};
      for (const [k, v] of Object.entries(s.properties || {})) if ((s.required || []).includes(k) || depth === 0) out[k] = exampleFor(v, depth + 1);
      return out;
    }
    case "array": return [];
    case "integer": case "number": return 0;
    case "boolean": return false;
    case "string": return "";
    default: return null;
  }
}
async function buildEndpointList() {
  spec = await (await fetch("/openapi.json")).json();
  const list = $("epList"); list.innerHTML = "";
  const ops = [];
  for (const [path, item] of Object.entries(spec.paths)) {
    for (const [method, op] of Object.entries(item)) ops.push({ path: path.replace("/api/v1", ""), full: path, method: method.toUpperCase(), op });
  }
  ops.push({ path: "/events", method: "WS", op: { summary: "Event push (used by the Events panel)", tags: ["system"] } });
  ops.push({ path: "/stream/frames", method: "WS", op: { summary: "Binary live frames (used by the Live view)", tags: ["images"] } });
  const curated = new Set(CURATED);
  const covered = ops.filter((o) => curated.has(`${o.method} ${o.path}`)).length;
  $("epCoverage").textContent = `${ops.length} operations · ${covered} with a curated control`;
  for (const o of ops) {
    const det = document.createElement("details"); det.className = "ep"; det.dataset.search = `${o.method} ${o.path} ${o.op.summary || ""}`.toLowerCase();
    det.innerHTML = `<summary><span class="verb ${o.method}">${o.method}</span><span class="path"></span><span class="sum"></span>${curated.has(`${o.method} ${o.path}`) ? '<span class="cur">✓ curated</span>' : ""}</summary><div class="body"></div>`;
    det.querySelector(".path").textContent = o.path; det.querySelector(".sum").textContent = o.op.summary || "";
    det.addEventListener("toggle", () => { if (det.open && !det.dataset.built) { det.dataset.built = 1; buildOpForm(det.querySelector(".body"), o); } }, { once: false });
    list.appendChild(det);
  }
}
$("epFilter").addEventListener("input", () => {
  const f = $("epFilter").value.toLowerCase();
  document.querySelectorAll("#epList .ep").forEach((d) => d.classList.toggle("hidden", f && !d.dataset.search.includes(f)));
});
function buildOpForm(body, o) {
  if (o.method === "WS") { body.innerHTML = `<p class="muted">WebSocket endpoint; see the Events panel and the Live view.</p>`; return; }
  if (o.op.description) { const p = document.createElement("p"); p.className = "muted small"; p.textContent = o.op.description; body.appendChild(p); }
  const form = document.createElement("form"); form.className = "params";
  for (const prm of o.op.parameters || []) {
    const label = document.createElement("label"); label.textContent = `${prm.name} (${prm.in})${prm.required ? " *" : ""}`;
    const s = resolveRef(prm.schema); const real = s.anyOf ? resolveRef(s.anyOf.find((x) => x.type !== "null") || s.anyOf[0]) : s;
    let input;
    if (real.enum) { input = document.createElement("select"); for (const v of ["", ...real.enum]) { const op = document.createElement("option"); op.value = op.textContent = v; input.appendChild(op); } }
    else if (real.type === "boolean") { input = document.createElement("select"); for (const v of ["", "true", "false"]) { const op = document.createElement("option"); op.value = op.textContent = v; input.appendChild(op); } }
    else { input = document.createElement("input"); input.className = "txt"; if (real.type === "integer" || real.type === "number") { input.type = "number"; input.step = "any"; } }
    if (s.default !== undefined && s.default !== null) input.value = String(s.default);
    input.dataset.name = prm.name; input.dataset.in = prm.in;
    form.append(label, input);
    if (prm.description) { const d = document.createElement("div"); d.className = "desc"; d.textContent = prm.description; form.appendChild(d); }
  }
  body.appendChild(form);
  const rb = o.op.requestBody?.content || {};
  let jsonArea = null, fileInput = null;
  if (rb["application/json"]) {
    jsonArea = document.createElement("textarea"); jsonArea.className = "code"; jsonArea.rows = 6;
    jsonArea.value = JSON.stringify(exampleFor(rb["application/json"].schema), null, 2);
    body.appendChild(jsonArea);
  } else if (rb["application/octet-stream"]) {
    fileInput = document.createElement("input"); fileInput.type = "file"; body.appendChild(fileInput);
  }
  const row = document.createElement("div"); row.className = "row wrap";
  const send = document.createElement("button"); send.className = "primary"; send.textContent = "Send";
  row.appendChild(send); body.appendChild(row);
  const out = document.createElement("pre"); out.className = "out"; body.appendChild(out);
  const canvas = document.createElement("canvas"); canvas.className = "thumb hidden"; body.appendChild(canvas);
  send.addEventListener("click", async () => {
    let path = o.path; const query = {};
    for (const i of form.querySelectorAll("[data-name]")) {
      if (i.dataset.in === "path") path = path.replace(`{${i.dataset.name}}`, enc(i.value));
      else if (i.value !== "") query[i.dataset.name] = i.value;
    }
    const opts = { query, raw: true };
    try {
      if (jsonArea && jsonArea.value.trim()) opts.json = JSON.parse(jsonArea.value);
      if (fileInput) { if (!fileInput.files[0]) throw new Error("choose a file"); opts.body = await fileInput.files[0].arrayBuffer(); opts.headers = { "Content-Type": "application/octet-stream" }; }
      const r = await g.request(o.method, path, opts);
      canvas.classList.add("hidden"); out.classList.remove("err");
      if (r.contentType.startsWith("application/json")) out.textContent = JSON.stringify(r.data, null, 2);
      else if (r.headers.get("x-glados-shape") && (query.format ?? "raw") === "raw") {
        const img = decodeRawImage(r.bytes, r.headers); canvas.classList.remove("hidden"); drawImage(canvas, img); out.textContent = JSON.stringify(imgSummary(img), null, 2);
      } else if (r.contentType.startsWith("image/png")) {
        canvas.classList.remove("hidden"); const bmp = await createImageBitmap(new Blob([r.bytes])); canvas.width = bmp.width; canvas.height = bmp.height; canvas.getContext("2d").drawImage(bmp, 0, 0); out.textContent = `PNG ${bmp.width}×${bmp.height}`;
      } else out.textContent = `${r.contentType}, ${r.bytes?.byteLength ?? 0} bytes`;
    } catch (e) { out.textContent = e.message; out.classList.add("err"); }
  });
}

// ----------------------------------------------------------------- start

startEvents();
startStream();
refreshStatus();
const firstTab = store.get("glados.tab", "live");
document.querySelector(`#tabs button[data-tab="${firstTab}"]`)?.click();
export { typedArray };
