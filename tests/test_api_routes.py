"""The API routes against a fake MIL: status codes, payloads, image formats, auth.

GUI calls run inline here (a context with has_gui=True whose gui_call is a plain
call), so the routes are exercised without Qt; the real-thread path is covered by
test_api_server_real_core.py.
"""
import io
import json

import numpy as np
import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from glados_pycromanager.api.context import ApiContext  # noqa: E402
from glados_pycromanager.api.events import EventBus  # noqa: E402
from glados_pycromanager.api.latest import LatestFrameSlot  # noqa: E402
from glados_pycromanager.api.server import ApiSettings, create_app  # noqa: E402

BASE = "http://127.0.0.1:8765"
#: TestClient reports its peer as "testclient" by default, which is not loopback.
LOCAL_CLIENT = ("127.0.0.1", 50000)


class FakeShared:
    def __init__(self, mil):
        self.MILcore = mil
        self.latest_frame = LatestFrameSlot()
        self.liveMode = False
        self.mdaMode = False
        self.external_signals = {}
        self.hw_exposure_ms = None
        self.hw_pixel_size_um = None
        self.api_events = None
        self.napariViewer = None
        self.nodzInstance = None
        self.rtAnalysisPanel = None

    def microscope_proxy(self, priority=None):
        return self.MILcore


class InlineGuiContext(ApiContext):
    has_gui = True


@pytest.fixture
def api(fake_mil):
    fake_mil.populate_demo_state()
    sd = FakeShared(fake_mil)
    bus = EventBus()
    sd.api_events = bus
    ctx = InlineGuiContext(sd, bus)
    settings = ApiSettings(token="secret-token")
    client = TestClient(create_app(ctx, settings), base_url=BASE, client=LOCAL_CLIENT)
    return client, sd, bus, settings


def test_status_and_capabilities(api):
    client, sd, bus, _ = api
    s = client.get("/api/v1/status").json()
    assert s["backend"] == "PYCROMANAGER_PYTHON" and s["live"] is False and s["has_gui"] is True
    caps = client.get("/api/v1/capabilities").json()
    assert "snap" in caps["hardware"] and caps["exec_enabled"] is False


def test_snap_then_fetch_in_every_format(api, fake_mil):
    client, sd, bus, _ = api
    fake_mil._image = (np.arange(64 * 48, dtype=np.uint16).reshape(48, 64))
    r = client.post("/api/v1/snap", json={"exposure_ms": 25, "show_in_napari": False})
    assert r.status_code == 200 and r.json()["shape"] == [48, 64]
    assert fake_mil._exposure_ms == 25

    raw = client.get("/api/v1/images/snap")
    assert raw.headers["x-glados-shape"] == "48,64" and raw.headers["x-glados-dtype"] == "uint16"
    img = np.frombuffer(raw.content, np.uint16).reshape(48, 64)
    assert np.array_equal(img, fake_mil._image)

    npy = np.load(io.BytesIO(client.get("/api/v1/images/snap?format=npy").content))
    assert np.array_equal(npy, fake_mil._image)

    js = client.get("/api/v1/images/snap?format=json").json()
    import base64
    assert js["shape"] == [48, 64] and js["metadata"]["source"] == "snap"
    assert np.array_equal(np.frombuffer(base64.b64decode(js["data_b64"]), np.uint16).reshape(48, 64),
                          fake_mil._image)

    png = client.get("/api/v1/images/snap?format=png&autoscale=true")
    assert png.headers["content-type"] == "image/png" and png.content[:4] == b"\x89PNG"

    latest = client.get("/api/v1/images/latest")
    assert latest.headers["x-glados-frame"] == "1"
    assert any(e["topic"] == "snap" for e in bus.since(0)[0])


def test_snap_refused_while_live(api):
    client, sd, *_ = api
    sd.liveMode = True
    r = client.post("/api/v1/snap", json={})
    assert r.status_code == 409 and r.json()["error"] == "busy"


def test_latest_after_times_out_with_504(api):
    client, *_ = api
    r = client.get("/api/v1/images/latest?after=5&timeout=0.1")
    assert r.status_code == 504


def test_no_frame_yet_is_404(api):
    client, *_ = api
    assert client.get("/api/v1/images/latest").status_code == 404


