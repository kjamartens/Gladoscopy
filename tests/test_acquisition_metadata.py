"""The MDA "Store metadata" recorder (`Core/acquisition_metadata.py`).

One recorder per saved acquisition: it stamps each frame's metadata dict with two ns
timestamps, keeps one table row per frame, and writes `<acq>_metadata.json` and
`<acq>_frames.csv` into the dataset folder.
"""
from __future__ import annotations

import csv
import json
from types import SimpleNamespace

import pytest

from glados_pycromanager.Core.acquisition_metadata import (
    RECEIVED_KEY,
    WALL_CLOCK_KEY,
    AcquisitionMetadataRecorder,
    _parse_verbose_state,
    build_summary,
    extract_frame_values,
    read_sidecars,
    sidecar_paths,
)


def _rows(path):
    with open(path, newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


@pytest.mark.parametrize("dataset, is_folder, expected", [
    ("run_1", True, "run_1/run_1"),
    ("run.ome.zarr", True, "run.ome.zarr/run"),
    ("run.ome.tiff", False, "run"),
])
def test_sidecars_go_into_a_dataset_folder_and_next_to_a_dataset_file(
        tmp_path, dataset, is_folder, expected):
    target = tmp_path / dataset
    if is_folder:
        target.mkdir()
    else:
        target.write_bytes(b"")
    metadata, frames = sidecar_paths(str(target))
    base = str(tmp_path / expected).replace("\\", "/")
    assert metadata.replace("\\", "/") == base + "_metadata.json"
    assert frames.replace("\\", "/") == base + "_frames.csv"


def test_the_summary_names_the_commit(tmp_path):
    from glados_pycromanager.Core.acquisition_metadata import glados_commit

    git = tmp_path / ".git"
    (git / "refs" / "heads").mkdir(parents=True)
    (git / "HEAD").write_text("ref: refs/heads/main\n")
    (git / "refs" / "heads" / "main").write_text("a" * 40 + "\n")
    assert glados_commit(str(tmp_path)) == "a" * 40
    (git / "refs" / "heads" / "main").unlink()
    (git / "packed-refs").write_text("# pack-refs\n" + "b" * 40 + " refs/heads/main\n")
    assert glados_commit(str(tmp_path)) == "b" * 40
    (git / "HEAD").write_text("c" * 40 + "\n")
    assert glados_commit(str(tmp_path)) == "c" * 40, "detached HEAD"
    assert glados_commit(str(tmp_path / "nowhere")) is None
    summary = build_summary(SimpleNamespace(MILcore=None))
    assert "glados_commit" in summary and "glados_version" in summary


def test_stamp_adds_ns_times_to_the_frame_metadata():
    recorder = AcquisitionMetadataRecorder()
    first, second = {}, {}
    a = recorder.stamp(first)
    b = recorder.stamp(second)
    assert first[RECEIVED_KEY] == a[0] and first[WALL_CLOCK_KEY] == a[1]
    assert isinstance(a[0], int) and 0 <= a[0] <= b[0], "monotonic, since the recorder started"
    assert a[1] > 1_600_000_000 * 10**9, "wall clock: ns since the epoch"


def test_frame_values_come_from_whichever_engine_wrote_the_tags():
    values = extract_frame_values({"ElapsedTime-ms": "12.5", "ImageNumber": "7",
                                   "Exposure-ms": 20, "ZPositionUm": 3.0})
    assert values["mm_elapsed_time_ms"] == 12.5
    assert "elapsed_time_ns" not in values, "acquisition-wide: computed over all frames at the end"
    assert values["image_number"] == 7
    assert extract_frame_values(None) == {}
    assert extract_frame_values({"unrelated": 1}) == {}


def test_finish_writes_one_row_per_frame_with_every_axis(tmp_path):
    dataset = tmp_path / "run_1"
    dataset.mkdir()
    recorder = AcquisitionMetadataRecorder({"plan": {"loop_order": ["r1", "t"]}}, str(dataset))
    for r in range(2):
        for t in range(3):
            metadata = {"ElapsedTime-ms": 10.0 * t}
            recorder.record({"r1": r, "time": t}, metadata, recorder.stamp(metadata))
    paths = recorder.finish(success=True)

    rows = _rows(paths["frames"])
    assert len(rows) == 6
    assert list(rows[0])[:3] == ["frame", "r1", "time"]
    assert [row["frame"] for row in rows] == [str(n) for n in range(6)]
    assert rows[-1]["r1"] == "1" and rows[-1]["time"] == "2"
    assert rows[1]["elapsed_time_ns"] == "10000000", "no core times: the engine's own clock"
    assert json.load(open(paths["metadata"], encoding="utf-8"))["elapsed_time_source"] == "ElapsedTime-ms"
    received = [int(row["received_time_ns"]) for row in rows]
    assert received == sorted(received)

    summary = json.load(open(paths["metadata"], encoding="utf-8"))
    assert summary["frames_recorded"] == 6 and summary["success"] is True
    assert summary["axes"] == ["r1", "time"]
    assert summary["plan"] == {"loop_order": ["r1", "t"]}
    assert set(summary["columns"]) == set(rows[0])
    assert summary["frames_file"] == "run_1_frames.csv"
    assert sorted(p.name for p in dataset.iterdir()) == ["run_1_frames.csv", "run_1_metadata.json"]


def test_elapsed_time_runs_across_bursts(tmp_path):
    """Micro-Manager's ElapsedTime-ms restarts at every hardware burst (each z-step of a
    z/t plan); the elapsed column must not."""
    recorder = AcquisitionMetadataRecorder({}, str(tmp_path / "run"))
    core = ["2026-12-02 16:27:02.909384", "2026-12-02 16:27:02.919399",   # burst 1
            "2026-12-02 16:27:03.110232", "2026-12-02 16:27:03.120255"]   # burst 2
    burst_clock = [28, 38, 31, 41]
    for n in range(4):
        recorder.record({"z": n // 2, "time": n % 2},
                        {"ElapsedTime-ms": burst_clock[n], "TimeReceivedByCore": core[n]})
    paths = recorder.finish()
    rows = _rows(paths["frames"])
    elapsed = [int(row["elapsed_time_ns"]) for row in rows]
    assert elapsed == [0, 10_015_000, 200_848_000, 210_871_000]
    assert [float(row["elapsed_time_ms"]) for row in rows] == [0.0, 10.015, 200.848, 210.871]
    assert [float(row["mm_elapsed_time_ms"]) for row in rows] == [28, 38, 31, 41], "the raw tag"
    summary = json.load(open(paths["metadata"], encoding="utf-8"))
    assert summary["elapsed_time_source"] == "TimeReceivedByCore"


def test_finish_is_idempotent_and_ignores_late_frames(tmp_path):
    recorder = AcquisitionMetadataRecorder({}, str(tmp_path / "run"))
    recorder.record({"time": 0})
    paths = recorder.finish(success=True)
    recorder.record({"time": 1})
    assert recorder.finish(success=False) == paths
    assert len(_rows(paths["frames"])) == 1
    assert json.load(open(paths["metadata"], encoding="utf-8"))["success"] is True


def test_nothing_is_written_without_a_dataset_path(tmp_path):
    recorder = AcquisitionMetadataRecorder({})
    recorder.record({"time": 0})
    assert recorder.finish() is None
    assert list(tmp_path.iterdir()) == []


def test_engine_written_tags_are_read_back_from_the_dataset(tmp_path):
    """Java / the Python engine's saved path: the live callback only knows the axes."""
    class Dataset:
        def read_metadata(self, **axes):
            if axes["time"] == 2:
                raise KeyError(axes)
            return {"ElapsedTime-ms": 5.0 * axes["time"], "ZPositionUm": 1.5}

    recorder = AcquisitionMetadataRecorder({}, str(tmp_path / "run"))
    for t in range(3):
        recorder.record({"time": t})
    paths = recorder.finish(success=True, dataset=Dataset())
    rows = _rows(paths["frames"])
    assert float(rows[1]["mm_elapsed_time_ms"]) == 5.0 and float(rows[1]["z_um"]) == 1.5
    assert rows[2]["mm_elapsed_time_ms"] == "", "a frame the dataset lacks keeps its live row"
    assert rows[2]["received_time_ns"] != ""


def test_read_sidecars(tmp_path):
    recorder = AcquisitionMetadataRecorder({"backend": "test"}, str(tmp_path / "run"))
    recorder.record({"time": 0})
    paths = recorder.finish()
    assert "rows" not in read_sidecars(paths)
    full = read_sidecars(paths, frames=True)
    assert full["summary"]["backend"] == "test"
    assert full["columns"][:2] == ["frame", "time"] and len(full["rows"]) == 1
    row = dict(zip(full["columns"], full["rows"][0]))
    assert row["frame"] == 0 and isinstance(row["received_time_ns"], int)


def test_verbose_state_parser_reads_the_java_dump():
    text = "<html>Camera:Binning=1<br>Camera:Exposure=10.0<br>Z:Position=1.5<br></html>"
    state = _parse_verbose_state(text)
    assert state["Camera"] == {"Binning": "1", "Exposure": "10.0"}
    assert state["Z"] == {"Position": "1.5"}


def test_summary_survives_a_backend_that_answers_nothing():
    class DeadMil:
        def __getattr__(self, name):
            def fail(*args, **kwargs):
                raise RuntimeError("no hardware")
            return fail

    summary = build_summary(SimpleNamespace(MILcore=DeadMil()), dataset_path="C:/x/run")
    assert summary["dataset_path"] == "C:/x/run"
    json.dumps(summary)


def test_summary_holds_the_plan_and_the_device_properties(fake_mil):
    import useq

    from glados_pycromanager.Core.mda_plan import build_plan

    fake_mil.populate_demo_state()
    fake_mil.get_system_state_cache = lambda: {"Camera": {"Binning": "1"}}
    plan = build_plan(useq.MDASequence(time_plan={"interval": 0, "loops": 2}), ["r1", "t"], {"r1": 3})
    summary = build_summary(SimpleNamespace(MILcore=fake_mil), plan=plan)
    assert summary["plan"]["loop_order"][0] == "r1"
    assert summary["plan"]["repeats"] == {"r1": {"count": 3, "interval_s": 0.0}}
    assert summary["device_properties"] == {"Camera": {"Binning": "1"}}
    json.dumps(summary)
