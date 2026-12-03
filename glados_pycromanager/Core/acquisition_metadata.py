"""The MDA panel's "Store metadata" option.

One `AcquisitionMetadataRecorder` lives for one saved acquisition. It does two things:

* **Into the dataset**, where Glados controls what is written (PyMMCorePlus NDTiff,
  the pycromanager Python engine's ``image_process_fn`` path): `stamp` adds two
  nanosecond timestamps to the frame's own metadata dict before it is stored.
* **In the dataset folder**, always (next to the file for a single-file dataset such
  as an ``.ome.tiff``): `finish` writes ``<acquisition>_metadata.json``
  (the plan, the hardware state at the start, every device property) and
  ``<acquisition>_frames.csv`` (one row per frame). These exist on every backend and
  save format, including the ones whose writer Glados cannot add to (OME-Zarr / OME-TIFF
  through pymmcore-plus, the Java engine's NDTiff).

What the timestamps are, since it matters:

``received_time_ns``
    `time.perf_counter_ns()` since the recorder started, taken when Glados was handed
    the frame. Monotonic and nanosecond-resolved, but it is the *hand-over* time: in a
    hardware-triggered burst frames are handed over as they are popped from the circular
    buffer, which is not when they were exposed.
``wall_clock_ns``
    `time.time_ns()` at the same moment (Unix epoch).
``elapsed_time_ns``
    Time since the first frame of the acquisition, from Micro-Manager's
    ``TimeReceivedByCore`` tag (when the core took the frame from the camera; microsecond
    resolution). This is the one to use for frame-to-frame timing. Micro-Manager's own
    ``ElapsedTime-ms`` tag is *not* used for it: that clock restarts with every sequence
    acquisition, i.e. at every hardware burst (each z-step of a z/t plan). It is kept, as
    reported, in ``mm_elapsed_time_ms``, and is the fallback only when no frame carries a
    core time.

No Qt, no napari; the hardware snapshot is taken through the MIL handed to
`build_summary`.
"""
from __future__ import annotations

import csv
import datetime
import json
import logging
import os
import threading
import time

logger = logging.getLogger(__name__)

RECEIVED_KEY = "Glados_ReceivedTime_ns"
WALL_CLOCK_KEY = "Glados_WallClock_ns"

METADATA_SUFFIX = "_metadata.json"
FRAMES_SUFFIX = "_frames.csv"

#: frames.csv columns after ``frame`` and the axis columns.
VALUE_COLUMNS = ("received_time_ns", "wall_clock_ns", "elapsed_time_ns", "elapsed_time_ms",
                 "mm_elapsed_time_ms", "image_number", "time_received_by_core", "runner_time_ms", "exposure_ms",
                 "x_um", "y_um", "z_um", "hardware_triggered")

COLUMN_DESCRIPTIONS = {
    "frame": "Order in which Glados received the frames (0-based).",
    "received_time_ns": "Monotonic ns since the acquisition started, when Glados was handed "
                        "the frame (hand-over time, not the exposure instant).",
    "wall_clock_ns": "Unix-epoch ns at the same moment.",
    "elapsed_time_ns": "ns since the first frame of the acquisition, from the time the core "
                       "received each frame (TimeReceivedByCore). Runs across the whole "
                       "acquisition.",
    "elapsed_time_ms": "The same in ms.",
    "mm_elapsed_time_ms": "Micro-Manager's ElapsedTime-ms tag as reported. It restarts at "
                          "every hardware burst (sequence acquisition).",
    "image_number": "Micro-Manager's ImageNumber tag. It restarts at every hardware burst.",
    "time_received_by_core": "Micro-Manager's TimeReceivedByCore tag.",
    "runner_time_ms": "pymmcore-plus: ms since the run started when the frame was acquired.",
    "exposure_ms": "Exposure the frame was taken with.",
    "x_um": "Stage X (read back where the engine reports it, else the planned value).",
    "y_um": "Stage Y (same).",
    "z_um": "Focus position (same).",
    "hardware_triggered": "True for a frame of a hardware-sequenced burst.",
}

