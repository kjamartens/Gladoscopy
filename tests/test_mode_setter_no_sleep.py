"""T-F10 part 2: no blind sleeps in the live/MDA mode setters.

**T-F10 part 2.** `on_liveMode_value_change` / `on_mdaMode_value_change` each did
`time.sleep(0.1)` before dispatching to `acqModeChanged`. The sleep blocked
whichever thread flipped the flag -- usually the GUI thread, from a button slot --
and it did not make anything more synchronous: `acqModeChanged` is called
synchronously either side of it, so the only effect was to delay the dispatch.
The audit of every caller found exactly one that depended on the delay,
`MMcontrols.setROI`, which changes the ROI immediately after stopping live mode;
it now waits on the core explicitly.
"""
from __future__ import annotations

import inspect
import os
import time

import pytest

pytest.importorskip("PyQt5.QtWidgets")


@pytest.fixture(scope="module")
def qapp():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt5.QtCore import QCoreApplication, Qt
    from PyQt5.QtWidgets import QApplication

    QCoreApplication.setAttribute(Qt.AA_ShareOpenGLContexts, True)
    return QApplication.instance() or QApplication([])


@pytest.fixture(scope="module")
def shared_mod(qapp):
    from glados_pycromanager.GUI import sharedFunctions

    return sharedFunctions


# --------------------------------------------------------- the sleeps are gone


@pytest.mark.parametrize(
    "method", ["on_liveMode_value_change", "on_mdaMode_value_change"]
)
def test_the_setter_no_longer_sleeps(shared_mod, method):
    source = inspect.getsource(getattr(shared_mod.Shared_data, method))
    body = "\n".join(
        line for line in source.splitlines() if not line.strip().startswith("#")
    )
    assert "time.sleep" not in body


@pytest.mark.parametrize(
    "method,handler",
    [
        ("on_liveMode_value_change", "_livemodeNapariHandler"),
        ("on_mdaMode_value_change", "_mdamodeNapariHandler"),
    ],
)
def test_the_dispatch_still_happens_and_is_immediate(shared_mod, method, handler):
    """The mode change must still reach acqModeChanged, synchronously."""
    calls = []

    obj = type("FakeShared", (), {})()
    obj._liveMode = obj._mdaMode = True
    setattr(
        obj,
        handler,
        type("H", (), {"acqModeChanged": lambda self, newSharedData=None: calls.append(newSharedData)})(),
    )

    started = time.monotonic()
    getattr(shared_mod.Shared_data, method)(obj)
    elapsed = time.monotonic() - started

    assert calls == [obj], "acqModeChanged must still be called, with self"
    assert elapsed < 0.05, "the caller waited %.3fs; the sleep should be gone" % elapsed


def test_a_hundred_toggles_cost_no_wall_clock(shared_mod):
    """0.1 s per flip was 20 s across a hundred toggles of a mode pair."""
    calls = []
    obj = type("FakeShared", (), {})()
    obj._liveMode = True
    obj._livemodeNapariHandler = type(
        "H", (), {"acqModeChanged": lambda self, newSharedData=None: calls.append(1)}
    )()

    started = time.monotonic()
    for _ in range(100):
        shared_mod.Shared_data.on_liveMode_value_change(obj)
    elapsed = time.monotonic() - started

    assert len(calls) == 100
    assert elapsed < 1.0, "100 dispatches took %.2fs" % elapsed


def test_the_unused_time_import_was_dropped(shared_mod):
    assert not hasattr(shared_mod, "time"), (
        "nothing in sharedFunctions uses `time` any more"
    )


# ------------------------------------------------- the one dependent caller


def test_set_roi_waits_on_the_core_instead_of_sleeping(qapp):
    """setROI changes the ROI right after stopping live mode.

    T-B4 split the two branches into their own methods -- `_setROI_hw` (queued
    on the hardware owner thread) and `_setROI_liveRestart` (its own short-lived
    thread, since it must wait for the acquisition worker) -- so the waits are
    asserted there. The contract is unchanged: one wait when live is off, two
    around the ROI change when it is on.
    """
    from glados_pycromanager.GUI.MMcontrols import MMConfigUI

    combined = (inspect.getsource(MMConfigUI.setROI)
                + inspect.getsource(MMConfigUI._setROI_hw)
                + inspect.getsource(MMConfigUI._setROI_liveRestart))
    assert "time.sleep(0.5)" not in combined, "the blind sleep is replaced by a wait"
    assert combined.count("wait_for_system()") == 3, (
        "the non-live branch waits once; the live branch waits after the stop "
        "and again after the ROI change"
    )


def test_set_roi_live_branch_orders_stop_wait_set_wait_start(qapp):
    """Ordering is the whole point: stop, settle, set, settle, restart."""
    from glados_pycromanager.GUI.MMcontrols import MMConfigUI

    live_branch = inspect.getsource(MMConfigUI._setROI_liveRestart)
    order = []
    for line in live_branch.splitlines():
        stripped = line.strip()
        if stripped.startswith("#") or stripped.startswith('"""') or "`" in stripped:
            continue
        if "liveMode = False" in stripped:
            order.append("stop")
        elif "waitForLiveModeWorkerStopped(self." in stripped or "wait_for_system()" in stripped:
            order.append("wait")
        elif "set_roi(" in stripped:
            order.append("set")
        elif "liveMode = True" in stripped:
            order.append("start")
    assert order == ["stop", "wait", "set", "wait", "start"]


