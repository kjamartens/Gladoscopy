"""Live mode and multi-dimensional acquisitions (MDA).

Mode flips happen on the GUI thread (as the Live button does); everything that
waits for them waits here, on the API worker.
"""
from __future__ import annotations

import itertools
import logging
import time

from glados_pycromanager.api.context import BadRequest, Busy, NotFound, Unavailable

logger = logging.getLogger(__name__)

#: How long `set_live` waits for the first frame / the worker to stop.
LIVE_CONFIRM_TIMEOUT_S = 15.0

_acquisition_ids = itertools.count(1)


# --------------------------------------------------------------------- live


def _set_live_flag(shared_data, on):
    shared_data.liveMode = bool(on)


def _live_worker_stopped(shared_data, timeout):
    handler = getattr(shared_data, "_livemodeNapariHandler", None)
    event = getattr(handler, "_worker_stopped_event", None)
    return True if event is None else event.wait(timeout)


def set_live(ctx, on: bool, wait: bool = True, timeout: float = LIVE_CONFIRM_TIMEOUT_S) -> dict:
    """Start or stop live mode.

    With `wait`, starting returns once the first live frame arrived and stopping
    once the live worker has torn down (or after `timeout`, with
    ``confirmed: false``).
    """
    ctx.require_gui("live mode")
    sd = ctx.shared_data
    on = bool(on)
    if on and getattr(sd, "mdaMode", False):
        raise Busy("an MDA is running")
    if bool(getattr(sd, "liveMode", False)) == on:
        return {"live": on, "changed": False, "confirmed": True}
    before = sd.latest_frame.counter
    ctx.gui_post(_set_live_flag, sd, on)
    confirmed = None
    if wait:
        if on:
            _img, _meta, counter, _t, _src = sd.latest_frame.wait_newer(before, timeout)
            confirmed = counter > before
        else:
            deadline = time.monotonic() + timeout
            while getattr(sd, "liveMode", False) and time.monotonic() < deadline:
                time.sleep(0.02)
            confirmed = _live_worker_stopped(sd, max(0.0, deadline - time.monotonic()))
    return {"live": bool(getattr(sd, "liveMode", False)), "changed": True, "confirmed": confirmed}


def get_live(ctx) -> dict:
    sd = ctx.shared_data
    return {"live": bool(getattr(sd, "liveMode", False)),
            "frames": sd.latest_frame.counter}


# ---------------------------------------------------------------------- MDA


def _api_mda_done(success):
    """The claimed `mda_acq_done_signal` listener of an API-started MDA.

    Claiming one is what drops the previous claimer (an MDA panel's or a recipe
    node's `MDA_acq_finished`), which would otherwise treat this acquisition as
    its own. The ``mda.finished`` event comes from the always-connected API hook.
    """
    logger.info("API-started MDA finished (success=%s)", success)


def parse_sequence(sequence):
    """A `useq.MDASequence` from a dict, a JSON string or an MDASequence."""
    import useq
    if isinstance(sequence, useq.MDASequence):
        return sequence
    try:
        if isinstance(sequence, (str, bytes)):
            return useq.MDASequence.model_validate_json(sequence)
        return useq.MDASequence.model_validate(sequence or {})
    except Exception as exc:  # noqa: BLE001 -- pydantic ValidationError and friends
        raise BadRequest(f"invalid MDA sequence: {exc}")


def parse_plan(sequence, loop_order=None, repeats=None, alternate=None):
    """The plan to acquire: the sequence itself, or an `MDAPlan` when `repeats` or
    `alternate` are given (`Core/mda_plan.py`). `loop_order` lists the loops outermost
    first, mixing the sequence's axis letters with repeat keys:
    ``["r2", "p", "r1", "z", "t"]``. `alternate` lists the loops that snake (reverse
    direction on every other pass of the loops around them): ``["z"]``."""
    from glados_pycromanager.Core.mda_plan import build_plan
    seq = parse_sequence(sequence)
    try:
        return build_plan(seq, loop_order, repeats, alternate)
    except (ValueError, TypeError) as exc:
        raise BadRequest(f"invalid MDA plan: {exc}")


def _plan_problems(shared_data, plan, saving, arm_once=False):
    from glados_pycromanager.Core.mda_plan import plan_problems
    pycro, save_format = False, None
    try:
        import glados_pycromanager.Core.microscopeInterfaceLayer as MIL
        pycro = shared_data.MILcore.MI() != MIL.MicroscopeInstance.MMCORE_PLUS
    except Exception:  # noqa: BLE001 -- no backend bound (tests)
        pass
    if saving and not pycro:
        save_format = getattr(getattr(getattr(shared_data, "config", None), "mda_config", None),
                              "mmcore_save_format", None)
    problems = plan_problems(plan, pycromanager_backend=pycro, save_format=save_format)
    if arm_once:
        from glados_pycromanager.Core.arm_once import arm_once_problems
        problems = problems + arm_once_problems(plan)
    return problems


