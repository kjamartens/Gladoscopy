# 2026-12-01 — External control API: requirements, design and server build

- **Asked:** a comprehensive API to run (parts of) Glados from other software, used from Python, MATLAB and a web
  page, both sending commands in and receiving data and events out. Only a running GUI instance for now, but
  boilerplate for headless use. Later in the session (rejecting the first plan): "also build a web-frontend where I
  can test everything".
- **Starting point:** two Explore agents found no existing control layer. The only IPC was the single-instance named
  pipe (`GUI/single_instance.py`, "activate" only). `fastapi`/`uvicorn`/`starlette`/`websockets` were not installed;
  tornado, pyzmq, aiohttp, httpx and flask were in `.venv` only transitively. No Qt signals existed for mode
  changes, frames, node status or RT results, so those became hook points.
- **Answers to the assistant's questions (AskUserQuestion):**
  - Transport: **FastAPI + uvicorn** (over tornado-based HTTP+WS and over ZeroMQ), for typed models and `/docs`.
  - Exposure: **localhost + optional token**.
  - v1 scope: all four groups offered, i.e. hardware + live/MDA, image data out, autonomous recipes, RT analysis +
    napari.
- **Result:** branch `feat/external-api` (from `main`, not from the unmerged `fix/repeated-mda-stale-view`), package
  `glados_pycromanager/api/` with 62 operations under `/api/v1`. Committed as `edbec3c` (see the merge note for how
  it reached `main`: PR #25, merged 2026-12-02).
- **Verified:** 70 API tests plus a full suite of 1546 passing on 2026-12-01; the running-app checks are in
  `2026-12-01_external-api-clients-and-verification.md`. The user-facing reference is `docs/developer/external-api.md`
  and the rules are in the CLAUDE.md "External API" section, so this note only records rationale.

![Diagram: Python, MATLAB and browser clients reach a uvicorn server thread, which calls the owner thread, the GUI thread and the event bus](img/2026-12-01_api-architecture.svg)
*Which code runs on which thread. Clients talk HTTP/WebSocket to the server thread; hardware goes through `ctx.mil()` / `ctx.on_owner` to the MicroscopeService owner thread, GUI work through `ctx.gui_call` to the Qt thread, and Glados hooks publish into the EventBus that the server reads back out.*

## Details

### Design rule (why it is built this way)
The API is "one more caller of the existing threading plumbing", nothing new: sync `def` handlers run on FastAPI's
pool, hardware goes through `microscope_proxy()` (owner thread), GUI/napari/nodz goes through the napari bridge with
`wait=True`. Nothing waits on the GUI thread, and nothing does a bridge-wait from the owner thread. This is why the
transport-free `api/ops/` modules are separate from the thin `api/routes/` wrappers, and why `ApiContext`
(`context.py`) has a `GuiContext` and a `HeadlessContext`.

### Package layout (as built)
`events.py` (thread-safe `EventBus`, seq numbers, ring of recent events, `wait_since` for long-polls, per-key rate
limit), `latest.py` (latest-frame slot, reference not copy), `context.py`, `serialize.py`, `auth.py`, `server.py`
(`ApiServer`: uvicorn in a daemon thread on a socket it binds itself), `runtime.py` (start/stop, discovery file),
`hooks.py`, `ops/{hardware,acquisition,recipes,rt,napari_ops,signals,system}.py`, `routes/*`, `headless.py`,
`client.py`, `static/`.

![Screenshot of the Glados API Console, Live & Snap tab: status chips, a live view of the demo camera and a Snap panel](img/2026-12-01_api-console_live-and-snap.jpeg)
*The web test console that the user asked for (`api/static/`), Live & Snap tab. It shows the header ("connected", pid, token field), status chips (backend MMCORE_PLUS, live off, MDA idle, exposure 15 ms, ROI 0,0,512,512, recipe none, RT none, frames 204), a 512x512 uint16 stripe image in the Live view and the still-empty Snap panel. The console is served by the same API server and the chips are fed by its status endpoint.*

### Decisions worth remembering
- **Events by seq, long-poll fallback:** MATLAB has no WebSocket client, so `GET /events?since=&timeout=` exists next
  to `WS /events`. Every response carries `X-Glados-Seq` so `wait_for` cannot miss an event a command caused.
- **Discovery file:** `api_runtime.json` (url + token) in AppData, read by `connect()` in all clients, modelled on
  Jupyter's runtime files. Removed on quit.
- **Images:** `raw` (headers carry shape/dtype/frame) is the default; `npy`, `png` and `json` (base64) also exist.
  `GET /images/latest?after=<counter>&timeout=` blocks for a newer frame (MATLAB "next frame" loop). The binary
  frame WebSocket is latest-wins: a slow client skips frames.
- **Signals in:** `POST /signals/{name}` becomes a Qt signal, an `external.signal` event and optionally a recipe
  global variable. A "Wait for external signal" recipe node was explicitly left as a follow-up in the plan.
- **Settings:** a hidden-by-default `ApiConfig` in `GUI/sharedFunctions.py` (only `enabled` visible in Advanced
  settings, default off), CLI `--api` / `--api-port`. Starts in `GUI_napari._on_startup_ready`, stops on
  `aboutToQuit` before the owner-thread service. A taken port logs and shows a napari warning without stopping the app.
- **Dependencies pinned in `pyproject.toml`:** `fastapi==0.165.0`, `uvicorn==0.55.0`, `websockets==17.4`, and
  `httpx==0.28.1` for `TestClient`; `api/static/*` added to package data.
- **uvicorn websockets backend** was switched to `websockets-sansio` during the first smoke test (the reason is not
  recorded in the transcript beyond that edit).

### Security decisions
![Flow chart of the guard: host check, public paths, token required test, token match, and the separate exec rule](img/2026-12-01_api-security-guard.svg)
*What `GuardMiddleware` (`api/server.py`) does with each request: the Host check first (403, WebSocket close 1008), public paths next, then the token test that cross-origin requests always trigger (401 on mismatch). `POST /exec` has its own off-by-default rule.*

- Loopback by default. Any non-loopback bind requires the token for every request.
- The plan said "token for a LAN bind". Beyond that the assistant added, in `GuardMiddleware`: a `Host` header check
  (DNS rebinding) and a rule that **any cross-origin browser request needs the token even on localhost**, so a
  random website cannot move the stage. `api_config.allowed_origins` allow-lists a page that should skip the token
  (not in the original plan).
- `POST /exec` (arbitrary Python in Glados) is off unless `allow_exec`, and then local clients only. Verified as a
  403 in the console and covered by `test_exec_*` tests.
- Token lives in `<AppData>/Glados-PycroManager/api_token`, sent as bearer header or `?token=` (MATLAB and browser
  WebSockets cannot easily set headers).
- A starlette `TestClient` reports its peer as `testclient`, which the Host guard refuses with 403; tests pass an
  explicit `ws://127.0.0.1:...` URL or a loopback `client=`.

### Refactors the API needed (touching existing code)
- `MDAGlados.start_mda(...)` / `cancel_mda(shared_data)` extracted from `MDA_acq_from_GUI` and
  `executor._cancelRunningAcquisition`; `stopMDA` now uses the helper. `shared_data._mdaCancelRequested` lets
  `mda.finished` report `cancelled` (the done signal says success for a cancel).
- `recipe_io.load_graph_from_path` (raises instead of a `QMessageBox`); the dialog version calls it.
- `RTAnalysisPanel.setParams/paramsOf/functionNames`, `activate(raise_errors=)`, `shared_data.rtAnalysisPanel`.
- `Shared_data.acqModeChanged(str, bool)` signal; it also fixes the Live button text going stale on external flips.
- Event hooks: hardware mirror, frames (`put_data_in_visualisation_and_analysis_queues`), MDA done, recipe lifecycle,
  RT results (`AnalysisClass`), warnings, a log handler.
- Hooks use `getattr(shared_data, 'api_events', None)` in hot paths: stub `shared_data` objects in tests have no
  `api_events` (first full run failed `test_live_sequence_worker` until this).

### Tests
- New: `test_api_events.py` (8), `test_api_routes.py` (TestClient on a fake MIL), `test_api_glados_hooks.py`,
  `test_api_server_real_core.py` (9; demo camera, real owner thread, real uvicorn, Python client),
  `test_api_console_coverage.py` (3; fails for a route with no console control), plus `set_params` tests in
  `test_rt_analysis_panel.py` and an addition to `tests/fakes/fake_mil.py`.
- Existing source-text pin tests had to follow the `start_mda` refactor (`test_mda_events_debounce`,
  `test_mda_focus_device_at_acquire`, `test_mda_lazy_events`, `test_mmcontrols_owner_thread`,
  `test_mode_setter_no_sleep`): 7 failed after the first full run, all fixed.
- `ruff` on the new package: 18 style findings, safe autofixes applied, one B023 judged a false positive.

### Open items
- JAVA backend never exercised; all live checks used `--auto-demo` (PyMMCorePlus).
- Headless mode is boilerplate: hardware, snap, signals and events work (smoke-tested on the demo config); live, MDA,
  recipes, RT and napari answer 501. JAVA/Python backends there raise `NotImplementedError` with a TODO.
- `make docs --strict` not run (mkdocs not installed in the venv); `/docs` (Swagger) loads its JS from the internet.
- "Wait for external signal" recipe node not built.