def test_exposure_stage_config_roi(api, fake_mil):
    client, sd, bus, _ = api
    assert client.put("/api/v1/exposure", json={"exposure_ms": 42}).json()["exposure_ms"] == 42
    assert client.put("/api/v1/exposure", json={"exposure_ms": -1}).status_code == 422

    assert client.get("/api/v1/stage/xy").json() == {"device": "DemoXY", "x": 0.0, "y": 0.0}
    r = client.put("/api/v1/stage/xy", json={"x": 10, "y": 20}).json()
    assert (r["x"], r["y"]) == (10.0, 20.0)
    r = client.put("/api/v1/stage/z", json={"z": 3.5}).json()
    assert r == {"device": "DemoStage", "z": 3.5}
    r = client.put("/api/v1/stage/z", json={"z": 1, "relative": True}).json()
    assert r["z"] == 4.5

    groups = client.get("/api/v1/config-groups").json()
    assert groups[0]["group"] == "Channel" and groups[0]["current"] == "DAPI"
    r = client.put("/api/v1/config-groups/Channel", json={"preset": "FITC"})
    assert r.status_code == 200 and r.json()["current"] == "FITC"
    assert client.put("/api/v1/config-groups/Channel", json={"preset": "Nope"}).status_code == 400
    assert client.get("/api/v1/config-groups/Missing").status_code == 404

    assert client.put("/api/v1/roi", json={"x": 1, "y": 2, "width": 30, "height": 40}).json() == \
        {"x": 1, "y": 2, "width": 30, "height": 40}
    assert client.delete("/api/v1/roi").json()["width"] == 512
    names = [f"{e['topic']}.{e['type']}" for e in bus.since(0)[0]]
    assert {"stage.xy_moved", "stage.z_moved", "config.changed", "roi.changed"} <= set(names)


def test_gui_only_routes_answer_501_headless(fake_mil):
    from glados_pycromanager.api.context import HeadlessContext
    sd = FakeShared(fake_mil)
    bus = EventBus()
    client = TestClient(create_app(HeadlessContext(sd, bus), ApiSettings(token="t")), base_url=BASE)
    for method, path, body in [("put", "/api/v1/live", {"on": True}),
                               ("post", "/api/v1/mda", {"sequence": {}}),
                               ("get", "/api/v1/recipes/state", None),
                               ("get", "/api/v1/rt/methods", None),
                               ("get", "/api/v1/napari/layers", None)]:
        r = getattr(client, method)(path, **({"json": body} if body is not None else {}))
        assert r.status_code == 501, (path, r.text)
        assert r.json()["error"] == "requires_gui"


def test_last_acquisition_reports_ndtiff_axes_as_json(api):
    """NDTiff's `axes` values are `SortedSet`s, not sets/lists: `GET /mda/last` was a 500
    for every saved acquisition (the MMCORE_PLUS default save format)."""
    sortedcontainers = pytest.importorskip("sortedcontainers")
    client, sd, _bus, _settings = api

    class FakeNDTiffDataset:
        axes = {"time": sortedcontainers.SortedSet([10, 2, 1]),
                "channel": sortedcontainers.SortedSet(["DAPI", "FITC"])}
        image_height, image_width = 200, 300
        path = "C:/data/acq_1"

    sd.mdaCurrentDataset = FakeNDTiffDataset()
    body = client.get("/api/v1/mda/last")
    assert body.status_code == 200, body.text
    out = body.json()
    assert out["kind"] == "ndtiff"
    assert out["axes"] == {"time": [1, 2, 10], "channel": ["DAPI", "FITC"]}
    assert out["image_shape"] == [200, 300]


def test_mda_rejects_an_invalid_sequence(api):
    client, *_ = api
    r = client.post("/api/v1/mda", json={"sequence": {"time_plan": {"loops": "many"}}})
    assert r.status_code == 400 and "invalid MDA sequence" in r.json()["detail"]


def test_mda_refused_while_one_runs(api):
    client, sd, *_ = api
    sd.mdaMode = True
    r = client.post("/api/v1/mda", json={"sequence": {"time_plan": {"interval": 0, "loops": 2}}})
    assert r.status_code == 409


def test_long_poll_and_seq_header(api):
    client, sd, bus, _ = api
    first = client.get("/api/v1/events").json()
    assert first == {"events": [], "last_seq": 0, "gap": False}
    r = client.post("/api/v1/signals/go", json={"value": {"n": 1}, "as_variable": False})
    assert r.headers["x-glados-seq"] == "0"
    poll = client.get("/api/v1/events?since=0&timeout=0&topics=external").json()
    assert poll["events"][0]["data"] == {"name": "go", "value": {"n": 1}}
    assert sd.external_signals["go"]["value"] == {"n": 1}
    assert client.get("/api/v1/signals").json()["go"]["value"] == {"n": 1}


