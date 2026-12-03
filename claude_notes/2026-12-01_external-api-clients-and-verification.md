# 2026-12-01 — External API: Python/MATLAB/web clients and running-app verification

- **Built:** `api/client.py` (stdlib + numpy), `clients/matlab/+glados/Client.m` (+ `examples/demo_glados.m`), and
  the web test console (`api/static/{index.html,console.js,console.css,glados.js}`). The console exists because the
  user rejected the first plan with "I also want you to build a web-frontend where I can test everything".
- **Verified in the real app** (`--auto-demo --api --allow-second-instance`, PyMMCorePlus demo camera, own test
  instance only; the user's own `gladosw` stayed open): a Python end-to-end script, the MATLAB R2023b demo, and the
  web console driven in the browser pane. Details below.
- **Bugs found in Glados itself** by driving it through the API (fixed in the same work): exposure change while live
  crashed the app, activating an RT method after an MDA failed to build its layer, a failed full recipe run left
  the run stuck.
- **Commit:** all under `edbec3c` on `feat/external-api` (merged to `main` via PR #25 on 2026-12-02).

![Screenshot: Live & Snap tab with the live ON chip and a red error box under the Snap button reading HTTP 409 busy: cannot snap: live mode is running](img/2026-12-01_api-console_snap-refused-while-live.jpeg)
*Web console, Live & Snap tab, live mode running. The status chip reads "live ON" (green), the Live view shows the streaming camera image (frames 368), and pressing Snap produced the red message "HTTP 409 busy: cannot snap: live mode is running". This is the designed 409 refusal, not a failure; it is one of the two intentional browser-console errors.*

## Details

### Clients
- **Python:** `GladosClient.connect()` reads the discovery file; `wait_for(topic)` resumes from `X-Glados-Seq`;
  `on(topic, cb)` runs an event thread (WebSocket if `websockets` is installed, else long-poll).
- **MATLAB:** `webread`/`webwrite`-style via `matlab.net.http`, long-poll `timer` for events, images via `typecast`
  + `reshape` + `permute`. Getting JSON bodies out took four iterations: MATLAB re-encodes `Data`, then
  converted `uint8` payloads; setting `MessageBody.Payload` bytes directly was what worked. Path segments must not
  be pre-encoded either (a layer named "from MATLAB" first came back as `from%20MATLAB`; the documented rule is in
  CLAUDE.md). Tested on R2023b only (the plan targeted R2019b+, the docs say R2016b or later; not tested there).
- **Web:** `glados.js` is a dependency-free ES module; the console works offline (no CDN, no build step) because the
  microscope PC may have no internet. Tabs: Live & Snap, Hardware, MDA, Recipes, RT analysis, napari, Signals & exec,
  All endpoints (generic builder from `/openapi.json`), plus a request log that copies any call as Python, MATLAB,
  curl or JS.
- **Coverage guard:** `test_api_console_coverage.py` fails when a route has no curated console control or the generic
  builder cannot render its schema. The console reported "62 operations, 62 with a curated control".

### What was verified in the running app
![Diagram of events and frames reaching clients via WebSocket or long-poll, with X-Glados-Seq](img/2026-12-01_api-events-and-frames.svg)
*The two outbound paths the clients use: events through the EventBus (WebSocket push or long-poll, resumable by seq) and frames through the latest-frame slot (blocking `GET /images/latest?after=` or the latest-wins frame WebSocket).*

- **Python script:** snap, live on/off, exposure while live, ROI set/reset, config group change, MDA run and cancel
  (`{'cancelled': True}`, `mda.finished` with `success False, cancelled True`), recipe acquire run, global
  variable set/get, RT activate + result state + FFT image (512x512) + deactivate, napari image/points layers
  create/read, a signal event. Everything passed after the fixes below.
- **MATLAB R2023b demo:** connect, snap 512x512 uint16, XY position, live frame, MDA with `mda.started`/finished
  events, layer listing, array pushed to napari and read back identical.
- **Web console (browser pane):** live view, live/snap (a 409 "refused while live" shown as designed), Hardware tab
  (config groups, 51 camera properties, jog pad moved the stage), MDA, recipes (node status table), RT (params form,
  FFT result), napari upload of image and points, `exec` shown as 403, endpoint builder. Browser console errors were
  only the two intentional ones (409 snap-while-live, 403 exec). The assistant's own screenshots were not kept; the user's four console screenshots are embedded in this note.
- **Not live-tested:** token/cross-origin and LAN-bind behaviour (only `TestClient` and real-uvicorn tests),
  headless mode beyond a smoke run, JAVA backend, MATLAB older than R2023b.

![Screenshot of the Hardware tab: exposure field with Set, Read and Pixel size buttons, XY stage jog pad, Z stage block and the start of the Config groups row](img/2026-12-01_api-console_hardware-tab.jpeg)
*Web console, Hardware tab (chips: live off, exposure 15 ms, frames 916). Shown: Exposure & pixel size with the field at 15 and Set / Read / Pixel size buttons, the XY stage jog pad with a position readout and the JSON reply of the last call, the Z stage block (step, Z+ / Z-, device field, Move to) with its JSON reply, and the top of the Config groups row. These are the controls behind the "Hardware tab" bullet above.*

![Screenshot of the MDA tab: sequence form with Time and Z enabled, name api_test, and a Last acquisition panel with zarr metadata and an index slider](img/2026-12-01_api-console_mda-tab.jpeg)
*Web console, MDA tab (chips: MDA idle, exposure 50 ms, recipe loaded). Left: the Sequence form (Time loops 4, Z range 4 / step 1, axis order tpcz, save name api_test) with Start MDA / Cancel / GET /mda. Right: the "Last acquisition" panel with JSON (kind zarr, running false, a three-element shape ending 512, 512, dtype uint16), an index slider and the stripe image read back from that acquisition.*

### Glados bugs the API exposed
- **Exposure change during live (killed the app on one run):** the API/exposure-field restart flipped `liveMode` from
  a worker thread, racing `stopLiveModeVisualisation` (`visualisation_worker` still `None` →
  `AttributeError`). Fix: `MMcontrols.setLiveModeOnGuiThread` / `runWithLiveModePaused` (restart in `finally`,
  skip when the old worker does not stop); the Exposure field's own restart now shares it. Tests added in
  `test_api_glados_hooks.py` and `test_mmcontrols_owner_thread.py` was adapted.
- **RT activate after an MDA:** `napariOverlay` copied `viewer.layers[0].scale` (3-D/4-D after an MDA) onto a 2-D RT
  layer → napari `could not broadcast input array from shape (3,)`. Fix in `AnalysisClass.py`: use the last two
  (y, x) entries.
- **Recipe start that raises** left `fullRunOngoing` set and every later start refused with 409. Example recipe 01's
  full run points at a hard-coded `C:\GitHub\...\demo_zstage_3_planes.pos` (missing here). `api/ops/recipes.py` now
  aborts the run when the start raises, so the API refuses cleanly. The hard-coded path in the recipe itself was
  not changed.
- **RT results with no return value:** `FFT_im.run()` returns nothing and keeps output in node attributes, so
  `GET /rt/{fn}/result` initially said "the latest result is a NoneType". It now also carries the node's
  declared `__snapshot_attrs__` state (`on_rt_result` in `api/hooks.py`).
- First two launches of the test instance exited by themselves before the first ping; the third stayed up. No
  cause was identified in the transcript.

### Docs and housekeeping
- `docs/developer/external-api.md` added to `mkdocs.yml` nav (strict build not run), a CLAUDE.md "External API"
  section and a `CHANGELOG.md` entry.
- Final summary to the user listed the known caveats: recipe 01 path, Swagger needing internet, docs build not run.

### Open items
- Same list as in `2026-12-01_external-api-design-and-build.md` (JAVA backend, headless is a stub, docs build).
- MATLAB client: event callbacks use a MATLAB `timer` long-poll; no WebSocket path.
