"""Arm-once on real cores: pymmcore-plus' demo camera and the pycromanager Python backend.

The demo `DStage` Z is not sequenceable, so the stock engines start one camera sequence
per z-plane -- exactly the re-arm an externally triggered z-stack loses triggers in.
Arm-once must start **one** sequence for the whole plan, move Z per block, and deliver
every frame with its own event.
"""
from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import pytest
import useq

from glados_pycromanager.Core.mda_plan import build_plan

_SKIP_ON_CI = pytest.mark.skipif(
    os.environ.get("CI") == "true",
    reason="CMMCorePlus() hits a native access violation on the GitHub windows-latest runner",
)
MM_DIR = Path(r"C:\Program Files\Micro-Manager-2.0")


def _plan():
    seq = useq.MDASequence(z_plan={"range": 2, "step": 1},
                           time_plan={"interval": 0, "loops": 4}, axis_order="zt")
    return build_plan(seq, ["r1", "z", "t"], {"r1": {"count": 2}})   # 2 x 3 x 4 = 24


def _shared(arm_once):
    from glados_pycromanager.api.events import EventBus
    return SimpleNamespace(
        mdaMode=True, _mdaArmOnce=arm_once, _mdaCancelRequested=False, _mdaTriggerTimeoutS=10,
        api_events=EventBus(), _mdaRunId=1, _mdaLayerName=None, newestLayerName=None,
        config=SimpleNamespace(mda_config=SimpleNamespace(mmcore_wait_for_z_settle="False")))


def _armed(sd):
    return [e for e in sd.api_events.since(0)[0] if (e["topic"], e["type"]) == ("mda", "armed")]


def _run_mmcore(arm_once, plan=None):
    from pymmcore_plus import CMMCorePlus

    from glados_pycromanager.Core.mda_plan import plan_events
    from glados_pycromanager.GUI.GUI_napari import register_resilient_mmcore_mda_engine

    sd = _shared(arm_once)
    core = CMMCorePlus()
    core.loadSystemConfiguration()
    register_resilient_mmcore_mda_engine(core, sd)
    starts, zs, frames = [], [], []
    real_start, real_z = core.startSequenceAcquisition, core.setZPosition
    core.startSequenceAcquisition = lambda *a: (starts.append(a), real_start(*a))[1]
    core.setZPosition = lambda *a: (zs.append(round(a[-1], 3)), real_z(*a))[1]
    core.mda.events.frameReady.connect(
        lambda img, ev, md: frames.append((dict(ev.index), ev.z_pos, img.shape)))
    core.run_mda(list(plan_events(plan if plan is not None else _plan()))).join()
    return sd, starts, zs, frames


@_SKIP_ON_CI
@pytest.mark.slow
@pytest.mark.usefixtures("direct_mmcore_signals")
def test_mmcore_arm_once_is_one_sequence_with_z_moves_between_blocks():
    sd, starts, zs, frames = _run_mmcore(arm_once=True)
    assert len(starts) == 1 and starts[0][0] == 24
    assert zs == [-1.0, 0.0, 1.0, -1.0, 0.0, 1.0]
    assert len(frames) == 24
    expected = [{"r1": r, "z": z, "t": t} for r in range(2) for z in range(3) for t in range(4)]
    assert [f[0] for f in frames] == expected
    assert all(f[1] == f[0]["z"] - 1 for f in frames)
    assert len(_armed(sd)) == 1
    assert sd._mdaArmOnceStats.received == 24 and sd._mdaArmOnceStats.transitions == 5


@_SKIP_ON_CI
@pytest.mark.slow
@pytest.mark.usefixtures("direct_mmcore_signals")
def test_mmcore_arm_once_snake_z_stays_put_at_the_turnaround():
    """alternate=["z"]: one sequence, z runs -1 0 1 | 1 0 -1, so the turnaround is a
    transition with no move; every frame keeps the index of its plane."""
    seq = useq.MDASequence(z_plan={"range": 2, "step": 1},
                           time_plan={"interval": 0, "loops": 4}, axis_order="zt")
    plan = build_plan(seq, ["r1", "z", "t"], {"r1": {"count": 2}}, ["z"])
    sd, starts, zs, frames = _run_mmcore(arm_once=True, plan=plan)
    assert len(starts) == 1 and starts[0][0] == 24
    assert zs == [-1.0, 0.0, 1.0, 0.0, -1.0]
    expected = [{"r1": r, "z": z, "t": t} for r, planes in ((0, (0, 1, 2)), (1, (2, 1, 0)))
                for z in planes for t in range(4)]
    assert [f[0] for f in frames] == expected
    assert all(f[1] == f[0]["z"] - 1 for f in frames)
    assert len(_armed(sd)) == 1
    stats = sd._mdaArmOnceStats
    assert stats.received == 24 and stats.transitions == 5 and not stats.transition_errors


