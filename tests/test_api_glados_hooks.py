"""The Glados-side pieces the external API relies on: the hooks, the MDA start/cancel
helpers lifted out of MDAGlados, path-based recipe loading and the live-pause helper."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pytest

from glados_pycromanager.api.events import EventBus
from glados_pycromanager.api.latest import LatestFrameSlot


def _shared(**kw):
    return SimpleNamespace(api_events=EventBus(rate_limits_hz={"frame": 1000.0}),
                           latest_frame=LatestFrameSlot(), **kw)


# ------------------------------------------------------------------- hooks


def test_on_frame_fills_the_slot_and_publishes_metadata_only():
    from glados_pycromanager.api.hooks import on_frame
    sd = _shared()
    img = np.ones((4, 5), np.uint16)
    on_frame(sd, img, {"Axes": {"time": 3, "z": np.int64(1)}}, "mda")
    image, _meta, counter, _t, source = sd.latest_frame.get()
    assert image is img and counter == 1 and source == "mda"
    ev = sd.api_events.since(0)[0][-1]
    assert (ev["topic"], ev["type"]) == ("frame", "mda")
    assert ev["data"] == {"counter": 1, "shape": [4, 5], "dtype": "uint16", "axes": {"time": 3, "z": 1}}


def test_on_frame_never_raises():
    from glados_pycromanager.api.hooks import on_frame
    on_frame(SimpleNamespace(), np.zeros(2), None, "live")  # no slot, no bus


def test_on_rt_result_keeps_the_latest_and_summarises():
    from glados_pycromanager.api.hooks import on_rt_result
    sd = _shared()
    info = {"LineEdit#FFT_im.RealTimeFFT#LogScale": "True"}
    big = np.zeros((300, 300))
    on_rt_result(sd, info, [big, {"Axes": {"time": 2}}])
    assert sd._api_rt_results["FFT_im.RealTimeFFT"][0] is big
    ev = sd.api_events.since(0)[0][-1]
    assert ev["data"]["function"] == "FFT_im.RealTimeFFT"
    assert ev["data"]["result"]["__array__"] and ev["data"]["result"]["shape"] == [300, 300]


def test_rt_function_name_falls_back_to_the_display_name_map():
    from glados_pycromanager.api.hooks import rt_function_name
    info = {"__selectedDropdownEntryRTAnalysis__": "Counter",
            "__displayNameFunctionNameMap__": [["Counter", "RT_counter.Count"]]}
    assert rt_function_name(info) == "RT_counter.Count"


def test_mda_done_and_mode_hooks():
    pytest.importorskip("PyQt5")
    from PyQt5.QtCore import QObject, pyqtSignal

    from glados_pycromanager.api.hooks import install_hooks

    class Signals(QObject):
        mda_acq_done_signal = pyqtSignal(bool)
        acqModeChanged = pyqtSignal(str, bool)

    holder = Signals()
    sd = _shared(mda_acq_done_signal=holder.mda_acq_done_signal,
                 acqModeChanged=holder.acqModeChanged, _mdaCancelRequested=True,
                 mdaSavedPath="C:/data/run_1",
                 warningErrorInfoInfo={"Errors": [], "Warnings": [], "Info": {}})
    hooks = install_hooks(sd, log_level="OFF")
    try:
        holder.mda_acq_done_signal.emit(True)
        holder.acqModeChanged.emit("live", True)
        events = {f"{e['topic']}.{e['type']}": e["data"] for e in sd.api_events.since(0)[0]}
        assert events["mda.finished"] == {"success": False, "cancelled": True, "path": "C:/data/run_1",
                                          "metadata_path": None}
        assert events["acq.mode_changed"] == {"mode": "live", "on": True}
        assert sd._mdaCancelRequested is False
        hooks.poll()
        names = {f"{e['topic']}.{e['type']}" for e in sd.api_events.since(0)[0]}
        assert "status.messages" in names
    finally:
        hooks.uninstall()


# ------------------------------------------------------- MDA start / cancel


def test_cancel_mda_per_backend():
    from glados_pycromanager.Core import microscopeInterfaceLayer as MIL
    from glados_pycromanager.Core.MDAGlados import cancel_mda

    assert cancel_mda(SimpleNamespace(mdaMode=False)) is False

    mil = MagicMock()
    mil.MI.return_value = MIL.MicroscopeInstance.MMCORE_PLUS
    sd = SimpleNamespace(mdaMode=True, MILcore=mil)
    assert cancel_mda(sd) is True and sd._mdaCancelRequested is True
    mil.core.mda.cancel.assert_called_once()

    acq = MagicMock()
    mil = MagicMock()
    mil.MI.return_value = MIL.MicroscopeInstance.PYCROMANAGER_PYTHON
    sd = SimpleNamespace(mdaMode=True, MILcore=mil, _mdaModeAcqData=acq)
    cancel_mda(sd)
    acq.abort.assert_called_once()
    mil.stop_sequence_acquisition.assert_not_called()


def test_start_mda_sets_the_plan_claims_the_slot_and_flips_mda_mode():
    import useq

    from glados_pycromanager.Core.MDAGlados import start_mda

    flips = []

    class SD:
        mda_acq_done_signal = MagicMock()
        api_events = None
        _mdaDoneSlot = None

        @property
        def mdaMode(self):
            return bool(flips)

        @mdaMode.setter
        def mdaMode(self, value):
            flips.append(value)

    sd = SD()
    seq = useq.MDASequence(time_plan={"interval": 0, "loops": 2})
    slot = MagicMock()
    start_mda(sd, seq, seq, ["C:/d", "x"], None, done_slot=slot, active_object="obj")
    assert sd._mdaModeParams is seq and sd._mdaModeParams_useq is seq
    assert sd._mdaModeSaveLoc == ["C:/d", "x"] and sd.activeMDAobject == "obj"
    assert sd._mdaDoneSlot is slot and flips == [True] and sd._mdaCancelRequested is False


# --------------------------------------------------------------- recipes


def test_load_graph_from_path_resets_counters_and_publishes(tmp_path):
    from glados_pycromanager.autonomous.recipe_io import load_graph_from_path
    bus = EventBus()
    fc = MagicMock()
    fc.nodeInfo = {"acqStart": {"NodeCounter": 3, "NodeCounterNeverReset": 4}, "__meta": {}}
    fc.shared_data = SimpleNamespace(api_events=bus, warningErrorInfoInfo={"Info": {"Other": None}})
    fc.nodes = []
    load_graph_from_path(fc, tmp_path / "r.json")
    fc.clearGraph.assert_called_once()
    fc.loadGraph_KM.assert_called_once_with(str(tmp_path / "r.json"))
    assert fc.nodeInfo["acqStart"] == {"NodeCounter": 0, "NodeCounterNeverReset": 0}
    assert bus.since(0)[0][0]["type"] == "loaded"


# ------------------------------------------------------------ live pause


def test_run_with_live_mode_paused_restarts_live_even_on_failure(monkeypatch):
    import glados_pycromanager.GUI.MMcontrols as mm
    monkeypatch.setattr(mm, "waitForLiveModeWorkerStopped", lambda sd, label: True)
    sd = SimpleNamespace(liveMode=True)
    seen = []
    assert mm.runWithLiveModePaused(sd, lambda: seen.append(sd.liveMode), "t") is True
    assert seen == [False] and sd.liveMode is True

    def boom():
        raise ValueError("bad exposure")

    with pytest.raises(ValueError):
        mm.runWithLiveModePaused(sd, boom, "t")
    assert sd.liveMode is True


def test_run_with_live_mode_paused_skips_when_the_worker_does_not_stop(monkeypatch):
    import glados_pycromanager.GUI.MMcontrols as mm
    monkeypatch.setattr(mm, "waitForLiveModeWorkerStopped", lambda sd, label: False)
    sd = SimpleNamespace(liveMode=True)
    fn = MagicMock()
    assert mm.runWithLiveModePaused(sd, fn, "t") is False
    fn.assert_not_called()