def test_draw_roi_only_reads_and_needs_no_wait(qapp):
    """The other live-mode pause surrounded a pure query, so T-B4 dropped it.

    `get_sensor_size()` is a read. It used to be bracketed by a live-mode stop,
    a 0.2 s GUI-thread sleep and a restart; the owner thread serialises it
    against the live pull loop instead, so the query alone is enough.
    """
    from glados_pycromanager.GUI.MMcontrols import MMConfigUI

    source = inspect.getsource(MMConfigUI.drawROI)
    assert "get_sensor_size()" in source
    assert "set_roi(" not in source, (
        "if this ever writes to the core it needs the same explicit wait setROI got"
    )
    assert "time.sleep(0.2)" not in source, (
        "a read does not need a live-mode pause, let alone one that sleeps on "
        "the GUI thread"
    )


# ---------------------------------------------------- exposure live-restart


def test_exposure_field_wired_to_editing_finished(qapp):
    from glados_pycromanager.GUI.MMcontrols import MMConfigUI

    source = inspect.getsource(MMConfigUI.generalImagingLayout)
    assert "exposureTimeInputField.editingFinished.connect" in source
    assert "_onExposureFieldEditingFinished" in source


def test_exposure_editing_finished_does_nothing_extra_when_not_live(qapp):
    """The new value is already picked up lazily at the next snap/live-start;
    when live mode isn't running there is nothing to restart."""
    from unittest.mock import MagicMock, patch

    from glados_pycromanager.GUI.MMcontrols import MMConfigUI

    obj = MMConfigUI.__new__(MMConfigUI)
    obj.exposureTimeInputField = MagicMock()
    obj.exposureTimeInputField.text.return_value = "50"
    obj.storeAllControlValues = MagicMock()
    obj.shared_data = MagicMock()
    obj.shared_data.liveMode = False

    with patch("glados_pycromanager.GUI.MMcontrols.shared_data", obj.shared_data, create=True), \
         patch("threading.Thread") as thread_cls:
        obj._onExposureFieldEditingFinished()

    obj.storeAllControlValues.assert_called_once()
    thread_cls.assert_not_called()


def test_exposure_editing_finished_restarts_live_mode_when_live(qapp):
    """When live, a daemon thread must be spawned targeting
    _exposureChange_liveRestart with the parsed exposure -- patch
    threading.Thread itself rather than actually spawning one, so the test
    stays deterministic and leaves no background thread behind."""
    from unittest.mock import MagicMock, patch

    from glados_pycromanager.GUI.MMcontrols import MMConfigUI

    obj = MMConfigUI.__new__(MMConfigUI)
    obj.exposureTimeInputField = MagicMock()
    obj.exposureTimeInputField.text.return_value = "50"
    obj.storeAllControlValues = MagicMock()
    obj.shared_data = MagicMock()
    obj.shared_data.liveMode = True

    with patch("glados_pycromanager.GUI.MMcontrols.shared_data", obj.shared_data, create=True), \
         patch("threading.Thread") as thread_cls:
        obj._onExposureFieldEditingFinished()

    thread_cls.assert_called_once()
    _, kwargs = thread_cls.call_args
    assert kwargs["target"] == obj._exposureChange_liveRestart
    assert kwargs["args"] == (50.0,)
    assert kwargs["daemon"] is True
    thread_cls.return_value.start.assert_called_once()


def test_exposure_live_restart_waits_instead_of_sleeping(qapp):
    from glados_pycromanager.GUI.MMcontrols import MMConfigUI

    source = inspect.getsource(MMConfigUI._exposureChange_liveRestart)
    assert "time.sleep" not in source
    assert source.count("wait_for_system()") == 2, (
        "one wait after stopping live, one after the exposure change, before restart"
    )


def test_exposure_live_restart_orders_stop_wait_set_wait_start(qapp):
    """Mirrors setROI's live branch: stop, settle, set, settle, restart.

    The stop/wait/restart frame is `runWithLiveModePaused` (shared with the
    external API's exposure write); the field's restart runs set + settle inside it.
    """
    from glados_pycromanager.GUI import MMcontrols
    from glados_pycromanager.GUI.MMcontrols import MMConfigUI

    def ordered(source):
        order = []
        for line in source.splitlines():
            stripped = line.strip()
            if stripped.startswith("#") or stripped.startswith('"""') or "`" in stripped:
                continue
            if "liveMode = False" in stripped or "setLiveModeOnGuiThread(shared_data, False)" in stripped:
                order.append("stop")
            elif "waitForLiveModeWorkerStopped(" in stripped or "wait_for_system()" in stripped:
                order.append("wait")
            elif "set_exposure(" in stripped:
                order.append("set")
            elif "fn()" in stripped:
                order.append("fn")
            elif "liveMode = True" in stripped or "setLiveModeOnGuiThread(shared_data, True)" in stripped:
                order.append("start")
        return order

    assert ordered(inspect.getsource(MMcontrols.runWithLiveModePaused)) == ["stop", "wait", "fn", "start"]
    live_branch = inspect.getsource(MMConfigUI._exposureChange_liveRestart)
    assert ordered(live_branch) == ["set", "wait"]
    assert "runWithLiveModePaused(self.shared_data, _write" in live_branch
