"""A repeat axis through the display store, the backfill and the engine's event stream.

The display path was already generic over the keys of each event's ``axes``; these
tests pin that for a plan with repeats, and the two places that were not generic: the
end-of-MDA backfill's NDTiff read, and pymmcore-plus fusing the passes of a timed
repeat into one hardware burst.
"""
from __future__ import annotations

import numpy as np
import pytest
import useq

from glados_pycromanager.Core.mda_plan import build_plan
from glados_pycromanager.GUI.napariGlados import (
    _backfill_missing_slices,
    _create_mda_zarr,
    _record_rendered_axes,
)
from glados_pycromanager.GUI.sharedFunctions import Shared_data


class _FakeDataset:
    def __init__(self):
        self.reads = []

    def read_image(self, **axes):
        self.reads.append(dict(axes))
        return np.full((4, 4), len(self.reads), dtype=np.uint16)


class _FakeAcq:
    def __init__(self, dataset):
        self._dataset = dataset


def _plan(repeats=2, z=2, t=3, interval_s=0.0):
    sequence = useq.MDASequence(axis_order="zt", time_plan={"interval": 0, "loops": t},
                                z_plan={"range": z - 1, "step": 1})
    return build_plan(sequence, ["r1", "z", "t"],
                      {"r1": {"count": repeats, "interval_s": interval_s}})


def test_backfill_reads_a_repeat_axis_from_ndtiff(tmp_appdata):
    shared = Shared_data()
    shared._mdaModeParams = _plan()
    array = _create_mda_zarr(shared, "MDA", [2, 3, 2], 4, 4, np.uint16)  # r1, time, z
    shared.allMDAslicesRendered = set()
    _record_rendered_axes(shared, {"r1": 0, "time": 0, "z": 0})
    dataset = _FakeDataset()
    shared._mdaModeAcqData = _FakeAcq(dataset)

    assert _backfill_missing_slices(shared, "MDA") == 11
    assert {"r1": 1, "time": 2, "z": 1} in dataset.reads
    assert all(set(read) == {"r1", "time", "z"} for read in dataset.reads)
    assert array[1, 2, 1, 0, 0] > 0 and array[0, 0, 0, 0, 0] == 0


def test_backfill_reads_from_a_real_ndtiff_dataset_with_a_repeat_axis(tmp_appdata, tmp_path):
    """ndstorage takes any axis name as a keyword: the read the backfill relies on."""
    ndstorage = pytest.importorskip("ndstorage")
    import contextlib
    import io

    dataset = ndstorage.NDTiffDataset(str(tmp_path / "acq"), summary_metadata={}, writable=True)
    plan = _plan(repeats=2, z=1, t=2)
    for n, event in enumerate(plan.to_pycromanager()):
        dataset.put_image(event["axes"], np.full((4, 4), n + 1, dtype=np.uint16), {"n": n})
    dataset.finish()
    with contextlib.redirect_stdout(io.StringIO()):
        reopened = ndstorage.NDTiffDataset(str(tmp_path / "acq"))
    try:
        assert set(reopened.axes) == {"r1", "time", "z"}
        shared = Shared_data()
        shared._mdaModeParams = plan
        array = _create_mda_zarr(shared, "MDA", [2, 2, 1], 4, 4, np.uint16)
        shared.allMDAslicesRendered = set()
        shared._mdaModeAcqData = _FakeAcq(reopened)
        assert _backfill_missing_slices(shared, "MDA") == 4
        assert int(array[1, 1, 0, 0, 0]) == 4 and int(array[0, 0, 0, 0, 0]) == 1
    finally:
        reopened.close()


# ------------------------------------------------------- engine event stream


@pytest.fixture(scope="module")
def demo_core():
    import os

    if os.environ.get("CI") == "true":
        pytest.skip("CMMCorePlus() hits a native access violation on the GitHub windows-latest runner")
    pymmcore_plus = pytest.importorskip("pymmcore_plus")
    core = pymmcore_plus.CMMCorePlus()
    core.loadSystemConfiguration()
    return core


def _chunk_sizes(core, events):
    from glados_pycromanager.GUI.GUI_napari import iter_events_split_at_start_times
    from pymmcore_plus.core._sequencing import SequencedEvent

    return [len(chunk.events) if isinstance(chunk, SequencedEvent) else 1
            for chunk in iter_events_split_at_start_times(core, events)]


def test_passes_of_a_timed_repeat_are_not_fused_into_one_burst(demo_core):
    """pymmcore-plus only keeps two events apart when their ``t`` index differs as well
    as their start time, so the passes of a timed repeat around a block without a time
    loop would become one hardware burst."""
    from pymmcore_plus.core._sequencing import iter_sequenced_events

    plan = _plan(repeats=3, z=1, t=1, interval_s=2.0)
    assert [e.min_start_time for e in plan.events()] == [0.0, 2.0, 4.0]
    stock = list(iter_sequenced_events(demo_core, plan.events()))
    assert len(stock) == 1, "pymmcore-plus alone fuses all three passes: the interval is lost"
    assert _chunk_sizes(demo_core, plan.events()) == [1, 1, 1]
    # With a time loop inside, each pass stays one burst of its own.
    assert _chunk_sizes(demo_core, _plan(repeats=3, z=1, t=4, interval_s=2.0).events()) == [4, 4, 4]


def test_untimed_events_are_combined_exactly_as_before(demo_core):
    from pymmcore_plus.core._sequencing import iter_sequenced_events

    plan = _plan(repeats=3, z=1, t=4)
    stock = [len(getattr(chunk, "events", [chunk]))
             for chunk in iter_sequenced_events(demo_core, plan.events())]
    assert _chunk_sizes(demo_core, plan.events()) == stock
    sequence = useq.MDASequence(time_plan={"interval": 0, "loops": 6})
    assert _chunk_sizes(demo_core, sequence) == [6]