def test_websocket_events(api):
    client, sd, bus, _ = api
    with client.websocket_connect(BASE.replace("http", "ws") + "/api/v1/events?topics=mda") as ws:
        hello = ws.receive_json()
        assert hello["type"] == "hello"
        bus.publish("frame", "live", {})
        bus.publish("mda", "finished", {"success": True})
        msg = ws.receive_json()
        assert (msg["topic"], msg["type"]) == ("mda", "finished")


def test_exec_disabled_by_default(api):
    client, *_ = api
    r = client.post("/api/v1/exec", json={"code": "result = 1"})
    assert r.status_code == 403 and "disabled" in r.json()["detail"]


def test_exec_refused_for_a_remote_client_even_when_enabled(fake_mil):
    sd = FakeShared(fake_mil)
    client = TestClient(create_app(InlineGuiContext(sd, EventBus()), ApiSettings(token="t", allow_exec=True)),
                        base_url=BASE, client=("192.168.1.9", 50000))
    r = client.post("/api/v1/exec", json={"code": "result = 1"})
    assert r.status_code == 403 and "this PC" in r.json()["detail"]


def test_exec_runs_when_enabled(fake_mil):
    sd = FakeShared(fake_mil)
    bus = EventBus()
    client = TestClient(create_app(InlineGuiContext(sd, bus), ApiSettings(token="t", allow_exec=True)),
                        base_url=BASE, client=LOCAL_CLIENT)
    r = client.post("/api/v1/exec", json={"code": "print('hi')\nresult = np.arange(3)"}).json()
    assert r["stdout"] == "hi\n" and r["result"] == [0, 1, 2] and r["error"] is None
    r = client.post("/api/v1/exec", json={"code": "1/0"}).json()
    assert "ZeroDivisionError" in r["error"]


# ------------------------------------------------------------------- auth


def test_cross_origin_requests_need_the_token(api):
    client, *_ = api
    evil = {"origin": "http://evil.example"}
    assert client.get("/api/v1/status", headers=evil).status_code == 401
    ok = client.get("/api/v1/status", headers={**evil, "authorization": "Bearer secret-token"})
    assert ok.status_code == 200
    assert client.get("/api/v1/status?token=secret-token", headers=evil).status_code == 200
    # Same origin (the console itself) needs nothing on localhost.
    assert client.get("/api/v1/status", headers={"origin": BASE}).status_code == 200


def test_allowed_origin_skips_the_token(fake_mil):
    sd = FakeShared(fake_mil)
    settings = ApiSettings(token="t", allowed_origins=("http://localhost:3000",))
    client = TestClient(create_app(InlineGuiContext(sd, EventBus()), settings), base_url=BASE)
    assert client.get("/api/v1/status", headers={"origin": "http://localhost:3000"}).status_code == 200


def test_dns_rebinding_host_is_refused(api):
    client, *_ = api
    assert client.get("/api/v1/status", headers={"host": "attacker.example"}).status_code == 403


def test_token_required_off_loopback(fake_mil):
    sd = FakeShared(fake_mil)
    settings = ApiSettings(host="0.0.0.0", token="t")
    assert settings.token_required
    client = TestClient(create_app(InlineGuiContext(sd, EventBus()), settings),
                        base_url="http://192.168.1.5:8765")
    assert client.get("/api/v1/status").status_code == 401
    assert client.get("/api/v1/status", headers={"authorization": "Bearer t"}).status_code == 200
    # The console page and the ping stay reachable so the user can enter the token.
    assert client.get("/api/v1/ping").status_code == 200
    assert client.get("/").status_code == 200


def test_console_and_static_files_are_served(api):
    client, *_ = api
    page = client.get("/")
    assert page.status_code == 200 and "Glados API Console" in page.text
    for f in ("glados.js", "console.js", "console.css"):
        assert client.get(f"/static/{f}").status_code == 200


def test_settings_from_config_parses_strings():
    from glados_pycromanager.GUI.sharedFunctions import ApiConfig
    cfg = ApiConfig()
    cfg.require_token = "True"
    cfg.allowed_origins = "http://a:1/, http://b:2"
    s = ApiSettings.from_config(cfg, port=9000)
    assert s.require_token is True and s.port == 9000
    assert s.allowed_origins == ("http://a:1", "http://b:2")
    assert json.loads(json.dumps(s.allowed_origins))