_ELAPSED_KEYS = ("ElapsedTime-ms",)
_IMAGE_NUMBER_KEYS = ("ImageNumber",)
_CORE_TIME_KEYS = ("TimeReceivedByCore",)
_EXPOSURE_KEYS = ("exposure_ms", "Exposure-ms", "Exposure")
_X_KEYS = ("XPositionUm", "XPosition_um", "XPosition_um_Intended")
_Y_KEYS = ("YPositionUm", "YPosition_um", "YPosition_um_Intended")
_Z_KEYS = ("ZPositionUm", "ZPosition_um", "ZPosition_um_Intended")


def sidecar_paths(dataset_path) -> tuple:
    """`(metadata.json, frames.csv)` of a dataset.

    Inside the dataset when it is a folder (NDTiff, OME-Zarr): ``run_1/run_1_metadata.json``.
    Next to it when it is a single file (``run.ome.tiff`` -> ``run_metadata.json``).
    Whether it is a folder is read off the disk, so call this once the dataset exists.
    """
    path = str(dataset_path).rstrip("/\\")
    base = path
    for extension in (".ome.zarr", ".ome.tiff", ".ome.tif", ".zarr", ".tiff", ".tif"):
        if path.lower().endswith(extension):
            base = path[:-len(extension)]
            break
    if os.path.isdir(path):
        base = os.path.join(path, os.path.basename(base))
    return base + METADATA_SUFFIX, base + FRAMES_SUFFIX


def _first(sources, keys):
    for source in sources:
        if not isinstance(source, dict):
            continue
        for key in keys:
            value = source.get(key)
            if value is not None and value != "":
                return value
    return None


def _number(value):
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return int(number) if number.is_integer() and abs(number) < 2 ** 62 else number


def extract_frame_values(metadata) -> dict:
    """The frames.csv values a frame's metadata dict holds, whichever engine made it."""
    metadata = metadata if isinstance(metadata, dict) else {}
    camera = metadata.get("camera_metadata")
    sources = (metadata, camera)
    out = {}
    out["mm_elapsed_time_ms"] = _number(_first(sources, _ELAPSED_KEYS))
    out["image_number"] = _number(_first(sources, _IMAGE_NUMBER_KEYS))
    out["time_received_by_core"] = _first(sources, _CORE_TIME_KEYS)
    out["runner_time_ms"] = _number(metadata.get("runner_time_ms"))
    out["exposure_ms"] = _number(_first(sources, _EXPOSURE_KEYS))
    position = metadata.get("position") if isinstance(metadata.get("position"), dict) else {}
    event = metadata.get("mda_event")
    out["x_um"] = _number(position.get("x", _first(sources, _X_KEYS)))
    out["y_um"] = _number(position.get("y", _first(sources, _Y_KEYS)))
    out["z_um"] = _number(position.get("z", _first(sources, _Z_KEYS)))
    for column, attribute in (("x_um", "x_pos"), ("y_um", "y_pos"), ("z_um", "z_pos")):
        if out[column] is None and event is not None:
            out[column] = _number(getattr(event, attribute, None))
    if "hardware_triggered" in metadata:
        out["hardware_triggered"] = bool(metadata["hardware_triggered"])
    return {k: v for k, v in out.items() if v is not None}


def _parse_verbose_state(text) -> dict:
    """MMCore's `Configuration::getVerbose` (``dev:prop=value<br>`` lines) as a dict."""
    out = {}
    body = str(text).replace("<html>", "").replace("</html>", "")
    for line in body.split("<br>"):
        device, sep, rest = line.strip().partition(":")
        prop, sep2, value = rest.partition("=")
        if sep and sep2:
            out.setdefault(device.strip(), {})[prop.strip()] = value.strip()
    return out


