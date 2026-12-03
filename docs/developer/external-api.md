# External API

Other programs can drive a running Glados and receive its events over HTTP and WebSocket. That includes your own Python scripts, MATLAB, a web page, or another acquisition program. Commands go in as JSON requests, images come out as binary, and events are pushed back as they happen.

| You want to… | Use |
|---|---|
| Try it by clicking | the **web test console** at `http://127.0.0.1:8765/` |
| Script it in Python | `glados_pycromanager.api.client.GladosClient` |
| Script it in MATLAB | `clients/matlab/+glados/Client.m` |
| Build a web page | `http://127.0.0.1:8765/static/glados.js` |
| Read every endpoint | `http://127.0.0.1:8765/docs` (Swagger, needs internet for its JavaScript) |

## Turning it on

The API is off by default. Turn it on in one of two ways:

* **Every session:** Advanced settings → *External API: enable*. It takes effect at the next start.
* **One session:** start Glados with `--api`, or `--api-port 9000` to use another port.

```powershell
glados --api
```

The log then shows `External API: http://127.0.0.1:8765 …`. If the port is taken, Glados says so in a napari notification and keeps running without the API.

On start, Glados writes `%LOCALAPPDATA%\Glados-PycroManager\api_runtime.json` with the URL and token. All three clients read it, so `connect()` needs no arguments. Glados removes the file when it quits.

## Security

* The API listens on **127.0.0.1** only by default, so only programs on this PC can reach it.
* A web page from **another origin** always needs the token, even on localhost. This stops a random website from moving your stage through your browser. Alternatively, add your page's origin to `api_config.allowed_origins`.
* Binding another address (`api_config.host`, e.g. `0.0.0.0`) requires the token for every request.
* The token is stored in `%LOCALAPPDATA%\Glados-PycroManager\api_token`. Send it as `Authorization: Bearer <token>` or as `?token=<token>`.
* `POST /exec` runs Python inside Glados. It is off unless `api_config.allow_exec` is set, and even then only clients on this PC can use it.

The hidden settings (`host`, `require_token`, `allowed_origins`, event rates, `allow_exec`) are under `GlobalData` in `glados_state.json`, as `api_config.<name>`.

## Python

```python
from glados_pycromanager.api.client import GladosClient

g = GladosClient.connect()
img = g.snap(exposure_ms=50)                      # numpy array

g.live(True)
frame, n = g.latest_frame(with_counter=True)
frame, n = g.latest_frame(after=n, with_counter=True)   # blocks for the next frame
g.set_exposure(30)                                # pauses and restarts live
g.live(False)

g.run_mda({"time_plan": {"interval": 0, "loops": 10},
           "z_plan": {"range": 4, "step": 0.5}, "axis_order": "tpcz"},
          save_folder="D:/data", save_name="run")
done = g.wait_for("mda.finished", timeout=600)    # cannot miss a fast MDA
stack_frame = g.last_acquisition_frame(time=3, z=2)

g.on("recipe.node", lambda e: print(e["data"]))   # callbacks on a background thread
g.load_recipe(r"D:\recipes\my_recipe.json")
g.run_recipe("full")

g.rt_activate("FFT_im.RealTimeFFT", LogScale=True)
fft = g.rt_result_image("FFT_im.RealTimeFFT")

g.add_layer("from my script", my_array)           # show any array in napari
g.signal("trigger", {"go": True}, as_variable=True)
```

`client.py` needs only the standard library and numpy, so it can be copied into any project. If `websockets` is installed, `on()` uses push events; otherwise it long-polls.

## MATLAB

```matlab
addpath('<Gladoscopy>/clients/matlab')
g = glados.Client.connect();
img = g.snap(50);                       % uint16, MATLAB (row, col) order
g.live(true);  [img, n] = g.latestFrame(); [img, n] = g.latestFrame(n);  g.live(false);
seq = struct('time_plan', struct('interval', 0, 'loops', 5), 'axis_order', 'tpcz');
g.runMda(seq, 'D:/data', 'matlab_run');
ev = g.waitFor('mda.finished', 300);
g.on('mda', @(e) disp(e.type));         % timer-driven callbacks; g.stopListening()
g.addLayer('from MATLAB', peaks(256));  % MATLAB arrays keep their orientation in napari
```

MATLAB has no built-in WebSocket client, so events are long-polled with `GET /events`. See `clients/matlab/examples/demo_glados.m` for a full example. It was tested on R2023b and needs R2016b or later.

## Web

`/static/glados.js` is a dependency-free ES module:

