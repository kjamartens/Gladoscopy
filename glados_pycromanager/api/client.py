"""Python client for the Glados external API.

Self-contained: needs only the standard library and numpy (``websockets`` is used
for push events when installed, else events are long-polled). Copy this file into
any project, or ``from glados_pycromanager.api.client import GladosClient``.

    from glados_pycromanager.api.client import GladosClient

    g = GladosClient.connect()                 # finds the running Glados (discovery file)
    print(g.status())
    img = g.snap(exposure_ms=50)               # numpy array
    g.live(True)
    frame, counter = g.latest_frame(with_counter=True)
    frame, counter = g.latest_frame(after=counter, with_counter=True)   # the next one
    g.live(False)

    g.run_mda({"time_plan": {"interval": 0, "loops": 5},
               "z_plan": {"range": 4, "step": 1}, "axis_order": "tpcz"},
              save_folder="C:/data", save_name="api_test")
    event = g.wait_for("mda.finished", timeout=300)
    # Repeat loops: 3 volumes of (5 z x 13 frames), every loop outermost first.
    g.run_mda({"time_plan": {"interval": 0, "loops": 13}, "z_plan": {"range": 4, "step": 1}},
              repeats={"r1": 3}, loop_order=["r1", "z", "t"], save_folder="C:/data")
    g.wait_for("mda.finished", timeout=300)
    meta = g.last_acquisition_metadata(frames=True)   # summary + one row per frame
    # Hardware-triggered MDA: send no trigger before the camera is armed.
    g.run_mda(seq); armed = g.wait_for("mda.armed", timeout=60)   # armed["data"]["n_images_expected"]

    g.on("recipe.node", lambda e: print(e["data"]))      # callbacks on a background thread
    g.load_recipe(g.recipe_examples()[0]["path"])
    g.run_recipe("full")

Every method raises `GladosError` (with ``.status`` and ``.error``) on an HTTP error.
"""
from __future__ import annotations

import io
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator
from typing import Any

import numpy as np

DEFAULT_URL = "http://127.0.0.1:8765"
RUNTIME_FILE = "api_runtime.json"


class GladosError(RuntimeError):
    def __init__(self, status: int, error: str, detail: str):
        super().__init__(f"HTTP {status} {error}: {detail}")
        self.status = status
        self.error = error
        self.detail = detail


def _appdata_dir() -> str:
    """Where Glados keeps its AppData (same rule as `appdirs.user_data_dir()`)."""
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~/AppData/Local")
    elif sys.platform == "darwin":
        base = os.path.expanduser("~/Library/Application Support")
    else:
        base = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    return os.path.join(base, "Glados-PycroManager")


def read_runtime_file(path: str | None = None) -> dict | None:
    path = path or os.path.join(_appdata_dir(), RUNTIME_FILE)
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def _decode_raw(body: bytes, headers) -> np.ndarray:
    shape = tuple(int(s) for s in headers["X-Glados-Shape"].split(",") if s)
    return np.frombuffer(body, dtype=np.dtype(headers["X-Glados-Dtype"])).reshape(shape)