def device_property_snapshot(mil) -> dict:
    """`{device: {property: value}}` from the core's system-state cache; {} on failure.

    One call into the core. On the Java bridge the per-setting walk would be three
    round trips per property (~0.25 s each), so that backend parses the verbose dump.
    """
    try:
        return mil.get_system_state_cache()
    except Exception:  # noqa: BLE001 -- a snapshot is never worth failing an acquisition
        logger.warning("Could not snapshot the device properties for the metadata file",
                       exc_info=True)
        return {}


def build_summary(shared_data, *, plan=None, dataset_path=None) -> dict:
    """Everything known at the start of the acquisition (acquisition worker thread)."""
    from glados_pycromanager.Core.mda_plan import plan_event_count, plan_to_dict
    mil = getattr(shared_data, "MILcore", None)
    summary = {
        "format": "glados-acquisition-metadata",
        "format_version": 1,
        "glados_version": _glados_version(),
        "glados_commit": glados_commit(),
        "created": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "dataset_path": str(dataset_path) if dataset_path else None,
        "plan": plan_to_dict(plan) if plan is not None else None,
        "frames_expected": plan_event_count(plan) if plan is not None else None,
    }
    if getattr(shared_data, "_mdaArmOnce", False):
        # One camera sequence for the whole plan (Core/arm_once.py): frame i is event i.
        summary["arm_once"] = True
        try:
            from glados_pycromanager.Core.arm_once import ArmOnceSchedule
            from glados_pycromanager.Core.mda_plan import plan_events
            schedule = ArmOnceSchedule.from_events(plan_events(plan))
            summary["arm_once_blocks"] = [[b.start, b.end] for b in schedule.blocks]
        except Exception:  # noqa: BLE001 -- the summary must never fail the MDA
            pass
    save_loc = getattr(shared_data, "_mdaModeSaveLoc", None)
    if save_loc:
        summary["save_folder"], summary["save_name"] = (list(save_loc) + ["", ""])[:2]

    def read(key, fn):
        try:
            summary[key] = fn()
        except Exception:  # noqa: BLE001
            summary[key] = None

    if mil is not None:
        read("backend", lambda: str(mil.MI().name))
        read("exposure_ms", lambda: float(mil.get_exposure()))
        read("pixel_size_um", lambda: float(mil.get_pixel_size_um()))
        read("roi", lambda: [int(v) for v in mil.get_roi()])
        read("focus_device", lambda: str(mil.get_focus_device()))
        summary["device_properties"] = device_property_snapshot(mil)
    return summary


def _glados_version():
    try:
        from importlib.metadata import version
        return version("glados-pycromanager")
    except Exception:  # noqa: BLE001
        return None


def glados_commit(repo_root=None):
    """The git commit Glados runs from (full hash), or None when it is not a checkout.

    Read straight from ``.git`` (HEAD, then the ref file or ``packed-refs``): no `git`
    process, which would flash a console window under the console-less launcher.
    """
    try:
        root = repo_root or os.path.dirname(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__))))
        git_dir = os.path.join(root, ".git")
        if os.path.isfile(git_dir):  # a worktree: ".git" is a file pointing at the real one
            with open(git_dir, encoding="utf-8") as handle:
                git_dir = os.path.normpath(os.path.join(
                    root, handle.read().split("gitdir:", 1)[1].strip()))
        with open(os.path.join(git_dir, "HEAD"), encoding="utf-8") as handle:
            head = handle.read().strip()
        if not head.startswith("ref:"):
            return head or None  # detached HEAD
        ref = head.split(":", 1)[1].strip()
        common = git_dir
        common_file = os.path.join(git_dir, "commondir")
        if os.path.isfile(common_file):
            with open(common_file, encoding="utf-8") as handle:
                common = os.path.normpath(os.path.join(git_dir, handle.read().strip()))
        for folder in (git_dir, common):
            ref_file = os.path.join(folder, *ref.split("/"))
            if os.path.isfile(ref_file):
                with open(ref_file, encoding="utf-8") as handle:
                    return handle.read().strip() or None
        with open(os.path.join(common, "packed-refs"), encoding="utf-8") as handle:
            for line in handle:
                parts = line.split()
                if len(parts) == 2 and parts[1] == ref:
                    return parts[0]
    except Exception:  # noqa: BLE001 -- an installed wheel, an unreadable .git, ...
        pass
    return None


