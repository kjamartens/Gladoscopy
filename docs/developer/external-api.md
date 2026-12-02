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
| Acquisition | `GET`/`PUT /live`; `POST`/`GET`/`DELETE /mda`; `GET /mda/last`; `GET /mda/last/frame` |
| Images | `GET /images/latest` (`?after=` waits for the next frame); `GET /images/latest/metadata`; `GET /images/snap`; `WS /stream/frames` |
| Recipes | `GET /recipes/examples`; `POST /recipes/load`; `POST /recipes/run`; `POST /recipes/stop`; `GET /recipes/state`; `GET`/`PUT /recipes/variables[/{name}]`; `GET /recipes/core-variables` |
| RT analysis | `GET /rt/methods`; `GET /rt/running`; `GET /rt/{function}`; `PUT /rt/{function}/params`; `POST /rt/{function}/activate`; `POST /rt/{function}/deactivate`; `GET /rt/{function}/result`; `GET /rt/{function}/result/image` |
| napari | `GET /napari/layers`; `GET /napari/layers/{name}/data`; `PUT /napari/layers/{name}` (an image upload); `PUT /napari/layers/{name}/vector` (points or shapes); `DELETE /napari/layers/{name}`; `GET`/`PUT /napari/dims` |
| Signals | `GET /signals`; `POST /signals/{name}`; `POST /exec` |

MDAs are described in [useq-schema](https://pymmcore-plus.github.io/useq-schema/), the same format pymmcore-plus uses.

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
| `mda.started` / `mda.finished` `{success, cancelled, path}` | Every MDA: from the GUI, from recipes or from the API. |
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