```js
import { GladosClient } from "http://127.0.0.1:8765/static/glados.js";
const g = new GladosClient("http://127.0.0.1:8765", token);
await g.put("/live", { on: true });
g.streamFrames(frame => draw(frame), { maxHz: 15 });       // binary frames
g.subscribe(ev => console.log(ev), "mda,recipe");          // events
```

The console at `/` is built on the same file. Every request it makes is logged at the bottom of the page. Click an entry to copy it as Python, MATLAB, curl or JavaScript. The **All endpoints** tab generates a form for every route from `/openapi.json`.

## Endpoints

All endpoints are under `/api/v1`.

| Group | Endpoints |
|---|---|
| System | `GET /ping`, `GET /status`, `GET /capabilities`, `GET /events` (long-poll), `WS /events` |
| Hardware | `POST /snap`; `GET`/`PUT /exposure`; `GET /stages`; `GET`/`PUT /stage/xy`; `GET`/`PUT /stage/z`; `GET /config-groups`; `GET`/`PUT /config-groups/{group}`; `GET /devices`; `GET /devices/{device}/properties`; `GET`/`PUT /devices/{device}/properties/{prop}`; `GET`/`PUT`/`DELETE /roi`; `GET /pixel-size` |
| Acquisition | `GET`/`PUT /live`; `POST`/`GET`/`DELETE /mda`; `GET /mda/last`; `GET /mda/last/frame`; `GET /mda/last/metadata` |
| Images | `GET /images/latest` (`?after=` waits for the next frame); `GET /images/latest/metadata`; `GET /images/snap`; `WS /stream/frames` |
| Recipes | `GET /recipes/examples`; `POST /recipes/load`; `POST /recipes/run`; `POST /recipes/stop`; `GET /recipes/state`; `GET`/`PUT /recipes/variables[/{name}]`; `GET /recipes/core-variables` |
| RT analysis | `GET /rt/methods`; `GET /rt/running`; `GET /rt/{function}`; `PUT /rt/{function}/params`; `POST /rt/{function}/activate`; `POST /rt/{function}/deactivate`; `GET /rt/{function}/result`; `GET /rt/{function}/result/image` |
| napari | `GET /napari/layers`; `GET /napari/layers/{name}/data`; `PUT /napari/layers/{name}` (an image upload); `PUT /napari/layers/{name}/vector` (points or shapes); `DELETE /napari/layers/{name}`; `GET`/`PUT /napari/dims` |
| Signals | `GET /signals`; `POST /signals/{name}`; `POST /exec` |

