"""``mda.armed``: the camera is ready for hardware triggers (api/mda_armed.py).

An externally triggered MDA must not get its first trigger before the camera is
armed. PyMMCorePlus publishes it from the resilient MDA engine right after
``startSequenceAcquisition`` (or before the first ``snapImage``); the
pycromanager backends watch the core. Both are driven here: the first against
pymmcore-plus' bundled demo camera, the second against a fake core.
"""
from __future__ import annotations

import os
import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest
from napari.components import ViewerModel

import glados_pycromanager.GUI.napariGlados as ng
from glados_pycromanager.api import mda_armed
from glados_pycromanager.api.events import EventBus
from glados_pycromanager.api.latest import LatestFrameSlot
from glados_pycromanager.Core import microscopeInterfaceLayer as MIL


def _shared(**kw):
    base = dict(
        api_events=EventBus(),
        latest_frame=LatestFrameSlot(),
        mdaMode=True,
        _mdaRunId=7,
        _mdaLayerName="my layer",
        newestLayerName="my layer",
        _mdaExpectedSavePath="C:/data/run_1",
        _mdaExpectedImages=6,
        config=SimpleNamespace(mda_config=SimpleNamespace(mmcore_wait_for_z_settle="False")),
    )
    base.update(kw)
    return SimpleNamespace(**base)


def _armed_events(sd):
    return [e for e in sd.api_events.since(0)[0] if (e["topic"], e["type"]) == ("mda", "armed")]


# ----------------------------------------------------------------- payload


def test_payload_names_the_run_layer_path_and_image_count():
    sd = _shared()
    mda_armed.publish_mda_armed(sd)

    [event] = _armed_events(sd)
    assert event["data"] == {"id": 7, "layer_name": "my layer",
                             "save_path_expected": "C:/data/run_1", "n_images_expected": 6}


def test_publish_is_a_no_op_with_the_api_off():
    mda_armed.publish_mda_armed(_shared(api_events=None))  # must not raise


def test_begin_run_uses_the_apis_id_and_clears_the_previous_runs_expectations():
    sd = _shared()
    assert mda_armed.begin_mda_run(sd, 42) == 42
    assert sd._mdaRunId == 42 and sd._mdaExpectedSavePath is None and sd._mdaExpectedImages is None
    assert mda_armed.begin_mda_run(sd) != 42


def test_prepare_expected_counts_the_useq_plan():
    import useq
    seq = useq.MDASequence(time_plan={"interval": 0, "loops": 4},
                           channels=[{"config": "DAPI", "exposure": 1}])
    sd = _shared(_mdaExpectedImages=None, _mdaModeParams_useq=seq)

    mda_armed.prepare_expected(sd, "C:/x")

    assert sd._mdaExpectedImages == 4 and sd._mdaExpectedSavePath == "C:/x"


def test_prepare_expected_counts_a_pycromanager_event_list():
    sd = _shared(_mdaExpectedImages=None, _mdaModeParams=[{}, {}, {}])
    mda_armed.prepare_expected(sd)
    assert sd._mdaExpectedImages == 3


def test_start_mda_publishes_the_run_id_with_started():
    import useq

    from glados_pycromanager.Core.MDAGlados import start_mda

    sd = _shared(mda_acq_done_signal=SimpleNamespace(connect=lambda s: None, disconnect=lambda s: None),
                 _mdaDoneSlot=None)
    sd.mdaMode = False
    seq = useq.MDASequence(time_plan={"interval": 0, "loops": 2})

    start_mda(sd, seq, seq, ["C:/d", "x"], None, acquisition_id=11)

    [started] = [e for e in sd.api_events.since(0)[0] if e["type"] == "started"]
    assert started["data"]["id"] == 11 and sd._mdaRunId == 11


# ------------------------------------------------------------ PyMMCorePlus

_SKIP_ON_CI = pytest.mark.skipif(
    os.environ.get("CI") == "true",
    reason="CMMCorePlus() hits a native access violation on the GitHub windows-latest runner",
)


def _demo_core(sd, wait_for_z_settle="False"):
    from pymmcore_plus import CMMCorePlus

    from glados_pycromanager.GUI.GUI_napari import register_resilient_mmcore_mda_engine

    sd.config.mda_config.mmcore_wait_for_z_settle = wait_for_z_settle
    core = CMMCorePlus()
    core.loadSystemConfiguration()
    register_resilient_mmcore_mda_engine(core, sd)
    return core