# ------------------------------------------------- repeats and stored metadata


@pytest.fixture
def started(monkeypatch):
    """Capture what the route hands to `MDAGlados.start_mda` instead of acquiring."""
    import glados_pycromanager.Core.MDAGlados as mda_mod

    calls = []
    monkeypatch.setattr(mda_mod, "start_mda",
                        lambda *args, **kwargs: calls.append((args, kwargs)))
    return calls


_ZT = {"axis_order": "zt", "time_plan": {"interval": 0, "loops": 4},
       "z_plan": {"range": 2, "step": 1}}


def test_mda_with_repeats_builds_a_plan(api, started):
    from glados_pycromanager.Core.mda_plan import is_plan

    client, *_ = api
    r = client.post("/api/v1/mda", json={
        "sequence": _ZT, "repeats": {"r1": {"count": 5}}, "loop_order": ["r1", "z", "t"]})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["events"] == 60
    assert out["loop_order"] == ["r1", "z", "t"]
    assert out["repeats"] == {"r1": {"count": 5, "interval_s": 0.0}}
    assert out["sizes"] == {"r1": 5, "z": 3, "time": 4}
    (args, kwargs), = started
    assert is_plan(args[1]) and args[1].n_events == 60
    assert kwargs["store_metadata"] is True


def test_mda_without_repeats_is_the_plain_sequence(api, started):
    import useq

    client, *_ = api
    r = client.post("/api/v1/mda", json={"sequence": _ZT, "store_metadata": False})
    assert r.status_code == 200, r.text
    assert r.json()["events"] == 12 and r.json()["repeats"] == {}
    (args, kwargs), = started
    assert isinstance(args[1], useq.MDASequence)
    assert kwargs["store_metadata"] is False


@pytest.mark.parametrize("body, message", [
    ({"repeats": {"r1": {"count": 2}}, "loop_order": ["r2", "z", "t"]}, "not defined"),
    ({"repeats": {"loop": {"count": 2}}}, "not a repeat key"),
    ({"sequence": {**_ZT, "time_plan": {"interval": 1, "loops": 4}},
      "repeats": {"r1": {"count": 2, "interval_s": 5}}}, "Only one loop"),
])
def test_mda_refuses_a_plan_that_cannot_run(api, started, body, message):
    client, *_ = api
    r = client.post("/api/v1/mda", json={"sequence": _ZT, **body})
    assert r.status_code == 400 and message in r.json()["detail"], r.text
    assert started == []


def test_mda_repeat_count_is_validated_by_the_schema(api, started):
    client, *_ = api
    r = client.post("/api/v1/mda", json={"sequence": _ZT, "repeats": {"r1": {"count": 0}}})
    assert r.status_code == 422 and started == []


def test_last_metadata_serves_the_sidecar_files(api, tmp_path):
    from glados_pycromanager.Core.acquisition_metadata import AcquisitionMetadataRecorder

    client, sd, *_ = api
    assert client.get("/api/v1/mda/last/metadata").status_code == 404
    recorder = AcquisitionMetadataRecorder({"backend": "test"}, str(tmp_path / "run_1"))
    for t in range(3):
        recorder.record({"r1": 0, "time": t})
    sd.mdaMetadataPaths = recorder.finish()

    summary = client.get("/api/v1/mda/last/metadata").json()
    assert summary["summary"]["frames_recorded"] == 3 and "rows" not in summary
    full = client.get("/api/v1/mda/last/metadata?frames=true").json()
    assert full["columns"][:3] == ["frame", "r1", "time"] and len(full["rows"]) == 3
    last = client.get("/api/v1/mda/last").json()
    assert last["metadata_path"] == sd.mdaMetadataPaths["metadata"]
    assert last["frames_path"] == sd.mdaMetadataPaths["frames"]


def test_last_frame_addresses_a_repeat_axis(api):
    import numpy as np

    client, sd, *_ = api

    class FakeNDTiffDataset:
        axes = {"r1": [0, 1], "time": [0, 1]}
        image_height, image_width = 4, 4
        path = "C:/data/acq_1"
        reads = []

        def read_image(self, **axes):
            self.reads.append(axes)
            return np.zeros((4, 4), dtype=np.uint16)

    sd.mdaCurrentDataset = FakeNDTiffDataset()
    r = client.get("/api/v1/mda/last/frame?r1=1&time=0")
    assert r.status_code == 200, r.text
    read = {k: v for k, v in FakeNDTiffDataset.reads[-1].items() if v is not None}
    assert read == {"r1": 1, "time": 0}



