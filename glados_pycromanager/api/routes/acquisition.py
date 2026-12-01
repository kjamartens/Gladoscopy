"""Live mode and MDA routes."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Query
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
                             focus_device=body.focus_device, stop_live=body.stop_live)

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

    @r.get("/mda/last/frame", responses=IMAGE_RESPONSES)
    def last_frame(
        format: ImageFormat = "raw",
        time: int | None = None, z: int | None = None,
        channel: str | None = None, position: int | None = None,
        index: str | None = Query(None, description="Zarr data: comma-separated leading indices."),
        autoscale: bool = False,
    ):
        """One frame of the last acquisition, by axis values (NDTiff) or index (zarr)."""
        axes = {"time": time, "z": z, "channel": channel, "position": position}
        image, meta = ops.read_last_frame(ctx, axes=axes, index=parse_index(index))
        return image_response(image, format, metadata=meta, autoscale=autoscale)

    return r