@_SKIP_ON_CI
@pytest.mark.slow
@pytest.mark.usefixtures("direct_mmcore_signals")
@pytest.mark.parametrize("wait_for_z_settle", ["False", "True"])
def test_sequenced_mda_arms_right_after_start_sequence_acquisition(wait_for_z_settle):
    import useq

    sd = _shared()
    core = _demo_core(sd, wait_for_z_settle)
    order = []
    real_start = core.startSequenceAcquisition

    def start(*a, **k):
        result = real_start(*a, **k)
        order.append("start returned")
        return result

    core.startSequenceAcquisition = start
    publish = mda_armed.publish_mda_armed
    mda_armed.publish_mda_armed = lambda s: (order.append("armed"), publish(s))
    core.mda.events.frameReady.connect(lambda *a: order.append("frame"))
    try:
        core.run_mda(useq.MDASequence(time_plan={"interval": 0, "loops": 5})).join()
    finally:
        mda_armed.publish_mda_armed = publish
        core.mda.events.frameReady.disconnect()

    assert order[:2] == ["start returned", "armed"]
    assert order.count("armed") == 1
    assert order.count("frame") == 5
    assert order.index("armed") < order.index("frame")
    [event] = _armed_events(sd)
    assert event["data"]["id"] == 7 and event["data"]["layer_name"] == "my layer"


@_SKIP_ON_CI
@pytest.mark.slow
@pytest.mark.usefixtures("direct_mmcore_signals")
def test_unsequenced_mda_arms_once_before_the_first_snap():
    import useq

    sd = _shared()
    core = _demo_core(sd)
    order = []
    real_snap = core.snapImage

    def snap():
        order.append("snap")
        return real_snap()

    core.snapImage = snap
    publish = mda_armed.publish_mda_armed
    mda_armed.publish_mda_armed = lambda s: (order.append("armed"), publish(s))
    try:
        # A 0.05 s interval cannot be hardware-sequenced: one snap per event.
        core.run_mda(useq.MDASequence(time_plan={"interval": 0.05, "loops": 3})).join()
    finally:
        mda_armed.publish_mda_armed = publish

    assert order[0] == "armed" and order.count("armed") == 1
    assert order.count("snap") == 3
    assert len(_armed_events(sd)) == 1


@_SKIP_ON_CI
@pytest.mark.slow
@pytest.mark.usefixtures("direct_mmcore_signals")
def test_each_mda_publishes_its_own_armed_event():
    import useq

    sd = _shared()
    core = _demo_core(sd)
    seq = useq.MDASequence(time_plan={"interval": 0, "loops": 2})
    core.run_mda(seq).join()
    core.run_mda(seq).join()
    assert len(_armed_events(sd)) == 2


@_SKIP_ON_CI
@pytest.mark.slow
@pytest.mark.usefixtures("direct_mmcore_signals")
def test_live_mode_legacy_mda_loop_does_not_publish_armed():
    import useq

    sd = _shared(mdaMode=False)  # liveMode's 999-frame MDA runs with mdaMode off
    core = _demo_core(sd)
    core.run_mda(useq.MDASequence(time_plan={"interval": 0, "loops": 2})).join()
    assert _armed_events(sd) == []


# ------------------------------------------------------------- PycroManager


class _FakeMil:
    def __init__(self):
        self.running = False

    def is_sequence_running(self):
        return self.running