def json_safe(value):
    return json.loads(json.dumps(value, default=str))


class AcquisitionMetadataRecorder:
    """Per-frame metadata of one acquisition. `stamp` / `record` are called per frame from
    whichever thread delivers frames; `finish` once, from the acquisition worker."""

    def __init__(self, summary=None, dataset_path=None):
        self.summary = dict(summary or {})
        self.dataset_path = str(dataset_path) if dataset_path else None
        self._t0 = time.perf_counter_ns()
        self.summary["start_wall_clock_ns"] = time.time_ns()
        self._rows = []
        self._axis_names = []
        self._lock = threading.Lock()
        self._finished = False
        self.paths = None

    # ------------------------------------------------------------ per frame

    def now(self) -> tuple:
        return time.perf_counter_ns() - self._t0, time.time_ns()

    def stamp(self, metadata) -> tuple:
        """Add the two Glados timestamps to a frame's metadata dict; returns them."""
        received, wall = self.now()
        if isinstance(metadata, dict):
            metadata[RECEIVED_KEY] = received
            metadata[WALL_CLOCK_KEY] = wall
        return received, wall

    def record(self, axes, metadata=None, stamps=None) -> None:
        """One row of the frame table. `stamps` is `stamp`'s return value; taken now if None."""
        received, wall = stamps if stamps is not None else self.now()
        row = {"received_time_ns": received, "wall_clock_ns": wall}
        row.update(extract_frame_values(metadata))
        axes = dict(axes or {})
        with self._lock:
            if self._finished:
                return
            for name in axes:
                if name not in self._axis_names:
                    self._axis_names.append(name)
            row["frame"] = len(self._rows)
            row["_axes"] = axes
            self._rows.append(row)

    def _fill_elapsed_times(self):
        """Set every row's acquisition-wide ``elapsed_time_ns`` / ``_ms``; returns the tag
        they came from (None when the frames carry no usable time at all).

        From ``TimeReceivedByCore`` relative to the earliest frame. Micro-Manager's
        ``ElapsedTime-ms`` restarts at every sequence acquisition, so it is used only
        when no frame has a core time (then it is at least the engine's own clock).
        """
        core_times = [(row, _core_time_ns(row.get("time_received_by_core"))) for row in self._rows]
        core_times = [(row, value) for row, value in core_times if value is not None]
        if core_times:
            origin = min(value for _row, value in core_times)
            for row, value in core_times:
                row["elapsed_time_ns"] = value - origin
                row["elapsed_time_ms"] = (value - origin) / 1e6
            return "TimeReceivedByCore"
        found = False
        for row in self._rows:
            elapsed = row.get("mm_elapsed_time_ms")
            if elapsed is not None:
                row["elapsed_time_ms"] = elapsed
                row["elapsed_time_ns"] = int(round(float(elapsed) * 1e6))
                found = True
        return "ElapsedTime-ms" if found else None

    def _axes_in_loop_order(self) -> list:
        """The recorded axes, outermost loop first where the plan says so."""
        order = _plan_axis_order(self.summary)
        return [n for n in order if n in self._axis_names] +                [n for n in self._axis_names if n not in order]

    @property
    def n_frames(self) -> int:
        return len(self._rows)

    # --------------------------------------------------------------- finish

    def fill_from_dataset(self, dataset) -> int:
        """Complete rows from a finished NDTiff dataset's own frame metadata.

        For the engines that write the dataset themselves (Java, the Python engine's
        ``image_saved_fn`` path) the live callback has only the axes, so the engine's
        tags (``ElapsedTime-ms``, positions, ...) are read back here. Returns how many
        rows gained something.
        """
        filled = 0
        for row in self._rows:
            if "mm_elapsed_time_ms" in row:
                continue
            try:
                values = extract_frame_values(dataset.read_metadata(**row["_axes"]))
            except Exception:  # noqa: BLE001 -- a frame the dataset lacks keeps its live row
                continue
            if values:
                for key, value in values.items():
                    row.setdefault(key, value)
                filled += 1
        return filled

    def finish(self, dataset_path=None, *, success=True, cancelled=False, dataset=None):
        """Write the two side-car files. Idempotent; returns their paths, or None when
        there is nowhere to write (the acquisition was not saved)."""
        with self._lock:
            if self._finished:
                return self.paths
            self._finished = True
        path = dataset_path or self.dataset_path
        if not path:
            return None
        if dataset is not None:
            try:
                self.fill_from_dataset(dataset)
            except Exception:  # noqa: BLE001
                logger.warning("Could not read frame metadata back from the dataset",
                               exc_info=True)
        metadata_path, frames_path = sidecar_paths(path)
        elapsed_source = self._fill_elapsed_times()
        self._axis_names = self._axes_in_loop_order()
        columns = ["frame"] + list(self._axis_names) + list(VALUE_COLUMNS)
        summary = dict(self.summary)
        summary.update({
            "dataset_path": str(path),
            "frames_file": os.path.basename(frames_path),
            "frames_recorded": len(self._rows),
            "success": bool(success),
            "cancelled": bool(cancelled),
            "duration_ns": time.perf_counter_ns() - self._t0,
            "axes": list(self._axis_names),
            "elapsed_time_source": elapsed_source,
            "columns": {name: COLUMN_DESCRIPTIONS.get(name, "Acquisition axis.")
                        for name in columns},
        })
        try:
            os.makedirs(os.path.dirname(os.path.abspath(metadata_path)), exist_ok=True)
            with open(frames_path, "w", newline="", encoding="utf-8") as handle:
                writer = csv.writer(handle)
                writer.writerow(columns)
                for row in self._rows:
                    axes = row["_axes"]
                    writer.writerow([row["frame"]]
                                    + [axes.get(name, "") for name in self._axis_names]
                                    + [row.get(name, "") for name in VALUE_COLUMNS])
            text = json.dumps(json_safe(summary), indent=2)
            with open(metadata_path, "w", encoding="utf-8") as handle:
                handle.write(text)
        except OSError:
            logger.exception("Could not write the acquisition metadata files next to %s", path)
            return None
        self.paths = {"metadata": metadata_path, "frames": frames_path}
        logger.info("Acquisition metadata written: %s (%d frames)", metadata_path, len(self._rows))
        return self.paths


