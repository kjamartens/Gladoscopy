"""Hardware routes: snap, exposure, stages, config groups, device properties, ROI."""
from __future__ import annotations

from fastapi import APIRouter
from pydantic import BaseModel, Field

from glados_pycromanager.api.ops import hardware as ops


class SnapBody(BaseModel):
    exposure_ms: float | None = Field(None, description="Set this exposure first.")
    show_in_napari: bool = Field(True, description="Also show it in the 'Snap' layer.")


class ExposureBody(BaseModel):
    exposure_ms: float = Field(..., gt=0)


class XYBody(BaseModel):
    x: float | None = None
    y: float | None = None
    relative: bool = False
    wait: bool = Field(True, description="Wait for the stage to settle.")


class ZBody(BaseModel):
    z: float
    relative: bool = False
    device: str | None = Field(None, description="Default: the current focus device.")
    wait: bool = True


class PresetBody(BaseModel):
    preset: str
    wait: bool = True


class PropertyBody(BaseModel):
    value: str | float | int | bool
    wait: bool = True


class RoiBody(BaseModel):
    x: int
    y: int
    width: int = Field(..., gt=0)
    height: int = Field(..., gt=0)


def router(ctx, settings):
    r = APIRouter(tags=["hardware"])

    @r.post("/snap")
    def snap(body: SnapBody | None = None):
        """Snap one image. Fetch its pixels with `GET /images/snap` (or `/images/latest`).
        Refused (409) while live mode or an MDA runs."""
        body = body or SnapBody()
        return ops.snap(ctx, body.exposure_ms, body.show_in_napari)

    @r.get("/exposure")
    def get_exposure():
        return ops.get_exposure(ctx)

    @r.put("/exposure")
    def set_exposure(body: ExposureBody):
        """Set the exposure; while live, live is stopped, changed and restarted."""
        return ops.set_exposure(ctx, body.exposure_ms)

    @r.get("/stages")
    def stages():
        """XY and Z stage devices, and which are the defaults."""
        return ops.list_stages(ctx)

    @r.get("/stage/xy")
    def get_xy():
        return ops.get_xy(ctx)

    @r.put("/stage/xy")
    def set_xy(body: XYBody):
        """Move the XY stage (absolute, or by (x, y) with relative=true). Units: µm."""
        return ops.set_xy(ctx, body.x, body.y, body.relative, body.wait)

    @r.get("/stage/z")
    def get_z(device: str | None = None):
        return ops.get_z(ctx, device)

    @r.put("/stage/z")
    def set_z(body: ZBody):
        """Move a Z stage (absolute, or by z with relative=true). Units: µm."""
        return ops.set_z(ctx, body.z, body.relative, body.device, body.wait)

    @r.get("/config-groups")
    def config_groups():
        """Every config group with its presets and current preset."""
        return ops.list_config_groups(ctx)

    @r.get("/config-groups/{group}")
    def config_group(group: str):
        return ops.get_config_group(ctx, group)

    @r.put("/config-groups/{group}")
    def set_config_group(group: str, body: PresetBody):
        return ops.set_config_group(ctx, group, body.preset, body.wait)

    @r.get("/devices")
    def devices():
        return ops.list_devices(ctx)

    @r.get("/devices/{device}/properties")
    def properties(device: str):
        """Every property of a device: value, read-only, and range or allowed values."""
        return ops.list_properties(ctx, device)

    @r.get("/devices/{device}/properties/{prop}")
    def get_property(device: str, prop: str):
        return ops.get_property(ctx, device, prop)

    @r.put("/devices/{device}/properties/{prop}")
    def set_property(device: str, prop: str, body: PropertyBody):
        return ops.set_property(ctx, device, prop, body.value, body.wait)

    @r.get("/roi")
    def get_roi():
        return ops.get_roi(ctx)

    @r.put("/roi")
    def set_roi(body: RoiBody):
        """Set the camera ROI (pixels). Live mode is paused around it; refused during an MDA."""
        return ops.set_roi(ctx, body.x, body.y, body.width, body.height)

    @r.delete("/roi")
    def clear_roi():
        """Reset the ROI to the full sensor."""
        return ops.clear_roi(ctx)

    @r.get("/pixel-size")
    def pixel_size():
        return ops.get_pixel_size(ctx)

    return r