def start_mda(ctx, sequence, *, save_folder: str = "", save_name: str = "",
              layer_name: str | None = "MDA", exposure_ms=None, focus_device=None,
              stop_live: bool = True, loop_order=None, repeats=None,
              store_metadata: bool = True, arm_once: bool = False,
              trigger_timeout_s=None, alternate=None) -> dict:
    """Start an MDA from a useq-schema sequence. Returns at once; completion is
    the ``mda.finished`` event (``GET /mda`` reports progress meanwhile).

    `repeats` / `loop_order` add counted repeat loops and `alternate` snaking loops
    (see `parse_plan`);
    `store_metadata` writes the per-frame metadata side-car files of a saved run.
    `arm_once` acquires the plan as one camera sequence for an externally triggered
    camera (`Core/arm_once.py`); `trigger_timeout_s` is how long it waits per trigger.
    """
    ctx.require_gui("an MDA")
    sd = ctx.shared_data
    seq = parse_plan(sequence, loop_order, repeats, alternate)
    problems = _plan_problems(sd, seq, bool(save_folder), arm_once=bool(arm_once))
    if problems:
        raise BadRequest("this MDA plan cannot be acquired: " + " ".join(problems))
    if getattr(sd, "mdaMode", False):
        raise Busy("an MDA is already running")
    if getattr(sd, "liveMode", False):
        if not stop_live:
            raise Busy("live mode is running (pass stop_live=true to stop it first)")
        set_live(ctx, False, wait=True)
    if save_folder and not save_name:
        save_name = "glados_api"
    mil = ctx.mil()
    if exposure_ms is not None:
        mil.set_exposure(float(exposure_ms))
    if focus_device:
        mil.set_focus_device(focus_device)
    if exposure_ms is not None or focus_device:
        mil.wait_for_system()

    from glados_pycromanager.Core.MDAGlados import start_mda as _start
    acquisition_id = next(_acquisition_ids)
    sd.__dict__["_api_mda_info"] = {
        "id": acquisition_id, "started": time.time(), "layer_name": layer_name,
        "save_folder": save_folder, "save_name": save_name,
        "events": _count_events(seq), "frames_at_start": sd.latest_frame.counter,
        "store_metadata": bool(store_metadata), "arm_once": bool(arm_once),
    }
    ctx.gui_call(_start, sd, seq, seq, [save_folder or "", save_name or ""], layer_name,
                 done_slot=_api_mda_done, acquisition_id=acquisition_id,
                 store_metadata=bool(store_metadata), arm_once=bool(arm_once),
                 trigger_timeout_s=trigger_timeout_s)
    from glados_pycromanager.Core.mda_plan import is_plan, plan_to_dict
    plan = plan_to_dict(seq)
    out = {"acquisition_id": acquisition_id, "events": sd._api_mda_info["events"],
           "sequence": plan["sequence"], "loop_order": plan["loop_order"],
           "repeats": plan["repeats"], "alternate": plan.get("alternate", []),
           "arm_once": bool(arm_once)}
    if is_plan(seq):
        out["sizes"] = seq.sizes()
    return out


def _count_events(seq):
    from glados_pycromanager.Core.mda_plan import plan_event_count
    return plan_event_count(seq)


def cancel_mda(ctx) -> dict:
    from glados_pycromanager.Core.MDAGlados import cancel_mda as _cancel
    return {"cancelled": bool(_cancel(ctx.shared_data))}


def mda_state(ctx) -> dict:
    sd = ctx.shared_data
    info = dict(sd.__dict__.get("_api_mda_info") or {})
    if info.get("frames_at_start") is not None and getattr(sd, "mdaMode", False):
        info["frames_received"] = sd.latest_frame.counter - info["frames_at_start"]
    return {"running": bool(getattr(sd, "mdaMode", False)),
            "cancel_requested": bool(getattr(sd, "_mdaCancelRequested", False)),
            "last": info or None,
            "layer_name": getattr(sd, "newestLayerName", None)}


# ------------------------------------------------------ finished acquisition


def _finished_data(shared_data):
    current = getattr(shared_data, "mdaCurrentDataset", None)
    if current is not None:
        return "ndtiff", current
    layer = getattr(shared_data, "newestLayerName", "")
    data = (getattr(shared_data, "mdaZarrData", None) or {}).get(layer)
    if data is not None:
        return "zarr", data
    return None, None