def _wait_for(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def test_pycromanager_watcher_publishes_once_the_camera_reports_a_sequence():
    mil = _FakeMil()
    sd = _shared(MILcore=mil)
    thread = mda_armed.watch_pycromanager_armed(sd, poll_s=0.01)
    time.sleep(0.1)
    assert _armed_events(sd) == []  # the camera is not armed yet: a trigger now would be lost

    mil.running = True
    thread.join(timeout=5)

    [event] = _armed_events(sd)
    assert event["data"]["id"] == 7 and event["data"]["layer_name"] == "my layer"


def test_pycromanager_watcher_accepts_a_first_frame_for_plans_that_snap():
    sd = _shared(MILcore=_FakeMil())
    thread = mda_armed.watch_pycromanager_armed(sd, poll_s=0.01)
    sd.latest_frame.put(np.zeros((2, 2), np.uint16), {}, "mda")
    thread.join(timeout=5)
    assert len(_armed_events(sd)) == 1


def test_pycromanager_watcher_falls_back_to_a_timeout():
    sd = _shared(MILcore=_FakeMil())
    thread = mda_armed.watch_pycromanager_armed(sd, timeout_s=0.1, poll_s=0.01)
    thread.join(timeout=5)
    assert len(_armed_events(sd)) == 1


def test_pycromanager_watcher_stays_quiet_when_the_mda_is_cancelled_first():
    sd = _shared(MILcore=_FakeMil())
    thread = mda_armed.watch_pycromanager_armed(sd, timeout_s=5, poll_s=0.01)
    sd._mdaCancelRequested = True
    thread.join(timeout=5)
    assert _armed_events(sd) == []


def test_pycromanager_watcher_ignores_a_run_that_was_replaced():
    mil = _FakeMil()
    sd = _shared(MILcore=mil)
    thread = mda_armed.watch_pycromanager_armed(sd, timeout_s=5, poll_s=0.01)
    sd._mdaRunId = 8  # a newer MDA took over
    mil.running = True
    thread.join(timeout=5)
    assert _armed_events(sd) == []


def test_pycromanager_watcher_is_off_with_the_api():
    assert mda_armed.watch_pycromanager_armed(_shared(api_events=None, MILcore=_FakeMil())) is None


def test_run_pycromanager_mda_starts_the_watcher_before_acquiring(monkeypatch):
    calls = []
    monkeypatch.setattr(mda_armed, "watch_pycromanager_armed", lambda sd: calls.append("watch"))

    class Acq:
        _dataset_disk_location = "C:/data/run_1"

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def acquire(self, events):
            calls.append("acquire")

    sd = _shared(_mdaExpectedImages=None, _mdaModeParams=[{}, {}], _mdaCancelRequested=False)
    handler = ng.napariHandler.__new__(ng.napariHandler)
    handler.shared_data = sd

    handler._run_pycromanager_mda(lambda **kw: Acq(), {})

    assert calls == ["watch", "acquire"]
    assert sd._mdaExpectedSavePath == "C:/data/run_1" and sd._mdaExpectedImages == 2


# ------------------------------------------- the named layer on PyMMCorePlus


class _Bridge:
    def __init__(self, viewer):
        self.viewer = viewer
        self.waited = None

    def submit(self, fn, *a, wait=False, timeout=None, **k):
        self.waited = wait
        return fn(self.viewer, *a, **k)


class _Mil:
    def __init__(self, mi):
        self._mi = mi

    def MI(self):
        return self._mi

    def get_image_height(self):
        return 8

    def get_image_width(self):
        return 8


def _layer_shared(tmp_appdata):
    from glados_pycromanager.GUI.sharedFunctions import Shared_data
    sd = Shared_data()
    sd._mdaModeParams = [{'axes': {'time': t, 'z': z}} for t in range(3) for z in range(2)]
    sd.hw_pixel_size_um = 0.1
    return sd


def test_mmcore_layer_is_built_named_and_plan_shaped_before_the_acquisition(tmp_appdata, monkeypatch):
    import glados_pycromanager.GUI.napari_bridge as nb

    sd = _layer_shared(tmp_appdata)
    viewer = ViewerModel()
    bridge = _Bridge(viewer)
    monkeypatch.setattr(nb, 'get_bridge', lambda s: bridge)
    monkeypatch.setattr(ng, '_camera_dtype', lambda s: np.uint16)
    sd._MILcore = _Mil(MIL.MicroscopeInstance.MMCORE_PLUS)
    sd.config.mda_config.vis_method = 'multiDstack'
    sd._mdaMode = True
    # The worker pre-creates the store first; the layer build must not wait for
    # a frame writer that has not started (an external trigger sends no frame yet).
    monkeypatch.setattr(ng, '_wait_for_zarr_writer_progress',
                        lambda s, *a, **k: pytest.fail('waited for a writer before the MDA started'))

    thread = ng._precreate_mda_layer(sd, 'Triggered run', wait=True)

    assert thread is None  # built inline: the layer exists when this returns
    assert bridge.waited is True
    layer = viewer.layers['Triggered run']
    assert layer.data.shape == (3, 2, 8, 8) and layer.data.dtype == np.uint16


def test_mmcore_layer_reuses_a_preinitialised_store_without_waiting(tmp_appdata, monkeypatch):
    import glados_pycromanager.GUI.napari_bridge as nb

    sd = _layer_shared(tmp_appdata)
    viewer = ViewerModel()
    monkeypatch.setattr(nb, 'get_bridge', lambda s: _Bridge(viewer))
    monkeypatch.setattr(ng, '_camera_dtype', lambda s: np.uint16)
    monkeypatch.setattr(ng, '_wait_for_zarr_writer_progress',
                        lambda s, *a, **k: pytest.fail('waited for a writer before the MDA started'))
    sd._MILcore = _Mil(MIL.MicroscopeInstance.MMCORE_PLUS)
    sd.config.mda_config.vis_method = 'multiDstack'
    sd._mdaMode = True
    ng._create_mda_zarr(sd, 'Triggered run', (3, 2), 8, 8, np.uint16)  # what _preinit_mda_zarr does

    ng._precreate_mda_layer(sd, 'Triggered run', wait=True)

    assert viewer.layers['Triggered run'].data is sd.mdaZarrData['Triggered run']


def test_mmcore_layer_is_still_skipped_at_the_acquire_click(tmp_appdata, monkeypatch):
    sd = _layer_shared(tmp_appdata)
    sd._MILcore = _Mil(MIL.MicroscopeInstance.MMCORE_PLUS)
    sd.config.mda_config.vis_method = 'multiDstack'
    assert ng._precreate_mda_layer(sd, 'MDA') is None  # the worker builds it, in order


def test_a_failed_layer_build_never_fails_the_mda(tmp_appdata, monkeypatch):
    import glados_pycromanager.GUI.napari_bridge as nb

    sd = _layer_shared(tmp_appdata)

    class Broken:
        def submit(self, fn, *a, **k):
            raise TimeoutError('GUI thread is busy')

    monkeypatch.setattr(nb, 'get_bridge', lambda s: Broken())
    monkeypatch.setattr(ng, '_camera_dtype', lambda s: np.uint16)
    sd._MILcore = _Mil(MIL.MicroscopeInstance.MMCORE_PLUS)
    sd.config.mda_config.vis_method = 'multiDstack'
    sd._mdaMode = True

    ng._precreate_mda_layer(sd, 'MDA', wait=True)  # logs, does not raise
