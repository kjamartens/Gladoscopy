"""`snapshot_received`: a node sees every analysed frame's snapshot in the main process.

The visualisation runs slower than the analysis and drops payloads, so `visualise()`
only sees some frames. pSMLM_live's SR render accumulates across frames and needs all
of them; AnalysisClass hands each snapshot to the node before that drop gate.
"""
import inspect
import logging
from types import SimpleNamespace

from glados_pycromanager.GUI import AnalysisClass
from glados_pycromanager.GUI.AnalysisClass import (
    AnalysisProcess_customFunction,
    AnalysisThread_customFunction,
    _notifySnapshotReceived,
)


class Node:
    def __init__(self):
        self.seen = []

    def snapshot_received(self, state, metadata):
        self.seen.append((dict(state), metadata))


def test_the_hook_gets_state_and_metadata():
    node = Node()
    _notifySnapshotReceived(node, {'a': 1}, {'Axes': {'time': 3}})
    assert node.seen == [({'a': 1}, {'Axes': {'time': 3}})]


def test_nodes_without_the_hook_and_missing_snapshots_are_ignored():
    _notifySnapshotReceived(object(), {'a': 1}, {})
    node = Node()
    _notifySnapshotReceived(node, None, {})
    assert node.seen == []


def test_a_failing_hook_is_logged_once_and_never_raises(caplog):
    class Bad:
        def snapshot_received(self, state, metadata):
            raise RuntimeError('boom')

    bad = Bad()
    with caplog.at_level(logging.ERROR):
        for _ in range(3):
            _notifySnapshotReceived(bad, {}, {})
    assert sum('snapshot_received' in r.getMessage() for r in caplog.records) == 1


def test_both_analysis_paths_call_it_before_the_visualisation_queue():
    proxy = inspect.getsource(AnalysisProcess_customFunction._run_loop)
    assert proxy.index('_notifySnapshotReceived') < proxy.index('visualisation_queue.append')
    inproc = inspect.getsource(AnalysisThread_customFunction.runAnalysisThisImage)
    assert inproc.index('_notifySnapshotReceived') < inproc.index('visualisation_queue.append')


def test_the_in_process_path_calls_it_even_when_the_frame_is_not_visualised(monkeypatch):
    node = Node()
    node.value = 0

    def fake_run(obj, *args, **kwargs):
        obj.value += 1

    monkeypatch.setattr(AnalysisClass.utils, 'realTimeAnalysis_run', fake_run)
    thread = AnalysisThread_customFunction.__new__(AnalysisThread_customFunction)
    thread.RT_analysis_object = node
    thread.nodzInfo = None
    thread.analysisInfo = {'__realTimeVisualisation__': True}
    thread._snapshot_attrs = ('value',)
    thread._replay_session = None
    # A full visualisation queue: the frame is dropped from display.
    thread.visualisationObject = SimpleNamespace(visualisation_queue=['busy'],
                                                 new_image=lambda: None)
    for t in range(3):
        thread.runAnalysisThisImage(thread.analysisInfo, None, {'Axes': {'time': t}})
    assert [state['value'] for state, _ in node.seen] == [1, 2, 3]
    assert thread.visualisationObject.visualisation_queue == ['busy']
