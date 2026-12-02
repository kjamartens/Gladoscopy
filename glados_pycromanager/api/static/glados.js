// Glados external API -- JavaScript client (browser, no dependencies).
//
//   import { GladosClient } from "/static/glados.js";
//   const g = new GladosClient("http://127.0.0.1:8765", token);
//   const status = await g.get("/status");
//   await g.put("/live", { on: true });
//   const frame = await g.image("/images/latest");      // {width, height, dtype, data, frame}
//   g.subscribe(ev => console.log(ev), "mda,recipe");    // WebSocket events, auto-reconnect
//   g.streamFrames(frame => draw(frame), { maxHz: 15 }); // binary live frames
//
// From another origin (your own web app) a token is always required, or the
// origin must be listed in the Glados setting api_config.allowed_origins.

const DTYPES = {
  uint8: Uint8Array, int8: Int8Array, uint16: Uint16Array, int16: Int16Array,
  uint32: Uint32Array, int32: Int32Array, float32: Float32Array, float64: Float64Array,
  bool: Uint8Array,
};

export class GladosError extends Error {
  constructor(status, error, detail) {
    super(`HTTP ${status} ${error}: ${detail}`);
    this.status = status; this.error = error; this.detail = detail;
  }
}

export function typedArray(buffer, dtype) {
  const T = DTYPES[dtype];
  if (!T) throw new Error(`unsupported dtype ${dtype}`);
  return new T(buffer);
}

export class GladosClient {
  constructor(base = "", token = "") {
    this.base = base.replace(/\/$/, "");
    this.token = token;
    this.onRequest = null;   // (entry) => void, for logging
    this.lastCommandSeq = null;
  }

  url(path, query) {
    let u = `${this.base}/api/v1${path}`;
    if (query) {
      const q = new URLSearchParams();
      for (const [k, v] of Object.entries(query)) {
        if (v !== undefined && v !== null && v !== "") q.append(k, String(v));
      }
      const s = q.toString();
      if (s) u += (u.includes("?") ? "&" : "?") + s;
    }
    return u;
  }

  wsUrl(path, query = {}) {
    const q = { ...query };
    if (this.token) q.token = this.token;
    const http = this.url(path, q);
    const abs = new URL(http, window.location.href);
    abs.protocol = abs.protocol === "https:" ? "wss:" : "ws:";
    return abs.toString();
  }

  // Low level: returns {status, ok, data, headers, ms, contentType, bytes}
  async request(method, path, { query, json, body, headers = {}, raw = false } = {}) {
    const h = { ...headers };
    if (this.token) h.Authorization = `Bearer ${this.token}`;
    let payload = body;
    if (json !== undefined) { h["Content-Type"] = "application/json"; payload = JSON.stringify(json); }
    const url = this.url(path, query);
    const t0 = performance.now();
    let resp, error;
    try {
      resp = await fetch(url, { method, headers: h, body: payload });
    } catch (e) { error = e; }
    const ms = performance.now() - t0;
    if (error) {
      const entry = { method, path, url, query, json, status: 0, ms, data: String(error) };
      this.onRequest?.(entry);
      throw new GladosError(0, "network", String(error));
    }
    const contentType = resp.headers.get("content-type") || "";
    let data, bytes;
    if (!raw && contentType.startsWith("application/json")) {
      const text = await resp.text();
      data = text ? JSON.parse(text) : null;
    } else {
      bytes = await resp.arrayBuffer();
      data = contentType.startsWith("application/json") ? JSON.parse(new TextDecoder().decode(bytes)) : null;
    }
    const seq = resp.headers.get("x-glados-seq");
    if (seq !== null && method !== "GET") this.lastCommandSeq = Number(seq);
    const entry = { method, path, url, query, json, status: resp.status, ms, data, contentType,
                    bytes: bytes ? bytes.byteLength : undefined };
    this.onRequest?.(entry);
    if (!resp.ok) {
      const d = data || {};
      throw new GladosError(resp.status, d.error || resp.statusText, d.detail || "");
    }
    return { status: resp.status, ok: resp.ok, data, headers: resp.headers, ms, contentType, bytes };
  }

