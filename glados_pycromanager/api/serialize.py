"""Turn Glados values into JSON, and numpy images into HTTP bodies.

`jsonable` is deliberately forgiving: node results, MM metadata and global
variables can hold numpy scalars, arrays, DataFrames, tuples, paths or arbitrary
objects. Small arrays become lists; large ones become a summary (shape, dtype,
min/max) -- fetch the pixels through an image endpoint instead.

Image wire formats (``format=`` on every image endpoint):

* ``raw``  -- the C-order little-endian bytes; ``X-Glados-Shape`` ("h,w"),
  ``X-Glados-Dtype`` (numpy name) and ``X-Glados-Frame`` headers.
* ``npy``  -- a ``.npy`` file (``numpy.load(io.BytesIO(body))``).
* ``png``  -- 8- or 16-bit PNG; ``autoscale=1`` gives a contrast-stretched 8-bit.
* ``json`` -- ``{shape, dtype, metadata, data_b64}``; the one format that carries
  metadata and pixels together (MATLAB: ``jsondecode`` + ``base64decode`` +
  ``typecast``).
"""
from __future__ import annotations

import base64
import dataclasses
import enum
import io
import math
import os
from typing import Any

import numpy as np

#: Arrays with more elements than this are summarised, not listed.
MAX_LIST_ELEMENTS = 1000
#: DataFrames are sent as their first rows.
MAX_DATAFRAME_ROWS = 50
#: Recursion guard for self-referencing structures.
MAX_DEPTH = 8

IMAGE_FORMATS = ("raw", "npy", "png", "json")


def array_summary(arr: np.ndarray) -> dict:
    out = {"__array__": True, "shape": list(arr.shape), "dtype": str(arr.dtype)}
    if arr.size and np.issubdtype(arr.dtype, np.number):
        try:
            out["min"] = jsonable(arr.min())
            out["max"] = jsonable(arr.max())
        except Exception:  # noqa: BLE001
            pass
    return out


