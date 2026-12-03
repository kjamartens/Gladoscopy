"""Status and capabilities. Reads plain attributes only: never blocks, never hops threads."""
from __future__ import annotations

import os
import time

from glados_pycromanager.api import API_VERSION
from glados_pycromanager.api.serialize import jsonable

_STARTED = time.time()


def _backend(sd):
    mil = getattr(sd, "MILcore", None)
    if mil is None:
        return None
    try:
        return mil.get_microscope_interface().name
    except Exception:  # noqa: BLE001
        return None


def status(ctx) -> dict:
    sd = ctx.shared_data
    fc = getattr(sd, "nodzInstance", None)
    panel = getattr(sd, "rtAnalysisPanel", None)
    try:
        rt_running = list(getattr(panel, "_runs", {}) or {}) if panel is not None else []
    except Exception:  # noqa: BLE001
        rt_running = []
    positions = getattr(fc, "fullRunPositions", None) if fc is not None else None
    bus = ctx.bus
    return {
        "api_version": API_VERSION,
        "pid": os.getpid(),
        "uptime_s": round(time.time() - _STARTED, 1),
        "has_gui": ctx.has_gui,
        "backend": _backend(sd),
        "live": bool(getattr(sd, "liveMode", False)),
        "mda": bool(getattr(sd, "mdaMode", False)),
        "frames": sd.latest_frame.counter,
        "hardware": {
            "exposure_ms": getattr(sd, "hw_exposure_ms", None),
            "pixel_size_um": getattr(sd, "hw_pixel_size_um", None),
            "roi": jsonable(getattr(sd, "hw_roi", None)),
            "image_shape": jsonable(getattr(sd, "hw_image_shape", None)),
        },
        "recipe": None if fc is None else {
            "loaded": bool(getattr(fc, "nodes", None)),
            "full_run_ongoing": bool(getattr(fc, "fullRunOngoing", False)),
            "aborted": bool(getattr(fc, "_runAborted", False)),
            "position": getattr(fc, "fullRunCurrentPos", None),
            "positions": positions.get("nrPositions") if isinstance(positions, dict) else None,
        },
        "rt_running": rt_running,
        "events": {"last_seq": bus.last_seq if bus else 0,
                   "subscribers": bus.subscriber_count if bus else 0},
    }


CAPABILITIES = {
    "hardware": ["snap", "exposure", "stage.xy", "stage.z", "config_groups", "devices",
                 "properties", "roi", "pixel_size"],
    "acquisition": ["live", "mda.start", "mda.cancel", "mda.last", "mda.frame",
                    "mda.arm_once", "mda.alternate",
                    "mda.fiji_hyperstack"],
    "images": ["latest", "snap", "stream"],
    "recipes": ["load", "run", "stop", "state", "variables", "core_variables", "examples"],
    "rt": ["methods", "params", "activate", "deactivate", "result"],
    "napari": ["layers", "layer_data", "put_layer", "remove_layer", "dims"],
    "signals": ["send", "list", "exec"],
    "events": ["websocket", "long_poll"],
    "image_formats": ["raw", "npy", "png", "json"],
}


def capabilities(ctx, settings) -> dict:
    out = dict(CAPABILITIES)
    out["has_gui"] = ctx.has_gui
    out["exec_enabled"] = bool(getattr(settings, "allow_exec", False))
    out["needs_gui"] = ["live", "mda", "recipes", "rt", "napari"]
    return out
