"""Hardware operations: snap, exposure, stages, config groups, device properties, ROI.

Every MIL call goes through `ctx.mil()` (the owner-thread proxy) or
`ctx.on_owner(fn)` when several calls must run as one job.
"""
from __future__ import annotations

import logging
import time

from glados_pycromanager.api.context import BadRequest, Busy, NotFound
from glados_pycromanager.api.events import publish

logger = logging.getLogger(__name__)


def _acquiring(ctx) -> str | None:
    sd = ctx.shared_data
    if getattr(sd, "mdaMode", False):
        return "an MDA is running"
    if getattr(sd, "liveMode", False):
        return "live mode is running"
    return None


def _num(value, what):
    try:
        return float(value)
    except (TypeError, ValueError):
        raise BadRequest(f"{what} must be a number, got {value!r}")


# --------------------------------------------------------------- exposure


def get_exposure(ctx) -> dict:
    # MIL's own cache, not the display mirror: the mirror is filled at core bind,
    # which can precede the config load (it read 0.0 on the demo config).
    return {"exposure_ms": float(ctx.mil().get_exposure())}


def set_exposure(ctx, exposure_ms) -> dict:
    """Set the camera exposure; while live, stop -> set -> restart live."""
    exposure_ms = _num(exposure_ms, "exposure_ms")
    if exposure_ms <= 0:
        raise BadRequest("exposure_ms must be positive")
    sd = ctx.shared_data
    mil = ctx.mil()

    def _write():
        mil.set_exposure(exposure_ms)
        mil.wait_for_system()

    if getattr(sd, "liveMode", False) and ctx.has_gui:
        from glados_pycromanager.GUI.MMcontrols import runWithLiveModePaused
        if not runWithLiveModePaused(sd, _write, f"API exposure change to {exposure_ms}"):
            raise Busy("live mode did not stop in time; exposure not changed")
    else:
        _write()
    return get_exposure(ctx)


# ------------------------------------------------------------------- snap


def snap(ctx, exposure_ms=None, show_in_napari: bool = True) -> dict:
    """Snap one image (blocks for the exposure). Refused while acquiring."""
    busy = _acquiring(ctx)
    if busy:
        raise Busy(f"cannot snap: {busy}")
    if exposure_ms is not None:
        exposure_ms = _num(exposure_ms, "exposure_ms")

    def _snap(mil):
        if exposure_ms is not None:
            mil.set_exposure(exposure_ms)
        mil.snap_image()
        return mil.get_image()

    image = ctx.on_owner(_snap, label="snap")
    sd = ctx.shared_data
    meta = {"source": "snap", "exposure_ms": getattr(sd, "hw_exposure_ms", None),
            "pixel_size_um": getattr(sd, "hw_pixel_size_um", None), "time": time.time()}
    counter = sd.latest_frame.put(image, meta, "snap")
    sd.__dict__["_api_last_snap"] = (image, meta, counter)
    if show_in_napari and ctx.has_gui:
        ctx.gui_post(_show_snap, sd, image)
    publish(sd, "snap", "done", counter=counter, shape=list(image.shape), dtype=str(image.dtype))
    return {"counter": counter, "shape": list(image.shape), "dtype": str(image.dtype),
            "metadata": meta}


def _show_snap(shared_data, image):
    """GUI thread: put the snap in the 'Snap' layer, as the Snap button does."""
    from glados_pycromanager.GUI.napariHelperFunctions import (
        checkIfLayerExistsOrCreate,
        moveLayerToTop,
    )
    viewer = shared_data.napariViewer
    if viewer is None:
        return
    layer = checkIfLayerExistsOrCreate(viewer, "Snap", shared_data_throughput=shared_data,
                                       required_size=(image.shape[0], image.shape[1]))
    layer.data = image
    moveLayerToTop(viewer, "Snap")


# ----------------------------------------------------------------- stages


def get_xy(ctx) -> dict:
    mil = ctx.mil()
    device = mil.get_xy_stage_device()
    if not device:
        return {"device": None, "x": None, "y": None}
    x, y = mil.get_xy_position(device)
    return {"device": device, "x": float(x), "y": float(y)}


def set_xy(ctx, x=None, y=None, relative: bool = False, wait: bool = True) -> dict:
    mil = ctx.mil()
    device = mil.get_xy_stage_device()
    if not device:
        raise NotFound("no XY stage is configured")
    if relative:
        mil.set_relative_xy_position((_num(x or 0, "x"), _num(y or 0, "y")))
    else:
        if x is None or y is None:
            cur = get_xy(ctx)
            x = cur["x"] if x is None else x
            y = cur["y"] if y is None else y
        mil.set_xy_position(device, _num(x, "x"), _num(y, "y"))
    if wait:
        mil.wait_for_system()
    result = get_xy(ctx)
    publish(ctx.shared_data, "stage", "xy_moved", **result)
    return result


def _z_device(mil, device):
    device = device or mil.get_focus_device()
    if not device:
        raise NotFound("no focus (Z) stage is configured")
    return device


def get_z(ctx, device=None) -> dict:
    mil = ctx.mil()
    device = device or mil.get_focus_device()
    if not device:
        return {"device": None, "z": None}
    return {"device": device, "z": float(mil.get_position(device))}


def set_z(ctx, z, relative: bool = False, device=None, wait: bool = True) -> dict:
    mil = ctx.mil()
    device = _z_device(mil, device)
    if relative:
        mil.set_relative_position(device, _num(z, "z"))
    else:
        mil.set_position(device, _num(z, "z"))
    if wait:
        mil.wait_for_system()
    result = get_z(ctx, device)
    publish(ctx.shared_data, "stage", "z_moved", **result)
    return result