def jsonable(value: Any, _depth: int = 0) -> Any:
    """A JSON-serialisable rendering of `value`."""
    if _depth > MAX_DEPTH:
        return repr(value)
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, np.generic):
        return jsonable(value.item(), _depth + 1)
    if isinstance(value, np.ndarray):
        if value.size <= MAX_LIST_ELEMENTS and value.dtype.kind in "biufc?":
            if value.dtype.kind == "c":
                return {"real": jsonable(value.real, _depth + 1),
                        "imag": jsonable(value.imag, _depth + 1)}
            if value.dtype.kind == "f" and not np.all(np.isfinite(value)):
                return [jsonable(v, _depth + 1) for v in value.tolist()] if value.ndim == 1 \
                    else jsonable(value.astype(object), _depth + 1)
            return value.tolist()
        return array_summary(value)
    if isinstance(value, dict):
        return {str(k): jsonable(v, _depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [jsonable(v, _depth + 1) for v in value]
    if isinstance(value, enum.Enum):
        return value.name
    if isinstance(value, os.PathLike):
        return os.fspath(value)
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return jsonable(dataclasses.asdict(value), _depth + 1)
    # pandas, without importing it when it is not loaded.
    cls = type(value).__name__
    if cls == "DataFrame" and hasattr(value, "to_dict"):
        head = value.head(MAX_DATAFRAME_ROWS)
        return {"__dataframe__": True, "rows": int(len(value)),
                "columns": [str(c) for c in value.columns],
                "head": jsonable(head.to_dict(orient="records"), _depth + 1)}
    if cls == "Series" and hasattr(value, "to_dict"):
        return jsonable(value.to_dict(), _depth + 1)
    if hasattr(value, "model_dump"):  # pydantic (useq)
        try:
            return jsonable(value.model_dump(mode="json"), _depth + 1)
        except Exception:  # noqa: BLE001
            pass
    if hasattr(value, "shape") and hasattr(value, "dtype"):  # zarr / dask arrays
        return {"__array__": True, "shape": list(value.shape), "dtype": str(value.dtype),
                "type": cls}
    return repr(value)


# ---------------------------------------------------------------- images


def as_image_array(image) -> np.ndarray:
    arr = np.asarray(image)
    if arr.dtype.byteorder == ">":
        arr = arr.astype(arr.dtype.newbyteorder("<"))
    return np.ascontiguousarray(arr)


def image_headers(arr: np.ndarray, frame=None) -> dict:
    headers = {
        "X-Glados-Shape": ",".join(str(s) for s in arr.shape),
        "X-Glados-Dtype": str(arr.dtype),
        "Access-Control-Expose-Headers": "X-Glados-Shape, X-Glados-Dtype, X-Glados-Frame",
    }
    if frame is not None:
        headers["X-Glados-Frame"] = str(frame)
    return headers


def autoscale_uint8(arr: np.ndarray, low_pct: float = 0.5, high_pct: float = 99.5) -> np.ndarray:
    data = arr.astype(np.float32, copy=False)
    finite = data[np.isfinite(data)]
    if finite.size == 0:
        return np.zeros(arr.shape, np.uint8)
    lo, hi = np.percentile(finite, [low_pct, high_pct])
    if hi <= lo:
        hi = lo + 1
    return np.clip((data - lo) * (255.0 / (hi - lo)), 0, 255).astype(np.uint8)


def encode_png(arr: np.ndarray, autoscale: bool = False) -> bytes:
    import cv2
    if autoscale or arr.dtype not in (np.uint8, np.uint16):
        arr = autoscale_uint8(arr)
    ok, buf = cv2.imencode(".png", arr)
    if not ok:
        raise ValueError("PNG encoding failed")
    return buf.tobytes()


def encode_image(image, fmt: str = "raw", *, metadata=None, frame=None,
                 autoscale: bool = False) -> tuple[bytes, str, dict]:
    """Encode `image` as ``(body, media_type, headers)`` for an HTTP response."""
    arr = as_image_array(image)
    headers = image_headers(arr, frame)
    if fmt == "raw":
        return arr.tobytes(), "application/octet-stream", headers
    if fmt == "npy":
        buf = io.BytesIO()
        np.save(buf, arr, allow_pickle=False)
        return buf.getvalue(), "application/octet-stream", headers
    if fmt == "png":
        return encode_png(arr, autoscale=autoscale), "image/png", headers
    if fmt == "json":
        import json
        body = json.dumps({
            "shape": list(arr.shape), "dtype": str(arr.dtype), "frame": frame,
            "metadata": jsonable(metadata or {}),
            "data_b64": base64.b64encode(arr.tobytes()).decode("ascii"),
        }).encode()
        return body, "application/json", headers
    raise ValueError(f"unknown image format {fmt!r}; use one of {IMAGE_FORMATS}")


def decode_image(body: bytes, content_type: str | None, shape=None, dtype=None) -> np.ndarray:
    """Inverse of `encode_image` for uploads: ``.npy``, raw (+shape/dtype), PNG/TIFF."""
    if body[:6] == b"\x93NUMPY":
        return np.load(io.BytesIO(body), allow_pickle=False)
    if body[:8] == b"\x89PNG\r\n\x1a\n" or body[:4] in (b"II*\x00", b"MM\x00*"):
        if body[:4] in (b"II*\x00", b"MM\x00*"):
            import tifffile
            return tifffile.imread(io.BytesIO(body))
        import cv2
        arr = cv2.imdecode(np.frombuffer(body, np.uint8), cv2.IMREAD_UNCHANGED)
        if arr is None:
            raise ValueError("could not decode PNG")
        return arr
    if shape is None or dtype is None:
        raise ValueError("raw upload needs shape and dtype (query or X-Glados-Shape/-Dtype)")
    if isinstance(shape, str):
        shape = tuple(int(s) for s in shape.split(",") if s.strip())
    arr = np.frombuffer(body, dtype=np.dtype(dtype))
    return arr.reshape(shape).copy()
