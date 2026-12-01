"""napari layers: list, read, add/replace, remove, and dims. All on the GUI thread."""
from __future__ import annotations

import logging

import numpy as np

from glados_pycromanager.api.context import BadRequest, NotFound
from glados_pycromanager.api.events import publish
from glados_pycromanager.api.serialize import jsonable

logger = logging.getLogger(__name__)

LAYER_KINDS = ("image", "labels", "points", "shapes")


def _layer_info(layer) -> dict:
    data = getattr(layer, "data", None)
    shape = getattr(data, "shape", None)
    return {
        "name": layer.name,
        "kind": type(layer).__name__.lower(),
        "shape": list(shape) if shape is not None else (len(data) if hasattr(data, "__len__") else None),
        "dtype": str(getattr(data, "dtype", "")) or None,
        "visible": bool(layer.visible),
        "opacity": float(layer.opacity),
        "scale": jsonable(getattr(layer, "scale", None)),
    }


def list_layers(ctx) -> list[dict]:
    viewer = ctx.viewer()
    return ctx.gui_call(lambda: [_layer_info(layer) for layer in viewer.layers])


def _find(viewer, name):
    for layer in viewer.layers:
        if layer.name == name:
            return layer
    raise NotFound(f"no napari layer {name!r}")


def layer_data(ctx, name: str, index=None) -> np.ndarray:
    """A copy of an image/labels layer's data (or one plane of it, by `index`)."""
    viewer = ctx.viewer()

    def _read():
        layer = _find(viewer, name)
        data = layer.data
        if isinstance(data, list):  # multiscale: full resolution
            data = data[0]
        if index:
            data = data[tuple(int(i) for i in index)]
        return np.array(data, copy=True)

    return ctx.gui_call(_read, timeout=60)


def put_image_layer(ctx, name: str, array: np.ndarray, kind: str = "image",
                    colormap: str | None = None, scale=None, opacity: float | None = None,
                    blending: str | None = None) -> dict:
    """Add a layer, or replace a same-named one, with `array`."""
    if kind not in ("image", "labels"):
        raise BadRequest("binary uploads make image or labels layers; use JSON for points/shapes")
    viewer = ctx.viewer()
    kwargs = {}
    if colormap and kind == "image":
        kwargs["colormap"] = colormap
    if scale:
        kwargs["scale"] = scale
    if opacity is not None:
        kwargs["opacity"] = opacity
    if blending:
        kwargs["blending"] = blending

    def _put():
        for layer in list(viewer.layers):
            if layer.name == name:
                same_kind = type(layer).__name__.lower() == kind
                if same_kind and getattr(layer.data, "ndim", None) == array.ndim:
                    layer.data = array  # in place: keeps the user's display settings
                    for k, v in kwargs.items():
                        setattr(layer, k, v)
                    return _layer_info(layer)
                viewer.layers.remove(layer)
        layer = getattr(viewer, f"add_{kind}")(array, name=name, **kwargs)
        return _layer_info(layer)

    info = ctx.gui_call(_put, timeout=60)
    publish(ctx.shared_data, "napari", "layer_set", **info)
    return info


def put_vector_layer(ctx, name: str, kind: str, data, properties: dict | None = None,
                     **style) -> dict:
    """Points or shapes from JSON coordinates."""
    if kind not in ("points", "shapes"):
        raise BadRequest("JSON layers are points or shapes")
    viewer = ctx.viewer()
    if kind == "points":
        coords = np.asarray(data, dtype=float)
    else:
        coords = [np.asarray(d, dtype=float) for d in data]
    kwargs = {k: v for k, v in style.items() if v is not None}
    if properties:
        kwargs["properties"] = properties

    def _put():
        for layer in list(viewer.layers):
            if layer.name == name:
                viewer.layers.remove(layer)
        layer = getattr(viewer, f"add_{kind}")(coords, name=name, **kwargs)
        return _layer_info(layer)

    info = ctx.gui_call(_put)
    publish(ctx.shared_data, "napari", "layer_set", **info)
    return info


def remove_layer(ctx, name: str) -> dict:
    viewer = ctx.viewer()

    def _remove():
        _find(viewer, name)
        for layer in list(viewer.layers):
            if layer.name == name:
                viewer.layers.remove(layer)
        return {"removed": name}

    out = ctx.gui_call(_remove)
    publish(ctx.shared_data, "napari", "layer_removed", name=name)
    return out


def get_dims(ctx) -> dict:
    viewer = ctx.viewer()

    def _get():
        dims = viewer.dims
        return {"ndim": int(dims.ndim), "current_step": list(dims.current_step),
                "axis_labels": list(dims.axis_labels),
                "nsteps": [int(n) for n in getattr(dims, "nsteps", [])]}

    return ctx.gui_call(_get)


def set_dims(ctx, axes, values) -> dict:
    viewer = ctx.viewer()
    axes = [int(a) for a in axes]
    values = [int(v) for v in values]
    if len(axes) != len(values):
        raise BadRequest("axes and values must have the same length")
    ctx.gui_call(lambda: viewer.dims.set_current_step(axes, values))
    return get_dims(ctx)
