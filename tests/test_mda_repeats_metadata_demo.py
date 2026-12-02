"""End to end on pymmcore-plus' demo camera: a plan with a repeat loop, saved as NDTiff
with "Store metadata" on, through the helpers the acquisition worker uses.

Pins what the two features promise together: the repeat is an axis of the saved data,
every frame carries the Glados ns timestamps, the dataset summary holds the plan and
the device properties, and the two metadata files in the dataset folder hold one row per
frame (and do not stop the NDTiff reader opening it).
"""
from __future__ import annotations

import contextlib
import csv
import io
import json
import os
from types import SimpleNamespace

import numpy as np
import pytest
import useq

from glados_pycromanager.Core.acquisition_metadata import (
    RECEIVED_KEY,
    WALL_CLOCK_KEY,
    AcquisitionMetadataRecorder,
    build_summary,
)
from glados_pycromanager.Core.mda_plan import build_plan, plan_events
from glados_pycromanager.GUI.napariGlados import (
    MMCORE_NDTIFF_FORMAT,
    finish_ndtiff_store,
    mmcore_output_path,
    ndtiff_coordinates,
    open_ndtiff_store,
    submit_ndtiff_frame,
)

_SKIP_ON_CI = pytest.mark.skipif(
    os.environ.get("CI") == "true",
    reason="CMMCorePlus() hits a native access violation on the GitHub windows-latest runner",
)


@_SKIP_ON_CI
@pytest.mark.slow
@pytest.mark.usefixtures("direct_mmcore_signals")
def test_a_repeated_volume_is_saved_with_its_axis_and_metadata(tmp_path):
    from pymmcore_plus import CMMCorePlus

    from glados_pycromanager.Core.microscopeInterfaceLayer import MicroscopeInterfaceLayer
    from glados_pycromanager.GUI.GUI_napari import register_resilient_mmcore_mda_engine

    core = CMMCorePlus()
    core.loadSystemConfiguration()
    core.setExposure(1)
    mil = MicroscopeInterfaceLayer()
    mil.set_core(core)
    config = SimpleNamespace(mda_config=SimpleNamespace(
        mmcore_save_format=MMCORE_NDTIFF_FORMAT, mmcore_wait_for_z_settle="True"))
    shared = SimpleNamespace(MILcore=mil, config=config, mdaMode=False, api_events=None)
    register_resilient_mmcore_mda_engine(core, shared)

    sequence = useq.MDASequence(axis_order="zt", time_plan={"interval": 0, "loops": 4},
                                z_plan={"range": 2, "step": 1})
    plan = build_plan(sequence, ["r1", "z", "t"], {"r1": 3})
    assert plan.n_events == 36

    h, w = core.getImageHeight(), core.getImageWidth()
    path = mmcore_output_path(shared, str(tmp_path), "demo")
    recorder = AcquisitionMetadataRecorder(
        build_summary(shared, plan=plan, dataset_path=path), path)
    dataset, writer = open_ndtiff_store(path, w * h * core.getBytesPerPixel(),
                                        summary_metadata=recorder.summary)

    def on_frame(image, event, metadata):
        recorder.record(ndtiff_coordinates(event), metadata, recorder.stamp(metadata))
        submit_ndtiff_frame(writer, image, event, metadata)

    core.mda.events.frameReady.connect(on_frame)
    core.run_mda(plan_events(plan)).join()
    core.mda.events.frameReady.disconnect(on_frame)
    finish_ndtiff_store(dataset, writer)
    paths = recorder.finish(path, success=True)

    assert writer.stats()["written"] == 36 and writer.stats()["dropped"] == 0

    with contextlib.redirect_stdout(io.StringIO()):
        from ndstorage import NDTiffDataset
        reader = NDTiffDataset(str(path))
    try:
        assert reader.as_array(axes=["r1", "z", "time"]).shape == (3, 3, 4, h, w)
        assert np.asarray(reader.read_image(r1=2, z=2, time=3)).any()
        frame_metadata = reader.read_metadata(r1=2, z=2, time=3)
        assert isinstance(frame_metadata[RECEIVED_KEY], int) and frame_metadata[WALL_CLOCK_KEY] > 0
        first = reader.read_metadata(r1=0, z=0, time=0)
        assert first[RECEIVED_KEY] < frame_metadata[RECEIVED_KEY]
        summary = reader.summary_metadata
        assert summary["plan"]["loop_order"] == ["r1", "z", "t"]
        assert summary["plan"]["repeats"] == {"r1": {"count": 3, "interval_s": 0.0}}
        assert "Exposure" in summary["device_properties"]["Camera"]
    finally:
        reader.close()

    with open(paths["frames"], newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == 36
    assert {(r["r1"], r["z"], r["time"]) for r in rows} == {
        (str(a), str(b), str(c)) for a in range(3) for b in range(3) for c in range(4)}
    received = [int(r["received_time_ns"]) for r in rows]
    assert received == sorted(received) and received[-1] > received[0]
    # Elapsed time runs across the nine bursts; Micro-Manager's own tag restarts in each.
    elapsed = [int(r["elapsed_time_ns"]) for r in rows]
    assert elapsed[0] == 0 and elapsed == sorted(elapsed) and elapsed[-1] > elapsed[4] > 0
    side = json.load(open(paths["metadata"], encoding="utf-8"))
    assert side["frames_recorded"] == side["frames_expected"] == 36
    assert side["backend"] == "MMCORE_PLUS" and side["device_properties"]["Camera"]
    assert os.path.basename(paths["metadata"]) == os.path.basename(str(path)) + "_metadata.json"
    assert os.path.dirname(paths["metadata"]) == str(path), "inside the dataset folder"
    assert side["glados_commit"] is None or len(side["glados_commit"]) == 40