  async get(path, query) { return (await this.request("GET", path, { query })).data; }
  async put(path, json, query) { return (await this.request("PUT", path, { json, query })).data; }
  async post(path, json, query) { return (await this.request("POST", path, { json, query })).data; }
  async del(path, query) { return (await this.request("DELETE", path, { query })).data; }

  // An image endpoint as {width, height, shape, dtype, data, frame}.
  async image(path, query = {}) {
    const r = await this.request("GET", path, { query: { ...query, format: "raw" }, raw: true });
    return decodeRawImage(r.bytes, r.headers);
  }

  // Upload a typed array as a napari layer.
  async putLayer(name, data, shape, dtype, query = {}) {
    return (await this.request("PUT", `/napari/layers/${encodeURIComponent(name)}`, {
      body: data, query: { ...query, shape: shape.join(","), dtype },
      headers: { "Content-Type": "application/octet-stream" },
    })).data;
  }

  async uploadLayerFile(name, file, query = {}) {
    return (await this.request("PUT", `/napari/layers/${encodeURIComponent(name)}`, {
      body: await file.arrayBuffer(), query,
      headers: { "Content-Type": "application/octet-stream" },
    })).data;
  }

  // Wait for an event (long-poll), resuming from the last command by default.
  async waitFor(name, { timeout = 60, since = null } = {}) {
    let seq = since ?? this.lastCommandSeq;
    if (seq === null || seq === undefined) seq = (await this.get("/events")).last_seq;
    const end = performance.now() + timeout * 1000;
    while (performance.now() < end) {
      const left = Math.min(25, (end - performance.now()) / 1000);
      const r = await this.get("/events", { since: seq, timeout: left.toFixed(1), topics: name });
      seq = r.last_seq;
      for (const ev of r.events) {
        if (`${ev.topic}.${ev.type}` === name || ev.topic === name) return ev;
      }
    }
    throw new Error(`no ${name} event within ${timeout}s`);
  }

  // Push events over a WebSocket; reconnects. Returns {close()}.
  subscribe(onEvent, topics = "", { onState } = {}) {
    let ws, closed = false, retry = 500;
    const open = () => {
      ws = new WebSocket(this.wsUrl("/events", topics ? { topics } : {}));
      ws.onopen = () => { retry = 500; onState?.("open"); };
      ws.onmessage = (m) => { try { onEvent(JSON.parse(m.data)); } catch (e) { console.error(e); } };
      ws.onclose = (e) => {
        onState?.("closed", e);
        if (!closed) setTimeout(open, retry = Math.min(retry * 2, 5000));
      };
    };
    open();
    return { close() { closed = true; ws?.close(); } };
  }

  // Binary live frames. Returns {close()}.
  streamFrames(onFrame, { maxHz = 15, bin = 1, onState } = {}) {
    let ws, closed = false, retry = 500;
    const open = () => {
      ws = new WebSocket(this.wsUrl("/stream/frames", { max_hz: maxHz, bin }));
      ws.binaryType = "arraybuffer";
      ws.onopen = () => { retry = 500; onState?.("open"); };
      ws.onmessage = (m) => {
        if (typeof m.data === "string") return;  // heartbeat
        const view = new DataView(m.data);
        const n = view.getUint32(0, true);
        const header = JSON.parse(new TextDecoder().decode(new Uint8Array(m.data, 4, n)));
        const pixels = m.data.slice(4 + n);
        onFrame({ ...header, height: header.shape[header.shape.length - 2],
                  width: header.shape[header.shape.length - 1],
                  data: typedArray(pixels, header.dtype) });
      };
      ws.onclose = (e) => {
        onState?.("closed", e);
        if (!closed) setTimeout(open, retry = Math.min(retry * 2, 5000));
      };
    };
    open();
    return { close() { closed = true; ws?.close(); } };
  }
}

export function decodeRawImage(buffer, headers) {
  const shape = headers.get("x-glados-shape").split(",").map(Number);
  const dtype = headers.get("x-glados-dtype");
  const frame = headers.get("x-glados-frame");
  return {
    shape, dtype, data: typedArray(buffer, dtype),
    height: shape.length >= 2 ? shape[shape.length - 2] : 1,
    width: shape[shape.length - 1],
    frame: frame === null ? null : Number(frame),
  };
}
