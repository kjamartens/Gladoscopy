"""napari layer routes."""
from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, Field

from glados_pycromanager.api.context import BadRequest
from glados_pycromanager.api.ops import napari_ops as ops
from glados_pycromanager.api.routes._common import (
    IMAGE_RESPONSES,
    ImageFormat,
    image_response,
    parse_index,
)
from glados_pycromanager.api.serialize import decode_image

#: Largest accepted layer upload.
MAX_UPLOAD_BYTES = 1024 * 1024 * 1024


class VectorLayerBody(BaseModel):
    kind: Literal["points", "shapes"]
    data: list[Any] = Field(..., description="points: [[y, x], ...]; shapes: [[[y, x], ...], ...]")
    properties: dict[str, list[Any]] | None = None
    face_color: str | None = None
    edge_color: str | None = None
    size: float | None = None
    shape_type: str | None = Field(None, description="shapes: rectangle, ellipse, polygon, path, line")
    opacity: float | None = None


class DimsBody(BaseModel):
    axes: list[int]
    values: list[int]


def router(ctx, settings):
    r = APIRouter(tags=["napari"])

    @r.get("/napari/layers")
    def layers():
        return ops.list_layers(ctx)

    @r.get("/napari/layers/{name}/data", responses=IMAGE_RESPONSES)
    def layer_data(name: str, format: ImageFormat = "raw",
                   index: str | None = Query(None, description="Leading indices, e.g. '3' or '0,2'."),
                   autoscale: bool = False):
        """A copy of an image/labels layer's data, or one plane of it."""
        data = ops.layer_data(ctx, name, parse_index(index))
        return image_response(data, format, autoscale=autoscale)

    @r.put("/napari/layers/{name}", openapi_extra={"requestBody": {
        "description": "Pixels: a .npy file, a PNG/TIFF, or raw bytes with `shape` and `dtype`.",
        "required": True, "content": {"application/octet-stream": {"schema": {"type": "string", "format": "binary"}}}}})
    async def put_layer(
        name: str, request: Request,
        kind: Literal["image", "labels"] = "image",
        shape: str | None = Query(None, description="Raw uploads: e.g. '512,512'."),
        dtype: str | None = Query(None, description="Raw uploads: e.g. 'uint16'."),
        colormap: str | None = None, opacity: float | None = None,
        blending: str | None = None,
    ):
        """Add an image/labels layer, or replace a same-named one (keeps its contrast if
        the dimensionality matches)."""
        body = await request.body()
        if not body:
            raise BadRequest("empty body")
        if len(body) > MAX_UPLOAD_BYTES:
            raise BadRequest("upload too large")
        shape = shape or request.headers.get("x-glados-shape")
        dtype = dtype or request.headers.get("x-glados-dtype")
        try:
            array = decode_image(body, request.headers.get("content-type"), shape, dtype)
        except (ValueError, TypeError) as exc:
            raise BadRequest(f"could not decode the upload: {exc}")
        import anyio
        return await anyio.to_thread.run_sync(
            lambda: ops.put_image_layer(ctx, name, array, kind, colormap, None, opacity, blending))

    @r.put("/napari/layers/{name}/vector")
    def put_vector_layer(name: str, body: VectorLayerBody):
        """Add (or replace) a points or shapes layer from coordinates (napari order: y, x)."""
        style = {"face_color": body.face_color, "edge_color": body.edge_color,
                 "opacity": body.opacity}
        if body.kind == "points" and body.size is not None:
            style["size"] = body.size
        if body.kind == "shapes" and body.shape_type:
            style["shape_type"] = body.shape_type
        return ops.put_vector_layer(ctx, name, body.kind, body.data, body.properties, **style)

    @r.delete("/napari/layers/{name}")
    def remove_layer(name: str):
        return ops.remove_layer(ctx, name)

    @r.get("/napari/dims")
    def dims():
        return ops.get_dims(ctx)

    @r.put("/napari/dims")
    def set_dims(body: DimsBody):
        """Set slider positions in one call, e.g. {"axes": [0, 1], "values": [3, 0]}."""
        return ops.set_dims(ctx, body.axes, body.values)

    return r