def last_acquisition_path(shared_data):
    saved = getattr(shared_data, "mdaSavedPath", None)
    if saved:
        return str(saved)
    kind, data = _finished_data(shared_data)
    root = getattr(getattr(data, "store", None), "root", None)
    if root is not None:
        return str(root)
    path = getattr(data, "path", None) if kind == "ndtiff" else None
    if path:
        return str(path)
    loc = getattr(shared_data, "_mdaModeSaveLoc", None)
    return "/".join(p for p in loc if p) if loc and any(loc) else None


def _axis_values(values):
    """An NDTiff axis' values as a JSON-able list.

    `NDTiffDataset.axes` maps each axis to a `sortedcontainers.SortedSet`, which is
    neither a `set` nor a `list`: passing it through made ``GET /mda/last`` a 500
    for every saved acquisition (the default on MMCORE_PLUS is NDTiff).
    """
    if isinstance(values, (str, bytes)) or not hasattr(values, "__iter__"):
        return values
    items = list(values)
    try:
        return sorted(items)
    except TypeError:  # mixed types
        return sorted(items, key=str)


def describe_last(ctx) -> dict:
    sd = ctx.shared_data
    kind, data = _finished_data(sd)
    out = {"kind": kind, "path": last_acquisition_path(sd),
           "running": bool(getattr(sd, "mdaMode", False))}
    paths = getattr(sd, "mdaMetadataPaths", None) or {}
    out["metadata_path"] = paths.get("metadata")
    out["frames_path"] = paths.get("frames")
    if kind == "ndtiff":
        try:
            out["axes"] = {str(k): _axis_values(v) for k, v in dict(data.axes).items()}
        except Exception:  # noqa: BLE001
            out["axes"] = None
        try:
            out["image_shape"] = [int(data.image_height), int(data.image_width)]
        except Exception:  # noqa: BLE001
            pass
    elif kind == "zarr":
        out["shape"] = list(data.shape)
        out["dtype"] = str(data.dtype)
    return out


def read_last_frame(ctx, axes: dict | None = None, index=None):
    """One frame of the last acquisition: by axis values (NDTiff) or by index (zarr)."""
    sd = ctx.shared_data
    kind, data = _finished_data(sd)
    if kind is None:
        raise NotFound("no acquisition data available")
    if kind == "ndtiff":
        axes = {k: v for k, v in (axes or {}).items() if v is not None}
        try:
            known = dict(data.axes)
        except Exception:  # noqa: BLE001
            known = {}
        for k, v in list(axes.items()):
            if k not in known:
                axes.pop(k)  # the dataset has no such axis (e.g. no channels)
            elif isinstance(v, str) and v.lstrip("-").isdigit() \
                    and any(isinstance(x, int) for x in known[k]):
                axes[k] = int(v)
        try:
            image = data.read_image(**axes)
        except Exception as exc:  # noqa: BLE001
            raise NotFound(f"no image at {axes}: {exc}")
        if image is None:
            raise NotFound(f"no image at {axes}")
        try:
            meta = data.read_metadata(**axes)
        except Exception:  # noqa: BLE001
            meta = {"axes": axes}
        return image, meta
    # zarr: leading acquisition dims, then (h, w)
    lead = len(data.shape) - 2
    idx = [int(i) for i in (index or [])]
    if len(idx) > lead:
        raise BadRequest(f"index has {len(idx)} entries; the array has {lead} leading dims "
                         f"(shape {list(data.shape)})")
    idx += [0] * (lead - len(idx))
    try:
        image = data[tuple(idx)]
    except Exception as exc:  # noqa: BLE001
        raise NotFound(f"no frame at index {idx}: {exc}")
    return image, {"index": idx, "shape": list(data.shape)}


def last_metadata(ctx, frames: bool = False) -> dict:
    """The "Store metadata" side-car files of the last saved acquisition: the summary
    (plan, hardware state, every device property) and, with `frames`, the frame table."""
    paths = getattr(ctx.shared_data, "mdaMetadataPaths", None)
    if not paths:
        raise NotFound("the last acquisition stored no metadata (it was not saved, "
                       "store_metadata was off, or it is still running)")
    from glados_pycromanager.Core.acquisition_metadata import read_sidecars
    try:
        return read_sidecars(paths, frames=bool(frames))
    except OSError as exc:
        raise NotFound(f"the metadata files are gone: {exc}")


def require_backend(ctx):
    if getattr(ctx.shared_data, "MILcore", None) is None:
        raise Unavailable("no microscope backend is bound")
