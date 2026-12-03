"""Live mode and MDA routes."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, Field

from glados_pycromanager.api.ops import acquisition as ops
from glados_pycromanager.api.routes._common import (
    IMAGE_RESPONSES,
    ImageFormat,
    image_response,
    parse_index,
)


class LiveBody(BaseModel):
    on: bool
    wait: bool = Field(True, description="Wait for the first frame (on) / worker teardown (off).")
    timeout: float = Field(15.0, gt=0, le=120)


class SaveBody(BaseModel):
    folder: str = ""
    name: str = ""


class RepeatBody(BaseModel):
    count: int = Field(..., ge=1, description="How many times the loops inside it run.")
    interval_s: float = Field(0.0, ge=0, description="Start pass k no earlier than k x this "
                              "after pass 0. Only one loop of a plan may be timed.")


class MdaBody(BaseModel):
    sequence: dict[str, Any] = Field(
        ..., description="A useq-schema MDASequence, e.g. {\"time_plan\": {\"interval\": 0, "
                         "\"loops\": 5}, \"z_plan\": {\"range\": 4, \"step\": 1}, "
                         "\"axis_order\": \"tpcz\"}. See https://pymmcore-plus.github.io/useq-schema/")
    save: SaveBody | None = Field(None, description="Where to save; omit to not save.")
    layer_name: str | None = Field("MDA", description="napari layer to show it in; null for none.")
    exposure_ms: float | None = Field(None, gt=0)
    focus_device: str | None = Field(None, description="Z stage the z-plan moves.")
    stop_live: bool = Field(True, description="Stop live mode first if it runs (else 409).")
    repeats: dict[str, RepeatBody] | None = Field(
        None, description="Repeat loops by key, e.g. {\"r1\": {\"count\": 10}}. Each repeats "
                          "the loops inside it; the key becomes an axis of the data.")
    loop_order: list[str] | None = Field(
        None, description="All loops, outermost first: the sequence's axis letters and the "
                          "repeat keys, e.g. [\"r2\", \"p\", \"r1\", \"z\", \"t\"]. Overrides the "
                          "sequence's axis_order. Repeats left out go outermost.")
    alternate: list[str] | str | None = Field(
        None, description="Loops that snake: their values run in reverse on every other "
                          "pass of the loops around them, e.g. [\"z\"] with loop_order "
                          "[\"r1\", \"z\", \"t\"] goes bottom-top, top-bottom, ... with no "
                          "move at a turnaround. Indices still name the position (z stays "
                          "the plane), and the event count is unchanged. Each entry must be "
                          "a loop of the plan (else 400). A single name may be given as a string.")
    store_metadata: bool = Field(
        True, description="For a saved run: per-frame metadata into the dataset where "
                          "possible, plus <name>_metadata.json and <name>_frames.csv in its folder.")
    arm_once: bool = Field(
        False, description="Externally triggered camera: arm it once for the whole plan "
                           "(one camera sequence of every frame) and change Z / XY / channel "
                           "between trigger blocks while it stays armed. Wait for `mda.armed` "
                           "before triggering. Plans with a time or repeat interval, mixed "
                           "exposures or autofocus are refused (400).")
    trigger_timeout_s: float | None = Field(
        None, gt=0, description="arm_once only: seconds without a frame after which the run "
                                "ends with what it has (default: the arm_once_trigger_timeout_s "
                                "setting, 60).")


def router(ctx, settings):
    r = APIRouter(tags=["acquisition"])

    @r.get("/live")
    def get_live():
        return ops.get_live(ctx)

    @r.put("/live")
    def set_live(body: LiveBody):
        """Start or stop live mode (exactly as the Live button)."""
        return ops.set_live(ctx, body.on, body.wait, body.timeout)

    @r.post("/mda")
    def start_mda(body: MdaBody):
        """Start an MDA. Returns at once; wait for the `mda.finished` event (or poll `GET /mda`)."""
        save = body.save or SaveBody()
        return ops.start_mda(ctx, body.sequence, save_folder=save.folder, save_name=save.name,
                             layer_name=body.layer_name, exposure_ms=body.exposure_ms,
                             focus_device=body.focus_device, stop_live=body.stop_live,
                             loop_order=body.loop_order,
                             repeats={k: v.model_dump() for k, v in (body.repeats or {}).items()},
                             store_metadata=body.store_metadata,
                             arm_once=body.arm_once, trigger_timeout_s=body.trigger_timeout_s,
                             alternate=body.alternate)

    @r.get("/mda")
    def mda_state():
        """Whether an MDA runs, and progress of the last API-started one."""
        return ops.mda_state(ctx)

    @r.delete("/mda")
    def cancel_mda():
        """Cancel the running MDA (any backend). `mda.finished` then has cancelled=true."""
        return ops.cancel_mda(ctx)

    @r.get("/mda/last")
    def last():
        """Where the last acquisition is, and its axes (NDTiff) or shape (zarr)."""
        return ops.describe_last(ctx)

    @r.get("/mda/last/metadata")
    def last_metadata(frames: bool = Query(False, description="Include the per-frame table.")):
        """Metadata stored with the last saved acquisition: summary and, with `frames`, one
        row per frame (axes, ns timestamps, camera tags)."""
        return ops.last_metadata(ctx, frames=frames)

    @r.get("/mda/last/frame", responses=IMAGE_RESPONSES)
    def last_frame(
        request: Request,
        format: ImageFormat = "raw",
        time: int | None = None, z: int | None = None,
        channel: str | None = None, position: int | None = None,
        index: str | None = Query(None, description="Zarr data: comma-separated leading indices."),
        autoscale: bool = False,
    ):
        """One frame of the last acquisition, by axis values (NDTiff) or index (zarr).

        Any other query parameter is taken as an axis value too, which is how the repeat
        axes of a plan with repeats are addressed: ``?r1=2&z=0&time=5``."""
        axes = {"time": time, "z": z, "channel": channel, "position": position}
        for key, value in request.query_params.items():
            if key not in axes and key not in ("format", "index", "autoscale"):
                axes[key] = value
        image, meta = ops.read_last_frame(ctx, axes=axes, index=parse_index(index))
        return image_response(image, format, metadata=meta, autoscale=autoscale)

    return r
