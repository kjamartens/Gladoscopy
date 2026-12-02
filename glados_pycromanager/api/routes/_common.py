"""Helpers shared by the routers."""
from __future__ import annotations

from typing import Literal

from fastapi import Response

from glados_pycromanager.api.context import BadRequest
from glados_pycromanager.api.serialize import encode_image

ImageFormat = Literal["raw", "npy", "png", "json"]

IMAGE_RESPONSES = {
    200: {
        "description": "The image: raw bytes (default; shape/dtype in X-Glados-* headers), "
                       ".npy, PNG, or JSON with base64 pixels and metadata.",
        "content": {"application/octet-stream": {}, "image/png": {}, "application/json": {}},
    }
}


def image_response(image, fmt: str = "raw", *, metadata=None, frame=None,
                   autoscale: bool = False) -> Response:
    try:
        body, media_type, headers = encode_image(image, fmt, metadata=metadata, frame=frame,
                                                 autoscale=autoscale)
    except ValueError as exc:
        raise BadRequest(str(exc))
    headers["Cache-Control"] = "no-store"
    return Response(content=body, media_type=media_type, headers=headers)


def parse_index(value: str | None):
    if value is None or value == "":
        return None
    try:
        return [int(v) for v in value.split(",") if v.strip() != ""]
    except ValueError:
        raise BadRequest(f"index must be comma-separated integers, got {value!r}")
