"""Status, capabilities and the event stream (WebSocket + long-poll)."""
from __future__ import annotations

import asyncio
import json

from fastapi import APIRouter, Query, WebSocket, WebSocketDisconnect

from glados_pycromanager.api.events import parse_topics
from glados_pycromanager.api.ops import system as ops
from glados_pycromanager.api.serialize import jsonable

#: Upper bound of a long-poll wait.
MAX_POLL_TIMEOUT_S = 60.0
#: A quiet WebSocket gets a heartbeat this often (also detects closed clients).
WS_HEARTBEAT_S = 15.0


async def _wait_for_events(bus, since: int, timeout: float, topics):
    """Async long-poll on the bus: no worker thread is held while waiting."""
    loop = asyncio.get_running_loop()
    flag = asyncio.Event()
    sub = bus.subscribe(loop, flag)
    try:
        deadline = loop.time() + timeout
        while True:
            flag.clear()
            events, gap, upto = bus.since(since, topics)
            if events or gap:
                return events, gap, upto
            since = upto
            remaining = deadline - loop.time()
            if remaining <= 0:
                return [], False, upto
            try:
                await asyncio.wait_for(flag.wait(), remaining)
            except TimeoutError:
                pass
    finally:
        bus.unsubscribe(sub)


def router(ctx, settings):
    r = APIRouter(tags=["system"])
    bus = ctx.bus

    @r.get("/ping")
    def ping():
        """Liveness check (no token needed)."""
        return {"ok": True}

    @r.get("/status")
    def status():
        """Backend, live/MDA state, hardware mirror, recipe and RT state, event seq."""
        return ops.status(ctx)

    @r.get("/capabilities")
    def capabilities():
        return ops.capabilities(ctx, settings)

    @r.get("/events")
    async def poll_events(
        since: int | None = Query(None, description="Return events after this seq. Omit to "
                                  "start from now (returns the current seq to resume from)."),
        timeout: float = Query(25.0, ge=0, le=MAX_POLL_TIMEOUT_S,
                               description="Seconds to wait for a matching event."),
        topics: str | None = Query(None, description="Comma-separated filter, e.g. "
                                   "'mda,recipe.node,frame'. Omit for all."),
    ):
        """Long-poll for events (for clients without WebSockets, e.g. MATLAB).

        Pass the returned ``last_seq`` as ``since`` on the next call. ``gap`` is
        true if events were dropped because the client fell too far behind.
        """
        if since is None:
            return {"events": [], "last_seq": bus.last_seq, "gap": False}
        events, gap, upto = await _wait_for_events(bus, since, timeout, parse_topics(topics))
        return {"events": jsonable(events), "last_seq": upto, "gap": gap}

    @r.websocket("/events")
    async def ws_events(ws: WebSocket, topics: str | None = None, since: int | None = None):
        """Push every matching event as one JSON text message.

        The first message is ``{"topic": "api", "type": "hello", "seq": ...}``;
        quiet periods get ``{"topic": "api", "type": "heartbeat"}``. A client that
        falls behind the ring gets ``{"topic": "api", "type": "gap"}``.
        """
        await ws.accept()
        filt = parse_topics(topics)
        seq = bus.last_seq if since is None else int(since)
        loop = asyncio.get_running_loop()
        flag = asyncio.Event()
        sub = bus.subscribe(loop, flag)
        try:
            await ws.send_text(json.dumps({"topic": "api", "type": "hello", "seq": seq,
                                           "data": {"topics": filt}}))
            while True:
                flag.clear()
                events, gap, upto = bus.since(seq, filt)
                if gap:
                    await ws.send_text(json.dumps({"topic": "api", "type": "gap", "seq": seq,
                                                   "data": {}}))
                for event in events:
                    await ws.send_text(json.dumps(jsonable(event)))
                seq = upto
                try:
                    await asyncio.wait_for(flag.wait(), WS_HEARTBEAT_S)
                except TimeoutError:
                    await ws.send_text(json.dumps({"topic": "api", "type": "heartbeat",
                                                   "seq": seq, "data": {}}))
        except (WebSocketDisconnect, RuntimeError, ConnectionError):
            pass
        finally:
            bus.unsubscribe(sub)

    return r