def list_stages(ctx) -> dict:
    """Every stage device, by type."""
    mil = ctx.mil()
    out = {"xy": [], "z": [], "focus": mil.get_focus_device(), "xy_default": mil.get_xy_stage_device()}
    for dev in mil.get_loaded_devices():
        try:
            kind = int(mil.get_device_type(dev))
        except Exception:  # noqa: BLE001
            continue
        # MMCore DeviceType: StageDevice = 5, XYStageDevice = 6
        if kind == 5:
            out["z"].append(str(dev))
        elif kind == 6:
            out["xy"].append(str(dev))
    return out


# ---------------------------------------------------------- config groups


def list_config_groups(ctx) -> list[dict]:
    def _collect(mil):
        groups = []
        for group in mil.get_available_config_groups():
            group = str(group)
            try:
                presets = [str(p) for p in mil.get_available_configs(group)]
            except Exception:  # noqa: BLE001
                presets = []
            try:
                current = str(mil.get_current_config(group))
            except Exception:  # noqa: BLE001
                current = None
            groups.append({"group": group, "presets": presets, "current": current})
        return groups

    return ctx.on_owner(_collect, label="config_groups")


def get_config_group(ctx, group: str) -> dict:
    for entry in list_config_groups(ctx):
        if entry["group"] == group:
            return entry
    raise NotFound(f"no config group {group!r}")


def set_config_group(ctx, group: str, preset: str, wait: bool = True) -> dict:
    entry = get_config_group(ctx, group)
    if preset not in entry["presets"]:
        raise BadRequest(f"group {group!r} has no preset {preset!r}; it has {entry['presets']}")
    mil = ctx.mil()
    mil.set_config(group, preset)
    if wait:
        mil.wait_for_system()
    result = get_config_group(ctx, group)
    publish(ctx.shared_data, "config", "changed", group=group, preset=result["current"])
    return result


# -------------------------------------------------------- device properties


def list_devices(ctx) -> list[dict]:
    def _collect(mil):
        out = []
        for dev in mil.get_loaded_devices():
            try:
                kind = int(mil.get_device_type(dev))
            except Exception:  # noqa: BLE001
                kind = None
            out.append({"device": str(dev), "type": kind})
        return out

    return ctx.on_owner(_collect, label="devices")


def _describe_property(mil, device, prop) -> dict:
    """Same shape as `device_property_browser.collect_device_properties` entries."""
    entry = {"device": device, "name": prop, "value": str(mil.get_property(device, prop)),
             "read_only": bool(mil.is_property_read_only(device, prop))}
    if mil.has_property_limits(device, prop):
        entry.update(kind="range", min=float(mil.get_property_lower_limit(device, prop)),
                     max=float(mil.get_property_upper_limit(device, prop)))
    else:
        entry.update(kind="enum",
                     options=[str(o) for o in mil.get_allowed_property_values(device, prop)])
    return entry


def list_properties(ctx, device: str) -> list[dict]:
    def _collect(mil):
        if device not in [str(d) for d in mil.get_loaded_devices()]:
            raise NotFound(f"no device {device!r}")
        out = []
        for prop in mil.get_device_property_names(device):
            try:
                out.append(_describe_property(mil, device, str(prop)))
            except (RuntimeError, OSError, ValueError) as exc:
                logger.warning("Could not read property %s.%s: %s", device, prop, exc)
        return out

    return ctx.on_owner(_collect, label="properties")


def get_property(ctx, device: str, prop: str) -> dict:
    mil = ctx.mil()
    try:
        value = mil.get_property(device, prop)
    except Exception as exc:  # noqa: BLE001
        raise NotFound(f"{device}.{prop}: {exc}")
    return {"device": device, "property": prop, "value": str(value)}


def set_property(ctx, device: str, prop: str, value, wait: bool = True) -> dict:
    mil = ctx.mil()
    if mil.is_property_read_only(device, prop):
        raise BadRequest(f"{device}.{prop} is read-only")
    mil.set_property(device, prop, value)
    if wait:
        mil.wait_for_system()
    result = get_property(ctx, device, prop)
    publish(ctx.shared_data, "property", "changed", **result)
    return result


# -------------------------------------------------------------------- ROI


def get_roi(ctx) -> dict:
    x, y, w, h = (int(v) for v in ctx.mil().get_roi())
    return {"x": x, "y": y, "width": w, "height": h}


def _roi_change(ctx, fn, label):
    sd = ctx.shared_data
    if getattr(sd, "mdaMode", False):
        raise Busy("cannot change the ROI while an MDA is running")
    if getattr(sd, "liveMode", False) and ctx.has_gui:
        from glados_pycromanager.GUI.MMcontrols import runWithLiveModePaused
        if not runWithLiveModePaused(sd, fn, label):
            raise Busy("live mode did not stop in time; ROI not changed")
    else:
        fn()
    result = get_roi(ctx)
    publish(sd, "roi", "changed", **result)
    return result


def set_roi(ctx, x, y, width, height) -> dict:
    mil = ctx.mil()
    roi = tuple(int(v) for v in (x, y, width, height))

    def _write():
        mil.set_roi(roi)
        mil.wait_for_system()

    return _roi_change(ctx, _write, "API ROI change")


def clear_roi(ctx) -> dict:
    mil = ctx.mil()

    def _write():
        mil.clear_roi()
        mil.wait_for_system()

    return _roi_change(ctx, _write, "API ROI reset")


def get_pixel_size(ctx) -> dict:
    mirrored = getattr(ctx.shared_data, "hw_pixel_size_um", None)
    value = mirrored if mirrored is not None else ctx.mil().get_pixel_size_um()
    return {"pixel_size_um": float(value)}