MDAs are described in [useq-schema](https://pymmcore-plus.github.io/useq-schema/), the same format pymmcore-plus uses.

### Repeats and stored metadata

`POST /mda` takes these fields besides the sequence:

| Field | Meaning |
|---|---|
| `repeats` | Counted repeat loops by key: `{"r1": {"count": 10}, "r2": {"count": 3, "interval_s": 5}}`. Keys are `r1`, `r2`, ... |
| `loop_order` | Every loop, outermost first: the sequence's axis letters (`t p c z`) mixed with the repeat keys, e.g. `["r2", "p", "r1", "z", "t"]`. It overrides the sequence's `axis_order`. A repeat left out goes outermost. |
| `alternate` | Loops that snake, as a list of loop names: `["z"]`. See [Alternating (snake) loops](#alternating-snake-loops). Capability `mda.alternate`. |
| `store_metadata` | Default `true`. For a saved run, writes `<name>_metadata.json` and `<name>_frames.csv` into the dataset folder. |
| `arm_once` | Default `false`. For an externally triggered camera: arm it once for the whole plan. See [Arm the camera once](#arm-the-camera-once). |
| `trigger_timeout_s` | With `arm_once`: seconds without a frame after which the run ends with what it has. Default: the hidden `arm_once_trigger_timeout_s` setting (60). |

A repeat runs the loops inside it `count` times and becomes an axis of the data under its key. The response adds `loop_order`, `repeats`, `alternate` and, with repeats or alternating loops, `sizes` (`{"r1": 10, "z": 5, "time": 13}`); `events` counts every frame.

```python
g.run_mda({"time_plan": {"interval": 0, "loops": 13}, "z_plan": {"range": 4, "step": 1}},
          repeats={"r1": 10}, loop_order=["r1", "z", "t"],
          save_folder="C:/data", save_name="volumes")
g.wait_for("mda.finished", timeout=600)
frame = g.last_acquisition_frame(r1=9, z=4, time=12)     # any axis, repeats included
meta = g.last_acquisition_metadata(frames=True)          # summary, columns, rows
```

```matlab
g.runMda(seq, 'C:\data', 'volumes', 'MDA', 'repeats', struct('r1', 10), ...
         'loop_order', {{'r1', 'z', 't'}});
g.waitFor('mda.finished', 600);
meta = g.lastAcquisitionMetadata(true);
frames = readtable(meta.frames_path);
```

A plan that cannot run is refused with `400` and the reason: more than one loop with an interval, an interval on a loop that is not the outermost one on a pycromanager backend, repeats or alternating loops saved as OME-TIFF/OME-Zarr on PyMMCorePlus, or an `alternate` entry that is not a loop of the plan. The rules are in the user guide under *Multi-D acquisition → Loop order and repeats*.

#### Alternating (snake) loops

`alternate` lists loops whose direction flips on every other pass of the loops around them. With `loop_order: ["r1", "z", "t"]` and `alternate: ["z"]`, repeat 0 runs the z-planes bottom to top, repeat 1 top to bottom, repeat 2 bottom to top again, and so on. At a turnaround the stage stays on the same plane, so there is no move.

* **Parity counts every enclosing loop.** With `r2 > r1 > z`, pass *k* of z is the *k*-th combination of (r2, r1), so the direction flips on every consecutive pass, also across an r2 boundary with an odd r1 count.
* **Loops inside it are unaffected**: in `r1 > z > t` every plane still records `t` = 0, 1, 2, ...
* **Indices are not renumbered.** An event keeps the index of its position, so the NDTiff axis `z`, the `z` column of `<name>_frames.csv` and `z_um` still name the physical plane: in a reversed pass `z` runs 40, 39, ..., 0. The event count, `events` and `n_images_expected` do not change.
* **Any loop can alternate** (`"z"`, `"c"`, `"p"`, `"t"`, `"r1"`, ...); on the outermost loop it has no effect. A timed loop that alternates still runs forwards in time: its indices are reversed, its start times are not.
* **With `arm_once`** each trigger block stays one pass of the loops inside the alternating one (`F` frames for `z > t`), so the count stays `R × Nz × F`. At a turnaround two consecutive blocks have the same Z; the transition between them sends nothing to the hardware and the camera stays armed.
* A string names a single loop (`"z"` is read as `["z"]`). A name that is not a loop of the plan is a `400`. Without `alternate` nothing changes.
* The plan is stored with the run: `plan.alternate` in `<name>_metadata.json`, and in recipes and the GUI state (the **Snake** column of the MDA panel's loop-order table).

Before relying on it, check that the running Glados has it: `"mda.alternate"` in `GET /capabilities`' `acquisition` list.

```python
caps = g.capabilities()
assert "mda.alternate" in caps["acquisition"], "Glados too old for snake loops"
g.run_mda({"time_plan": {"interval": 0, "loops": F},
           "z_plan": {"absolute": z_positions_bottom_to_top}},
          repeats={"r1": R}, loop_order=["r1", "z", "t"], alternate=["z"],
          arm_once=True, trigger_timeout_s=60, save_folder="C:/data", save_name="snake")
```

```matlab
caps = g.capabilities();
assert(any(strcmp(caps.acquisition, 'mda.alternate')), 'Glados too old for snake loops');
g.runMda(seq, 'C:/data', 'snake', 'MDA', 'repeats', struct('r1', R), ...
         'loop_order', {'r1', 'z', 't'}, 'alternate', 'z', ...
         'arm_once', true, 'trigger_timeout_s', 60);
```

The MATLAB client sends `'alternate'` (char, string or cellstr) and `'loop_order'` as JSON lists, also for a single name.

After an NDTiff save the `.tif` files are already ImageJ hyperstacks when `mda.finished` arrives (capability `mda.fiji_hyperstack`; `fiji_hyperstack` in the event is the outcome, or null when it did not run). `GET /mda/last/metadata` returns `{summary, metadata_path, frames_path}` for the last saved run, and with `?frames=true` also `columns` and `rows` (one row per frame). It answers `404` when the last run stored none. `GET /mda/last` reports the two paths too, and `GET /mda/last/frame` takes any axis name as a query parameter (`?r1=2&z=0&time=5`).

Errors come back as `{"error", "detail"}` with one of these statuses:

* `400`: bad input.
* `401`: token needed.
* `404`: not found.
* `409`: busy, e.g. a snap while live mode runs.
* `422`: validation error.
* `501`: needs the GUI.
* `503`: no backend.
* `504`: timed out.

### Images

Every image endpoint takes `format=`:

| `format` | Body |
|---|---|
| `raw` (default) | The pixels in C order, little-endian. `X-Glados-Shape: h,w`, `X-Glados-Dtype: uint16` and `X-Glados-Frame` headers. |
| `npy` | A `.npy` file. |
| `png` | 8- or 16-bit. Add `autoscale=true` for a contrast-stretched 8-bit image. |
| `json` | `{shape, dtype, metadata, data_b64}`: pixels and metadata in one response. |

Each `WS /stream/frames` message is a 4-byte little-endian header length, then a JSON header (`counter`, `shape`, `dtype`, `t`, `source`, `axes`), then the raw pixels. A slow client gets the newest frame, not a backlog.

## Events

Every event is `{seq, t, topic, type, data}`. You filter by topic, by `topic.type`, or by a comma-separated list of either (`topics=mda,recipe.node`).

| Event | When |
|---|---|
| `acq.mode_changed` `{mode, on}` | Live or MDA mode flips, from any source. |
| `mda.started` `{id, layer_name, save_folder, save_name, loop_order, alternate, store_metadata, arm_once}` / `mda.finished` `{success, cancelled, path, metadata_path, fiji_hyperstack}` | Every MDA: from the GUI, from recipes or from the API. `id` is the `acquisition_id` of `POST /mda`. |
| `mda.armed` `{id, layer_name, save_path_expected, n_images_expected}` | Once per MDA, when the camera is ready for hardware triggers. See [Hardware-triggered MDAs](#hardware-triggered-mdas). |
| `frame.live` / `frame.mda` `{counter, shape, dtype, axes}` | Each frame, rate-limited (`frame_event_max_hz`). Metadata only; fetch pixels separately. |
| `snap.done` | A snap taken through the API. |
| `hardware.changed` `{reason}` | Exposure, ROI or core changes. |
| `stage.xy_moved`, `stage.z_moved`, `config.changed`, `property.changed`, `roi.changed` | An API write. |
| `recipe.loaded`, `recipe.run_started`, `recipe.node` `{name, status}`, `recipe.region_finished` `{region}`, `recipe.position_done`, `recipe.run_finished`, `recipe.run_aborted`, `recipe.variable_set` | Recipe progress. |
| `rt.activated`, `rt.deactivated`, `rt.result` `{function, result, state}` | RT analysis. `rt.result` is rate-limited per method. |
| `napari.layer_set`, `napari.layer_removed` | An API layer change. |
| `status.messages` | The warning/error/info overview changed. |
| `log.<level>` | Log records at or above `log_event_level` (WARNING by default). |
| `external.signal` `{name, value}` | `POST /signals/{name}`. |

A response to a command carries `X-Glados-Seq`: the event seq at the moment the command arrived. The clients resume `wait_for` from it, so an event caused by the command cannot be missed. For example, `run_mda()` followed by `wait_for("mda.finished")` catches even an MDA that finishes immediately.

### Hardware-triggered MDAs

When the camera of an MDA is driven by external hardware triggers (a pulse generator, MATLAB's DAQ), the first trigger must not be sent before the camera is armed: it is lost, and the camera then waits for pulses that never come (`Expected 130, got 0`). Wait for `mda.armed` instead of for the MDA's napari layer:

```python
g.run_mda(sequence, save_folder="C:/data", save_name="triggered")
armed = g.wait_for("mda.armed", timeout=60)      # armed["data"]["n_images_expected"] pulses to send
start_trigger_generator(armed["data"]["n_images_expected"])
g.wait_for("mda.finished", timeout=600)
```

```matlab
g.runMda(seq, 'C:/data', 'triggered');
armed = g.waitFor('mda.armed', 60);
sendTriggers(armed.data.n_images_expected);
g.waitFor('mda.finished', 600);
```

`mda.armed` is published once per MDA, through the same path as `mda.started`, so `wait_for` / `waitFor` cannot miss it even when it fires before the call returns. The payload:

| Field | Meaning |
|---|---|
| `id` | The MDA's id: the `acquisition_id` that `POST /mda` returned. |
| `layer_name` | The napari layer the MDA shows (the `layer_name` you passed). `null` when there is none. |
| `save_path_expected` | Where the data will be written, or `null` when it is not saved or not known. |
| `n_images_expected` | Images the plan produces (what the camera should be triggered for), or `null` when it could not be counted. |

When it fires depends on the backend:

* **PyMMCorePlus:** right after `startSequenceAcquisition` returned, for a hardware-sequenced burst; just before the first `snapImage`, for a plan with no sequenced event. The first burst only: with several bursts (one per z-step with `time_plan.interval = 0`) the camera is re-armed for each, and `mda.armed` does not repeat. Use `arm_once` (below) when triggers run across bursts.
* **PycroManager (Python and Java engines):** the engine arms the camera itself, out of Glados' reach, so Glados polls the core and publishes as soon as it reports a running sequence acquisition or the first frame arrives. A plan that snaps one image per event never reports a sequence: `mda.armed` then comes with the first frame or, at the latest, 30 s after the start.
* **Any backend with `arm_once`:** right after the one `startSequenceAcquisition` of the run; the camera then stays armed until the last frame.

On PyMMCorePlus the MDA's napari layer (named `layer_name`) is also created before the acquisition starts, as it is on PycroManager, so clients that wait for the layer keep working. With `vis_method` other than `multiDstack` there is no pre-built layer on either backend; use `mda.armed`.

### Arm the camera once

Without it, every engine runs a triggered z-stack as one camera sequence **per z-plane**: stop the camera, move Z, arm it again. While that happens the camera ignores triggers. On a Kinetix rig the gap from a block's last trigger to the next arm measured 60–137 ms. A trigger generator that free-runs through it (a DAQ waveform with a fixed pause per z-step) loses the start of a block. From then on, every frame carries the next block's label, and the last block waits `timeout_first_frame` (60 s) for triggers that never come.

With `arm_once: true` the camera is armed **once**, for every frame of the plan. Frame *i* is event *i*. Whenever Z, XY, the channel preset or the properties change between consecutive events, Glados sets them while the camera stays armed. It does so as soon as the previous block's last frame has landed in the buffer, and never waits for the stage to settle. This works on all three backends. On PycroManager, Glados drives the camera itself instead of the Acquisition engine and always writes NDTiff (`<name>_1`, as pycromanager names it).

```python
g.run_mda({"time_plan": {"interval": 0, "loops": 13}, "z_plan": {"range": 6, "step": 1},
           "axis_order": "zt"},
          repeats={"r1": 5}, loop_order=["r1", "z", "t"], arm_once=True,
          save_folder="C:/data", save_name="triggered")
armed = g.wait_for("mda.armed", timeout=60)       # now start the DAQ: 455 pulses in total
g.wait_for("mda.finished", timeout=600)
```

```matlab
g.runMda(seq, 'C:/data', 'triggered', 'MDA', 'repeats', struct('r1', 5), ...
         'loop_order', {{'r1', 'z', 't'}}, 'arm_once', true);
armed = g.waitFor('mda.armed', 60);
startDaq(armed.data.n_images_expected);
g.waitFor('mda.finished', 600);
```

What the trigger side must still guarantee:

* Exactly `n_images_expected` pulses, and no pulse before `mda.armed`.
* The pause between two blocks (z-planes, repeats, positions) must cover the **stage move**, now that it no longer has to cover a re-arm. The move goes out within a millisecond or so of the block's last frame. A pulse that arrives while Z still moves is not lost; it just images a plane in transit.
* All timing comes from the trigger, so a plan with a Time interval or a repeat `interval_s` is refused (`400`). So are mixed exposures (one sequence has one exposure), autofocus events, and per-event SLM images or ROIs.

If no frame arrives for `trigger_timeout_s` (default 60 s), the run ends with what it has, and the log says how many frames are missing. `DELETE /mda` ends it at once, even while it waits for triggers.

## Sending signals into Glados

`POST /signals/{name}` does three things:

* records the value;
* emits `Shared_data.external_signal(name, value)`, a Qt signal your nodes or scripts can connect to;
* with `as_variable=true`, also sets a recipe global variable of that name, so a recipe's decision node can branch on it.

## Threading

The API is just another caller of Glados' own plumbing:

* Handlers run on a worker pool, never on the GUI thread.
* Microscope calls go through the hardware owner thread (`MicroscopeService`).
* Anything that touches widgets, napari or the recipe graph goes through the napari bridge onto the GUI thread.
* Long waits (events, the next frame) are asynchronous or happen on the API's own threads.

So an API client cannot freeze the GUI or race the acquisition.

## Headless (experimental)

```powershell
python -m glados_pycromanager.api.headless --demo
```

You can also pass `--backend PyMMCorePlus --config X.cfg`. This serves the same API without napari, but only the hardware endpoints, snaps, signals and events work. Live mode, MDA, recipes, RT analysis and napari endpoints answer `501` until they get a GUI-free path; the TODO list is in `api/headless.py`. The JAVA and Python backends are not wired up for headless use yet.