@_SKIP_ON_CI
@pytest.mark.slow
@pytest.mark.usefixtures("direct_mmcore_signals")
def test_mmcore_stock_engine_rearms_per_z_plane():
    """What arm-once replaces: one camera sequence per z-plane."""
    _sd, starts, _zs, frames = _run_mmcore(arm_once=False)
    assert len(starts) == 6 and len(frames) == 24


@pytest.mark.slow
@pytest.mark.skipif(not (MM_DIR / "MMConfig_demo.cfg").exists(),
                    reason="needs Micro-Manager 2.0 in C:\\Program Files")
def test_pycromanager_python_arm_once_writes_every_frame(tmp_path):
    """Runs in a subprocess: a headless pycromanager core stays bound to its process."""
    import subprocess
    import sys
    import textwrap

    script = textwrap.dedent(f"""
        import os, sys, json
        os.environ['QT_QPA_PLATFORM'] = 'offscreen'
        import glados_pycromanager
        from PyQt5.QtCore import Qt, QCoreApplication
        QCoreApplication.setAttribute(Qt.AA_ShareOpenGLContexts)
        from PyQt5.QtWidgets import QApplication
        app = QApplication([])
        from pycromanager import start_headless, Core
        mm = {str(MM_DIR)!r}
        start_headless(mm, os.path.join(mm, 'MMConfig_demo.cfg'), python_backend=True)
        import useq
        from glados_pycromanager.Core.mda_plan import build_plan
        from glados_pycromanager.GUI.sharedFunctions import Shared_data
        from glados_pycromanager.Core import microscopeInterfaceLayer as MIL
        from glados_pycromanager.GUI import napariGlados as ng
        sd = Shared_data()
        mil = MIL.MicroscopeInterfaceLayer(); mil.set_core(Core())
        sd.MILcore = mil
        starts = []
        real_start = mil.start_sequence_acquisition
        mil.start_sequence_acquisition = lambda *a: (starts.append(a), real_start(*a))[1]
        seq = useq.MDASequence(z_plan={{'range': 2, 'step': 1}},
                               time_plan={{'interval': 0, 'loops': 4}}, axis_order='zt')
        plan = build_plan(seq, ['r1', 'z', 't'], {{'r1': {{'count': 2}}}})
        sd._mdaMode = True   # the property would start a real worker
        sd._mdaArmOnce = True
        sd._mdaCancelRequested = False
        sd._mdaModeParams_useq = plan
        sd._mdaModeParams = plan
        sd.newestLayerName = ''
        sd.config.mda_config.vis_method = 'frameByFrame'
        h = ng.napariHandler.__new__(ng.napariHandler)
        h.shared_data = sd; h.acqstate = True; h.liveOrMda = 'mda'
        h._live_sequence_active = False; h.visualisation_queue = None
        h._frame_ring_thread = None; h._frame_ring_stop = None; h.frame_ring = None
        h._zarr_writer = None
        frames = []
        h.put_data_in_visualisation_and_analysis_queues = (
            lambda q, rt, img, md: frames.append({{str(k): v for k, v in md['Axes'].items()}}))
        stats = h._run_arm_once_mda({str(tmp_path)!r}, 'armonce')
        from ndstorage import Dataset
        d = Dataset(sd.mdaSavedPath)
        print('RESULT', json.dumps({{
            'starts': [list(a) for a in starts], 'received': stats.received,
            'transitions': stats.transitions, 'frames': frames,
            'axes': {{k: sorted(v) for k, v in d.axes.items()}},
            'n_saved': len(list(d.get_image_coordinates_list()))}}))
        sys.stdout.flush()
        os._exit(0)
    """)
    proc = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True,
                          timeout=240)
    lines = [line for line in proc.stdout.splitlines() if line.startswith("RESULT ")]
    assert lines, proc.stdout[-3000:] + proc.stderr[-3000:]
    import json
    result = json.loads(lines[-1][len("RESULT "):])
    assert result["starts"] == [[24, 0, True]]
    assert result["received"] == 24 and result["transitions"] == 5
    assert result["frames"][5] == {"r1": 0, "z": 1, "time": 1}
    assert result["axes"] == {"r1": [0, 1], "time": [0, 1, 2, 3], "z": [0, 1, 2]}
    assert result["n_saved"] == 24