def _core_time_ns(text):
    """``TimeReceivedByCore`` ("2026-12-02 16:27:02.909384", local time) as integer ns on
    an arbitrary but common origin; None when it cannot be read."""
    if not text:
        return None
    try:
        delta = datetime.datetime.fromisoformat(str(text).strip()).replace(tzinfo=None) \
            - datetime.datetime(2000, 1, 1)
    except ValueError:
        return None
    return (delta.days * 86400 + delta.seconds) * 10**9 + delta.microseconds * 1000


def _plan_axis_order(summary) -> list:
    """The plan's loops as the data names them, outermost first ([] without a plan)."""
    from glados_pycromanager.Core.mda_plan import AXIS_NAMES
    plan = summary.get("plan") or {}
    return [AXIS_NAMES.get(token, token) for token in plan.get("loop_order") or []]


def read_sidecars(paths, frames=False) -> dict:
    """The side-car files back as one dict (the API's ``GET /mda/last/metadata``)."""
    with open(paths["metadata"], encoding="utf-8") as handle:
        out = {"summary": json.load(handle), "metadata_path": paths["metadata"],
               "frames_path": paths["frames"]}
    if frames:
        with open(paths["frames"], newline="", encoding="utf-8") as handle:
            reader = csv.reader(handle)
            out["columns"] = next(reader, [])
            out["rows"] = [[_cell(c) for c in row] for row in reader]
    return out


def _cell(text):
    if text == "":
        return None
    for cast in (int, float):
        try:
            return cast(text)
        except ValueError:
            pass
    return {"True": True, "False": False}.get(text, text)