# ------------------------------------------------------------- arm-once MDAs


def test_mda_arm_once_is_passed_through(api, started):
    client, *_ = api
    r = client.post("/api/v1/mda", json={
        "sequence": _ZT, "repeats": {"r1": {"count": 5}}, "loop_order": ["r1", "z", "t"],
        "arm_once": True, "trigger_timeout_s": 12.5})
    assert r.status_code == 200, r.text
    assert r.json()["arm_once"] is True
    (_args, kwargs), = started
    assert kwargs["arm_once"] is True and kwargs["trigger_timeout_s"] == 12.5


def test_mda_without_arm_once_defaults_off(api, started):
    client, *_ = api
    assert client.post("/api/v1/mda", json={"sequence": _ZT}).status_code == 200
    (_args, kwargs), = started
    assert kwargs["arm_once"] is False and kwargs["trigger_timeout_s"] is None


@pytest.mark.parametrize("body", [
    {"sequence": {**_ZT, "time_plan": {"interval": 0.5, "loops": 4}}},
    {"repeats": {"r1": {"count": 2, "interval_s": 1}}, "loop_order": ["r1", "z", "t"]},
])
def test_mda_arm_once_refuses_intervals(api, started, body):
    client, *_ = api
    r = client.post("/api/v1/mda", json={"sequence": _ZT, **body, "arm_once": True})
    assert r.status_code == 400 and "Arm camera once" in r.json()["detail"], r.text
    assert started == []


def test_capabilities_list_arm_once(api):
    client, *_ = api
    assert "mda.arm_once" in client.get("/api/v1/capabilities").json()["acquisition"]


# ------------------------------------------------------- alternating ("snake") loops


def test_mda_alternate_is_passed_through_and_echoed(api, started):
    from glados_pycromanager.Core.mda_plan import is_plan

    client, *_ = api
    r = client.post("/api/v1/mda", json={
        "sequence": _ZT, "repeats": {"r1": {"count": 3}}, "loop_order": ["r1", "z", "t"],
        "alternate": ["z"], "arm_once": True})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["alternate"] == ["z"] and out["events"] == 36
    (args, _kwargs), = started
    plan = args[1]
    assert is_plan(plan) and plan.alternate == ("z",)
    assert [e.index["z"] for e in plan.events() if e.index["r1"] == 1 and e.index["t"] == 0] == [2, 1, 0]


def test_mda_without_alternate_echoes_an_empty_list(api, started):
    client, *_ = api
    r = client.post("/api/v1/mda", json={"sequence": _ZT})
    assert r.status_code == 200 and r.json()["alternate"] == []


@pytest.mark.parametrize("alternate", [["q"], ["r2"]])
def test_mda_invalid_alternate_is_a_400(api, started, alternate):
    client, *_ = api
    r = client.post("/api/v1/mda", json={
        "sequence": _ZT, "repeats": {"r1": {"count": 2}}, "loop_order": ["r1", "z", "t"],
        "alternate": alternate})
    assert r.status_code == 400, r.text
    assert "alternate" in r.json()["detail"] and alternate[0] in r.json()["detail"]
    assert started == []


def test_mda_alternate_takes_a_single_name_as_a_string(api, started):
    client, *_ = api
    r = client.post("/api/v1/mda", json={"sequence": _ZT, "alternate": "z",
                                         "loop_order": ["t", "z"]})
    assert r.status_code == 200 and r.json()["alternate"] == ["z"], r.text


def test_mda_alternate_of_the_wrong_type_is_refused(api, started):
    client, *_ = api
    r = client.post("/api/v1/mda", json={"sequence": _ZT, "alternate": 5})
    assert r.status_code == 422 and started == []


def test_capabilities_list_alternate(api):
    client, *_ = api
    assert "mda.alternate" in client.get("/api/v1/capabilities").json()["acquisition"]


def test_python_client_sends_alternate_as_a_list(monkeypatch):
    from glados_pycromanager.api.client import GladosClient

    sent = []
    g = GladosClient.__new__(GladosClient)
    monkeypatch.setattr(g, "post", lambda path, body: sent.append(body) or {}, raising=False)
    g.run_mda({}, alternate="z")
    g.run_mda({}, alternate=["c", "z"])
    g.run_mda({})
    assert [b.get("alternate") for b in sent] == [["z"], ["c", "z"], None]