class GladosClient:
    def __init__(self, url: str = DEFAULT_URL, token: str | None = None, timeout: float = 120.0):
        self.url = url.rstrip("/")
        self.api = self.url + "/api/v1"
        self.token = token
        self.timeout = timeout
        #: Event seq at the start of the last request (X-Glados-Seq): where
        #: `wait_for` resumes by default, so it sees what that command caused.
        self.last_command_seq: int | None = None
        self._listeners: list[tuple[str, Callable]] = []
        self._listen_thread = None
        self._stop_listening = threading.Event()

    # ---------------------------------------------------------------- connect

    @classmethod
    def connect(cls, url: str | None = None, token: str | None = None,
                runtime_file: str | None = None, **kwargs) -> GladosClient:
        """Connect to the running Glados: `url`/`token` if given, else the discovery
        file Glados writes when its API starts, else the default URL."""
        info = read_runtime_file(runtime_file) or {}
        client = cls(url or info.get("url") or DEFAULT_URL,
                     token if token is not None else info.get("token"), **kwargs)
        client.ping()
        return client

    # ------------------------------------------------------------------- HTTP

    def _request(self, method: str, path: str, body=None, params: dict | None = None,
                 raw: bytes | None = None, headers: dict | None = None,
                 timeout: float | None = None):
        url = self.api + path
        if params:
            params = {k: (str(v).lower() if isinstance(v, bool) else v)
                      for k, v in params.items() if v is not None}
            url += "?" + urllib.parse.urlencode(params)
        hdrs = dict(headers or {})
        data = None
        if raw is not None:
            data = raw
            hdrs.setdefault("Content-Type", "application/octet-stream")
        elif body is not None:
            data = json.dumps(body).encode()
            hdrs["Content-Type"] = "application/json"
        if self.token:
            hdrs["Authorization"] = f"Bearer {self.token}"
        req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                content = resp.read()
                seq = resp.headers.get("X-Glados-Seq")
                if seq is not None and method != "GET":
                    self.last_command_seq = int(seq)
                ctype = resp.headers.get("Content-Type", "")
                if ctype.startswith("application/json"):
                    return json.loads(content) if content else None
                return content, resp.headers
        except urllib.error.HTTPError as exc:
            text = exc.read().decode(errors="replace")
            try:
                payload = json.loads(text)
                raise GladosError(exc.code, payload.get("error", ""), payload.get("detail", text)) from None
            except ValueError:
                raise GladosError(exc.code, "http_error", text) from None

    def get(self, path, **params):
        return self._request("GET", path, params=params)

    def put(self, path, body=None, **params):
        return self._request("PUT", path, body=body, params=params)

    def post(self, path, body=None, **params):
        return self._request("POST", path, body=body, params=params)

    def delete(self, path, **params):
        return self._request("DELETE", path, params=params)

    def _image(self, path, **params) -> tuple[np.ndarray, int | None]:
        content, headers = self._request("GET", path, params={"format": "raw", **params})
        frame = headers.get("X-Glados-Frame")
        return _decode_raw(content, headers), (int(frame) if frame else None)

    # ----------------------------------------------------------------- system

    def ping(self) -> bool:
        return bool(self.get("/ping").get("ok"))

    def status(self) -> dict:
        return self.get("/status")

    def capabilities(self) -> dict:
        return self.get("/capabilities")

    # --------------------------------------------------------------- hardware

    def snap(self, exposure_ms: float | None = None, show_in_napari: bool = True) -> np.ndarray:
        self.post("/snap", {"exposure_ms": exposure_ms, "show_in_napari": show_in_napari})
        return self._image("/images/snap")[0]

    def get_exposure(self) -> float:
        return self.get("/exposure")["exposure_ms"]

    def set_exposure(self, exposure_ms: float) -> float:
        return self.put("/exposure", {"exposure_ms": exposure_ms})["exposure_ms"]

    def get_xy(self) -> tuple[float, float]:
        r = self.get("/stage/xy")
        return r["x"], r["y"]

    def move_xy(self, x=None, y=None, relative: bool = False, wait: bool = True) -> tuple[float, float]:
        r = self.put("/stage/xy", {"x": x, "y": y, "relative": relative, "wait": wait})
        return r["x"], r["y"]

    def get_z(self, device: str | None = None) -> float:
        return self.get("/stage/z", device=device)["z"]

    def move_z(self, z, relative: bool = False, device: str | None = None, wait: bool = True) -> float:
        return self.put("/stage/z", {"z": z, "relative": relative, "device": device, "wait": wait})["z"]

    def config_groups(self) -> list[dict]:
        return self.get("/config-groups")

    def set_config(self, group: str, preset: str) -> dict:
        return self.put(f"/config-groups/{urllib.parse.quote(group, safe='')}", {"preset": preset})

    def devices(self) -> list[dict]:
        return self.get("/devices")

    def properties(self, device: str) -> list[dict]:
        return self.get(f"/devices/{urllib.parse.quote(device, safe='')}/properties")

    def get_property(self, device: str, prop: str) -> str:
        return self.get(f"/devices/{urllib.parse.quote(device, safe='')}/properties/"
                        f"{urllib.parse.quote(prop, safe='')}")["value"]

    def set_property(self, device: str, prop: str, value) -> str:
        return self.put(f"/devices/{urllib.parse.quote(device, safe='')}/properties/"
                        f"{urllib.parse.quote(prop, safe='')}", {"value": value})["value"]

    def get_roi(self) -> dict:
        return self.get("/roi")

    def set_roi(self, x: int, y: int, width: int, height: int) -> dict:
        return self.put("/roi", {"x": x, "y": y, "width": width, "height": height})

    def clear_roi(self) -> dict:
        return self.delete("/roi")

    # ------------------------------------------------------------ acquisition

    def live(self, on: bool, wait: bool = True) -> dict:
        return self.put("/live", {"on": bool(on), "wait": wait})

    def latest_frame(self, after: int | None = None, timeout: float = 10.0,
                     with_counter: bool = False):
        """The newest frame; with `after`, block until a newer one arrives."""
        image, counter = self._image("/images/latest", after=after, timeout=timeout)
        return (image, counter) if with_counter else image

    def latest_metadata(self) -> dict:
        return self.get("/images/latest/metadata")

    def run_mda(self, sequence: Any, save_folder: str = "", save_name: str = "",
                layer_name: str | None = "MDA", exposure_ms: float | None = None,
                focus_device: str | None = None, stop_live: bool = True,
                repeats: dict | None = None, loop_order: list | None = None,
                store_metadata: bool = True, arm_once: bool = False,
                trigger_timeout_s: float | None = None,
                alternate: list | str | None = None) -> dict:
        """Start an MDA from a useq-schema sequence (dict, or a `useq.MDASequence`).

        `repeats` adds counted repeat loops: ``{"r1": 10}`` or
        ``{"r1": {"count": 10, "interval_s": 5}}``. `loop_order` lists every loop,
        outermost first, mixing the sequence's axis letters with the repeat keys:
        ``["r2", "p", "r1", "z", "t"]`` runs the z/t block r1 times per position and the
        position tour r2 times. Each repeat key becomes an axis of the data.
        `alternate` lists loops that snake (``["z"]``: z runs bottom-top, top-bottom, ...
        on consecutive passes of the loops around it); indices still name the position.
        `store_metadata` (saved runs) writes ``<name>_metadata.json`` and
        ``<name>_frames.csv`` into the dataset folder; read them with
        `last_acquisition_metadata`.
        `arm_once` (externally triggered camera) arms the camera once for the whole
        plan and moves Z / XY / channel between trigger blocks while it stays armed;
        wait for ``mda.armed`` before triggering. All intervals must be 0.
        `trigger_timeout_s` is how long it waits for the next trigger.
        """
        if hasattr(sequence, "model_dump"):
            sequence = sequence.model_dump(mode="json", exclude_unset=True)
        body = {"sequence": sequence, "layer_name": layer_name, "exposure_ms": exposure_ms,
                "focus_device": focus_device, "stop_live": stop_live,
                "store_metadata": bool(store_metadata)}
        if arm_once:
            body["arm_once"] = True
        if trigger_timeout_s is not None:
            body["trigger_timeout_s"] = float(trigger_timeout_s)
        if repeats:
            body["repeats"] = {key: (dict(value) if isinstance(value, dict) else {"count": int(value)})
                               for key, value in repeats.items()}
        if loop_order:
            body["loop_order"] = list(loop_order)
        if alternate:
            body["alternate"] = [alternate] if isinstance(alternate, str) else list(alternate)
        if save_folder:
            body["save"] = {"folder": save_folder, "name": save_name}
        return self.post("/mda", body)

    def mda_state(self) -> dict:
        return self.get("/mda")

    def cancel_mda(self) -> dict:
        return self.delete("/mda")

    def last_acquisition(self) -> dict:
        return self.get("/mda/last")

    def last_acquisition_metadata(self, frames: bool = False) -> dict:
        """Metadata stored with the last saved MDA: ``summary`` (plan, hardware state, all
        device properties) and, with `frames`, ``columns`` + ``rows`` (one per frame)."""
        return self.get("/mda/last/metadata", frames=bool(frames))

    def last_acquisition_frame(self, index=None, **axes) -> np.ndarray:
        """A frame of the last MDA: by axes (time=, z=, channel=, position=, and any
        repeat axis such as r1=) or index=[...]."""
        params = dict(axes)
        if index is not None:
            params["index"] = ",".join(str(int(i)) for i in index)
        return self._image("/mda/last/frame", **params)[0]

    # ---------------------------------------------------------------- recipes

    def recipe_examples(self) -> list[dict]:
        return self.get("/recipes/examples")

    def load_recipe(self, path: str) -> dict:
        return self.post("/recipes/load", {"path": path})

    def run_recipe(self, mode: str = "full") -> dict:
        return self.post("/recipes/run", {"mode": mode})

    def stop_recipe(self) -> dict:
        return self.post("/recipes/stop")

    def recipe_state(self) -> dict:
        return self.get("/recipes/state")

    def variables(self) -> list[dict]:
        return self.get("/recipes/variables")

    def get_variable(self, name: str):
        return self.get(f"/recipes/variables/{urllib.parse.quote(name, safe='')}")["value"]

    def set_variable(self, name: str, value) -> dict:
        return self.put(f"/recipes/variables/{urllib.parse.quote(name, safe='')}", {"value": value})

    # ------------------------------------------------------------ RT analysis

    def rt_methods(self) -> list[dict]:
        return self.get("/rt/methods")

    def rt_activate(self, function: str, **params) -> dict:
        return self.post(f"/rt/{urllib.parse.quote(function, safe='')}/activate", {"params": params})

    def rt_deactivate(self, function: str) -> dict:
        return self.post(f"/rt/{urllib.parse.quote(function, safe='')}/deactivate")

    def rt_set_params(self, function: str, **params) -> dict:
        return self.put(f"/rt/{urllib.parse.quote(function, safe='')}/params", {"params": params})

    def rt_result(self, function: str) -> dict:
        return self.get(f"/rt/{urllib.parse.quote(function, safe='')}/result")

    def rt_result_image(self, function: str) -> np.ndarray:
        return self._image(f"/rt/{urllib.parse.quote(function, safe='')}/result/image")[0]

    # ----------------------------------------------------------------- napari

    def layers(self) -> list[dict]:
        return self.get("/napari/layers")

    def layer_data(self, name: str, index=None) -> np.ndarray:
        params = {"index": ",".join(str(int(i)) for i in index)} if index is not None else {}
        return self._image(f"/napari/layers/{urllib.parse.quote(name, safe='')}/data", **params)[0]

    def add_layer(self, name: str, array: np.ndarray, kind: str = "image", colormap: str | None = None,
                  opacity: float | None = None) -> dict:
        buf = io.BytesIO()
        np.save(buf, np.ascontiguousarray(array), allow_pickle=False)
        return self._request("PUT", f"/napari/layers/{urllib.parse.quote(name, safe='')}",
                             raw=buf.getvalue(),
                             params={"kind": kind, "colormap": colormap, "opacity": opacity})

    def add_points(self, name: str, coords, **style) -> dict:
        return self.put(f"/napari/layers/{urllib.parse.quote(name, safe='')}/vector",
                        {"kind": "points", "data": np.asarray(coords).tolist(), **style})

    def remove_layer(self, name: str) -> dict:
        return self.delete(f"/napari/layers/{urllib.parse.quote(name, safe='')}")

    # ---------------------------------------------------------------- signals

    def signal(self, name: str, value=None, as_variable: bool = False) -> dict:
        return self.post(f"/signals/{urllib.parse.quote(name, safe='')}",
                         {"value": value, "as_variable": as_variable})

    def exec(self, code: str) -> dict:
        return self.post("/exec", {"code": code})

    # ----------------------------------------------------------------- events

    def events(self, topics: str | list | None = None, since: int | None = None,
               timeout: float = 25.0) -> Iterator[dict]:
        """Yield events forever (long-poll). Start from now unless `since` is given."""
        if isinstance(topics, (list, tuple)):
            topics = ",".join(topics)
        if since is None:
            since = self.get("/events")["last_seq"]
        while True:
            r = self._request("GET", "/events", params={"since": since, "timeout": timeout,
                                                       "topics": topics},
                              timeout=timeout + 15)
            since = r["last_seq"]
            yield from r["events"]

    def wait_for(self, name: str, timeout: float = 60.0,
                 predicate: Callable[[dict], bool] | None = None, since: int | None = None) -> dict:
        """Block until an event called `name` (e.g. 'mda.finished') arrives.

        By default it looks at events from the start of the last command sent
        (POST/PUT/DELETE), so ``g.run_mda(...); g.wait_for("mda.finished")`` cannot
        miss a fast acquisition. Pass `since` to choose another starting point.
        """
        deadline = time.monotonic() + timeout
        if since is None:
            since = self.last_command_seq
        if since is None:
            since = self.get("/events")["last_seq"]
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"no {name!r} event within {timeout}s")
            r = self._request("GET", "/events", params={
                "since": since, "timeout": min(remaining, 25.0), "topics": name},
                timeout=min(remaining, 25.0) + 15)
            since = r["last_seq"]
            for event in r["events"]:
                if f"{event['topic']}.{event['type']}" == name or event["topic"] == name:
                    if predicate is None or predicate(event):
                        return event

    def on(self, topic: str, callback: Callable[[dict], Any]) -> None:
        """Call `callback(event)` for every event matching `topic` (background thread)."""
        self._listeners.append((topic, callback))
        if self._listen_thread is None or not self._listen_thread.is_alive():
            self._stop_listening.clear()
            self._listen_thread = threading.Thread(target=self._listen, daemon=True,
                                                   name="GladosClientEvents")
            self._listen_thread.start()

    def stop_listening(self) -> None:
        self._stop_listening.set()
        self._listeners.clear()

    def _dispatch(self, event):
        name = f"{event.get('topic')}.{event.get('type')}"
        for topic, cb in list(self._listeners):
            if topic in ("*", "") or name == topic or event.get("topic") == topic \
                    or name.startswith(topic + "."):
                try:
                    cb(event)
                except Exception as exc:  # noqa: BLE001
                    print(f"Glados event callback failed: {exc!r}", file=sys.stderr)

    def _listen(self):
        try:
            from websockets.sync.client import connect as ws_connect
        except ImportError:
            ws_connect = None
        while not self._stop_listening.is_set():
            try:
                if ws_connect is not None:
                    ws_url = self.api.replace("http", "ws", 1) + "/events"
                    if self.token:
                        ws_url += "?token=" + urllib.parse.quote(self.token)
                    with ws_connect(ws_url, open_timeout=10) as ws:
                        while not self._stop_listening.is_set():
                            try:
                                message = ws.recv(timeout=1.0)
                            except TimeoutError:
                                continue
                            event = json.loads(message)
                            if event.get("topic") != "api":
                                self._dispatch(event)
                else:
                    for event in self.events(timeout=5.0):
                        if self._stop_listening.is_set():
                            break
                        self._dispatch(event)
            except Exception:  # noqa: BLE001 -- reconnect
                if self._stop_listening.wait(2.0):
                    break
