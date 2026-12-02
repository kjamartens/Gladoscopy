"""Stopping a pycromanager-backend MDA is a cancel, never a crash or a hang.

Three ways a Stop click used to go wrong on the pycromanager backends:

- the engine raised "Expected images did not arrive in circular buffer" when the
  camera sequence stopped before it saw the abort; the worker re-raised that, and
  napari re-raised it on the GUI thread, where PyQt5 aborts the process;
- a Stop before `acq.acquire()` made `acquire()` raise
  `AcqAlreadyCompleteException`;
- `abort()` clears the Acquisition's event queue, sentinel included, so an early
  Stop left the worker in `await_completion()` forever.
"""
from __future__ import annotations

import subprocess
import sys
import textwrap
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from glados_pycromanager.Core import microscopeInterfaceLayer as MIL
from glados_pycromanager.Core.MDAGlados import cancel_mda, start_mda
from glados_pycromanager.GUI.napariGlados import napariHandler


class _FakeAcquisition:
    """Context manager standing in for `pycromanager.Acquisition`."""

    def __init__(self, log, acquire_error=None, **kwargs):
        self.log = log
        self.kwargs = kwargs
        self.acquire_error = acquire_error
        self.log.append('init')

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.log.append('exit')
        return False

    def acquire(self, events):
        self.log.append(('acquire', events))
        if self.acquire_error is not None:
            raise self.acquire_error


class _Shared(SimpleNamespace):
    """Records when the lazily converted plan is read."""

    def __init__(self, log, cancel=False):
        super().__init__(_mdaCancelRequested=cancel, _mdaModeAcqData=None)
        self._log = log

    @property
    def _mdaModeParams(self):
        self._log.append('events')
        return ['e0', 'e1']


def _run(shared, acquire_error=None):
    factory = lambda **kw: _FakeAcquisition(shared._log, acquire_error, **kw)  # noqa: E731
    handler = SimpleNamespace(shared_data=shared,
                              _begin_metadata_recording=lambda saving, path=None: None)
    return napariHandler._run_pycromanager_mda(handler, factory, {'directory': None})


def test_runs_the_plan_and_publishes_the_acquisition():
    log = []
    shared = _Shared(log)
    acq = _run(shared)
    # The plan is materialised before the Acquisition exists: converting a big
    # plan takes long enough for an early Stop to land in between.
    assert log == ['events', 'init', ('acquire', ['e0', 'e1']), 'exit']
    assert shared._mdaModeAcqData is acq


def test_a_cancel_before_acquire_skips_it():
    log = []
    acq = _run(_Shared(log, cancel=True))
    assert ('acquire', ['e0', 'e1']) not in log
    assert log[-1] == 'exit' and acq is not None


def test_engine_error_after_a_cancel_ends_as_a_cancel():
    log = []
    shared = _Shared(log, cancel=True)
    shared._mdaCancelRequested = False
    err = RuntimeError('Expected images did not arrive in circular buffer')

    class _CancelThenFail(_FakeAcquisition):
        def acquire(self, events):
            shared._mdaCancelRequested = True   # Stop clicked mid-acquisition
            raise err

    handler = SimpleNamespace(shared_data=shared,
                              _begin_metadata_recording=lambda saving, path=None: None)
    acq = napariHandler._run_pycromanager_mda(
        handler, lambda **kw: _CancelThenFail(log, **kw), {})
    assert isinstance(acq, _CancelThenFail)


def test_engine_error_without_a_cancel_is_a_real_failure():
    with pytest.raises(RuntimeError, match='circular buffer'):
        _run(_Shared([]), acquire_error=RuntimeError('Expected images did not arrive in circular buffer'))


def _pycromanager_shared(acq):
    mil = MagicMock()
    mil.MI.return_value = MIL.MicroscopeInstance.PYCROMANAGER_PYTHON
    return SimpleNamespace(mdaMode=True, MILcore=mil, _mdaModeAcqData=acq,
                           _mdaCancelRequested=False)


def test_cancel_aborts_and_re_sends_the_finish_sentinel():
    acq = MagicMock()
    shared = _pycromanager_shared(acq)

    assert cancel_mda(shared) is True

    assert shared._mdaCancelRequested is True
    assert [c[0] for c in acq.method_calls] == ['abort', 'mark_finished']
    shared.MILcore.stop_sequence_acquisition.assert_not_called()


def test_cancel_before_the_acquisition_exists_only_flags_it():
    shared = _pycromanager_shared(None)
    assert cancel_mda(shared) is True
    assert shared._mdaCancelRequested is True


def test_cancel_without_an_mda_does_nothing():
    shared = _pycromanager_shared(MagicMock())
    shared.mdaMode = False
    assert cancel_mda(shared) is False
    assert shared._mdaCancelRequested is False


def test_start_mda_forgets_the_previous_cancel_and_acquisition():
    shared = SimpleNamespace(_mdaCancelRequested=True, _mdaModeAcqData=object(), mdaMode=False)
    start_mda(shared, ['e'], None, ['', ''], layer_name=None)
    assert shared._mdaCancelRequested is False
    assert shared._mdaModeAcqData is None
    assert shared.mdaMode is True


# --- the process must survive a worker that raises ---------------------------

_WORKER_RAISES = textwrap.dedent("""
    import os, sys
    os.environ['QT_QPA_PLATFORM'] = 'offscreen'
    import glados_pycromanager
    from qtpy.QtWidgets import QApplication
    from qtpy.QtCore import QTimer
    app = QApplication([])
    if sys.argv[1] == 'hook':
        from glados_pycromanager.observability.exception_hook import install_exception_hooks
        install_exception_hooks()
    from napari.qt import thread_worker

    @thread_worker
    def boom():
        raise RuntimeError('worker failed')

    worker = boom()
    worker.start()
    QTimer.singleShot(1500, lambda: (print('STILL ALIVE', flush=True), app.quit()))
    app.exec_()
""")


@pytest.mark.slow
@pytest.mark.parametrize('hook', ['hook', 'nohook'])
def test_a_raising_thread_worker_kills_the_app_unless_the_hook_is_installed(hook):
    # napari re-raises a worker's exception on the GUI thread; with Python's
    # default excepthook PyQt5 then aborts the process. GUI_napari.main()
    # installs the hook for exactly this reason. The 'nohook' case pins that
    # PyQt5 behaviour, so a future PyQt that stops aborting is noticed.
    proc = subprocess.run([sys.executable, '-c', _WORKER_RAISES, hook],
                          capture_output=True, text=True, timeout=120)
    if hook == 'hook':
        assert proc.returncode == 0, proc.stderr[-2000:]
        assert 'STILL ALIVE' in proc.stdout
    else:
        assert proc.returncode != 0
        assert 'STILL ALIVE' not in proc.stdout
