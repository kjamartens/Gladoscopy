"""End to end without a GUI: pymmcore-plus' demo core behind a real MicroscopeService
and a real uvicorn server on an ephemeral port, driven by the Python client.

Covers what the fake-MIL route tests cannot: the owner-thread hop, uvicorn on its own
thread, the discovery file, the frame WebSocket and both event transports.
"""
from __future__ import annotations

import json
import os
import struct
import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest

pymmcore_plus = pytest.importorskip("pymmcore_plus")
pytest.importorskip("uvicorn")

from glados_pycromanager.api.client import GladosClient, GladosError  # noqa: E402
from glados_pycromanager.api.context import HeadlessContext  # noqa: E402
from glados_pycromanager.api.events import EventBus  # noqa: E402
from glados_pycromanager.api.latest import LatestFrameSlot  # noqa: E402
from glados_pycromanager.api.server import ApiServer, ApiSettings  # noqa: E402
from glados_pycromanager.Core.microscope_service import MicroscopeService  # noqa: E402
from glados_pycromanager.Core.microscopeInterfaceLayer import MicroscopeInterfaceLayer  # noqa: E402


@pytest.fixture(scope="module")
def server():
    if os.environ.get("CI") == "true":
        pytest.skip("CMMCorePlus() hits a native access violation on the GitHub windows-latest runner")
    core = pymmcore_plus.CMMCorePlus()
    core.loadSystemConfiguration()  # bundled demo config
    mil = MicroscopeInterfaceLayer()
    mil.set_core(core)
    service = MicroscopeService(mil).start()
    bus = EventBus()
    sd = SimpleNamespace(
        MILcore=mil, microscope_service=service, latest_frame=LatestFrameSlot(),
        liveMode=False, mdaMode=False, external_signals={}, api_events=bus,
        hw_exposure_ms=None, hw_pixel_size_um=None, hw_roi=None, hw_image_shape=None,
        microscope_proxy=lambda priority=None: service.proxy(),
    )
    srv = ApiServer(HeadlessContext(sd, bus), ApiSettings(port=0, token="tok")).start()
    yield srv, sd
    srv.stop()
    service.stop()


@pytest.fixture
def client(server):
    srv, _ = server
    return GladosClient(srv.url, token="tok")


def test_snap_roundtrip_through_the_owner_thread(server, client):
    srv, sd = server
    img = client.snap(exposure_ms=15)
    assert img.dtype == np.uint16 and img.ndim == 2 and img.shape == (512, 512)
    assert img.std() > 0  # the demo camera draws a pattern
    assert client.get_exposure() == pytest.approx(15)
    frame, counter = client.latest_frame(with_counter=True)
    assert np.array_equal(frame, img) and counter == sd.latest_frame.counter


def test_stage_config_and_properties(client):
    x, y = client.move_xy(100, -50)
    assert (x, y) == pytest.approx((100, -50), abs=0.1)
    assert client.move_z(7) == pytest.approx(7, abs=0.1)
    assert client.move_z(1, relative=True) == pytest.approx(8, abs=0.1)
    groups = {g["group"]: g for g in client.config_groups()}
    assert "Channel" in groups
    preset = groups["Channel"]["presets"][-1]
    assert client.set_config("Channel", preset)["current"] == preset
    props = {p["name"]: p for p in client.properties("Camera")}
    assert props["Binning"]["kind"] == "enum" and "1" in props["Binning"]["options"]
    assert client.set_property("Camera", "Binning", "2") == "2"
    client.set_property("Camera", "Binning", "1")
    with pytest.raises(GladosError) as err:
        client.properties("NoSuchDevice")
    assert err.value.status == 404


def test_roi_set_and_clear(client):
    assert client.set_roi(10, 20, 100, 80) == {"x": 10, "y": 20, "width": 100, "height": 80}
    assert client.snap().shape == (80, 100)
    assert client.clear_roi()["width"] == 512


def test_gui_routes_say_501_and_errors_are_typed(client):
    with pytest.raises(GladosError) as err:
        client.live(True)
    assert err.value.status == 501 and err.value.error == "requires_gui"


def test_events_by_long_poll_wait_for_and_callbacks(client):
    client.signal("hello", {"n": 1})
    ev = client.wait_for("external.signal", timeout=5)  # resumes from the command's seq
    assert ev["data"] == {"name": "hello", "value": {"n": 1}}

    got = []
    done = threading.Event()
    client.on("external", lambda e: (got.append(e), done.set()))
    time.sleep(0.5)  # let the listener connect
    client.signal("again", 2)
    assert done.wait(10), "callback never fired"
    client.stop_listening()
    assert got[0]["data"]["name"] == "again"


def test_frame_stream_websocket(server, client):
    from websockets.sync.client import connect
    srv, sd = server
    client.snap()
    with connect(srv.url.replace("http", "ws") + "/api/v1/stream/frames?bin=2&token=tok") as ws:
        msg = ws.recv(timeout=10)
        assert isinstance(msg, bytes)
        n = struct.unpack("<I", msg[:4])[0]
        header = json.loads(msg[4:4 + n])
        pixels = np.frombuffer(msg[4 + n:], dtype=header["dtype"]).reshape(header["shape"])
        assert header["shape"] == [256, 256] and pixels.shape == (256, 256)


def test_token_is_enforced_for_cross_origin(server):
    srv, _ = server
    import urllib.error
    import urllib.request
    req = urllib.request.Request(srv.url + "/api/v1/status", headers={"Origin": "http://evil.example"})
    with pytest.raises(urllib.error.HTTPError) as err:
        urllib.request.urlopen(req, timeout=5)
    assert err.value.code == 401


def test_discovery_file_connect(server, tmp_path):
    from glados_pycromanager.api.auth import write_runtime_file
    srv, _ = server
    write_runtime_file({"url": srv.url, "token": "tok", "pid": os.getpid()}, root=str(tmp_path))
    c = GladosClient.connect(runtime_file=str(tmp_path / "api_runtime.json"))
    assert c.url == srv.url and c.token == "tok" and c.status()["backend"] == "MMCORE_PLUS"


def test_port_in_use_fails_fast(server):
    srv, sd = server
    other = ApiServer(HeadlessContext(sd, EventBus()), ApiSettings(port=srv.port, token="x"))
    with pytest.raises(OSError):
        other.start()
