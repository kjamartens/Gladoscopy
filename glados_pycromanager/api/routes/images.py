"""Image routes: newest frame, last snap, and the binary live-frame stream."""
from __future__ import annotations

import asyncio
import json
import struct
import time

import anyio
import numpy as np
from fastapi import APIRouter, Query, WebSocket, WebSocketDisconnect

from glados_pycromanager.api.context import NotFound
from glados_pycromanager.api.routes._common import IMAGE_RESPONSES, ImageFormat, image_response
from glados_pycromanager.api.serialize import as_image_array, jsonable

#: Idle stream connections get a text heartbeat this often.
STREAM_HEARTBEAT_S = 5.0


def _frame_header(arr, counter, t, source, metadata):
    axes = metadata.get("Axes") if isinstance(metadata, dict) else None
    return {"counter": counter, "shape": list(arr.shape), "dtype": str(arr.dtype),
            "t": t, "source": source, "axes": jsonable(axes)}


def router(ctx, settings):
    r = APIRouter(tags=["images"])
    slot = ctx.shared_data.latest_frame

    @r.get("/images/latest", responses=IMAGE_RESPONSES)
    def latest(
        format: ImageFormat = "raw",
        after: int | None = Query(None, description="Wait for a frame newer than this counter."),
        timeout: float = Query(10.0, ge=0, le=60),
        autoscale: bool = Query(False, description="PNG only: contrast-stretch to 8 bit."),
    ):
        """The newest frame from live mode, an MDA or a snap.

        ``X-Glados-Frame`` is its counter; pass it as ``after`` to get the next one
        (a blocking "next frame" for loops).
        """
        if after is not None:
            image, meta, counter, _t, _src = slot.wait_newer(after, timeout)
            if counter <= after:
                raise TimeoutError(f"no frame newer than {after} within {timeout}s")
        else:
            image, meta, counter, _t, _src = slot.get()
        if image is None:
            raise NotFound("no frame has been acquired yet")
        return image_response(image, format, metadata=meta, frame=counter, autoscale=autoscale)

    @r.get("/images/latest/metadata")
    def latest_metadata():
        image, meta, counter, t, source = slot.get()
        if image is None:
            raise NotFound("no frame has been acquired yet")
        arr = np.asarray(image)
        return {"counter": counter, "t": t, "source": source, "shape": list(arr.shape),
                "dtype": str(arr.dtype), "metadata": jsonable(meta)}

    @r.get("/images/snap", responses=IMAGE_RESPONSES)
    def snap_image(format: ImageFormat = "raw", autoscale: bool = False):
        """The image of the last `POST /snap`."""
        last = ctx.shared_data.__dict__.get("_api_last_snap")
        if last is None:
            raise NotFound("nothing snapped through the API yet")
        image, meta, counter = last
        return image_response(image, format, metadata=meta, frame=counter, autoscale=autoscale)

    @r.websocket("/stream/frames")
    async def stream(ws: WebSocket, max_hz: float = 15.0, bin: int = 1):
        """Binary live-frame stream for viewers (latest wins; slow clients skip frames).

        Each binary message: 4-byte little-endian header length, a UTF-8 JSON header
        ``{counter, shape, dtype, t, source, axes}``, then the raw C-order pixels.
        ``bin`` subsamples by striding (bin=2 sends every 2nd pixel per axis).
        Idle periods get a text heartbeat.
        """
        await ws.accept()
        bin_ = max(1, int(bin))
        period = 1.0 / max(0.1, float(max_hz))
        after = 0
        last_sent = 0.0
        try:
            while True:
                image, meta, counter, t, source = await anyio.to_thread.run_sync(
                    slot.wait_newer, after, STREAM_HEARTBEAT_S)
                if image is None or counter <= after:
                    await ws.send_text(json.dumps({"type": "heartbeat", "counter": after}))
                    continue
                wait = period - (time.monotonic() - last_sent)
                if wait > 0:
                    await asyncio.sleep(wait)
                    image, meta, counter, t, source = slot.get()
                arr = as_image_array(image)
                if bin_ > 1 and arr.ndim >= 2:
                    arr = np.ascontiguousarray(arr[..., ::bin_, ::bin_])
                header = json.dumps(_frame_header(arr, counter, t, source, meta)).encode()
                await ws.send_bytes(struct.pack("<I", len(header)) + header + arr.tobytes())
                after = counter
                last_sent = time.monotonic()
        except (WebSocketDisconnect, RuntimeError, ConnectionError):
            pass

    return r
