"""Real-time-analysis routes."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter
from pydantic import BaseModel, Field

from glados_pycromanager.api.ops import rt as ops
from glados_pycromanager.api.routes._common import IMAGE_RESPONSES, ImageFormat, image_response


class ParamsBody(BaseModel):
    params: dict[str, Any] = Field(default_factory=dict,
                                   description="kwarg name -> value, e.g. {\"LogScale\": false}")


def router(ctx, settings):
    r = APIRouter(tags=["rt-analysis"])

    @r.get("/rt/methods")
    def methods():
        """Every RT-analysis method: function name, display name, running, params, kwargs."""
        return ops.list_methods(ctx)

    @r.get("/rt/running")
    def running():
        return ops.running(ctx)

    @r.get("/rt/{function}")
    def method(function: str):
        """One method. `function` may be `Module.Function`, the module or the display name."""
        return ops.get_method(ctx, function)

    @r.put("/rt/{function}/params")
    def set_params(function: str, body: ParamsBody):
        """Set parameters (a running analysis picks them up on its next frame)."""
        return ops.set_params(ctx, function, body.params)

    @r.post("/rt/{function}/activate")
    def activate(function: str, body: ParamsBody | None = None):
        """Start the method (optionally setting params first). Results: `rt.result` events."""
        return ops.activate(ctx, function, (body or ParamsBody()).params)

    @r.post("/rt/{function}/deactivate")
    def deactivate(function: str):
        """Stop the method and remove its layers."""
        return ops.deactivate(ctx, function)

    @r.get("/rt/{function}/result")
    def result(function: str):
        """The newest result and node state as JSON (large arrays are summarised;
        fetch them with /result/image)."""
        return ops.latest_result_json(ctx, function)

    @r.get("/rt/{function}/result/image", responses=IMAGE_RESPONSES)
    def result_image(function: str, format: ImageFormat = "raw", autoscale: bool = False,
                     attr: str | None = None):
        """The newest result as an image: the returned value if it is an array, else
        a node state attribute (`attr`, or the first 2-D array, e.g. FFT's fft_display)."""
        value, metadata = ops.result_image(ctx, function, attr)
        return image_response(value, format, metadata=metadata, autoscale=autoscale)

    return r
