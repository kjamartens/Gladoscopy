"""Signals into Glados, and the opt-in remote exec."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from glados_pycromanager.api.auth import is_loopback
from glados_pycromanager.api.context import Forbidden
from glados_pycromanager.api.ops import signals as ops


class SignalBody(BaseModel):
    value: Any = None
    as_variable: bool = Field(False, description="Also set a recipe global variable of this name.")


class ExecBody(BaseModel):
    code: str = Field(..., description="Python; names: shared_data, core, np, viewer. "
                                       "Set `result` to return a value.")


def router(ctx, settings):
    r = APIRouter(tags=["signals"])

    @r.get("/signals")
    def signals():
        """The last value of every signal sent in."""
        return ops.get_signals(ctx)

    @r.post("/signals/{name}")
    def send_signal(name: str, body: SignalBody | None = None):
        """Send a named value into Glados: emits `Shared_data.external_signal(name, value)`
        and an `external.signal` event; optionally sets a recipe global variable."""
        body = body or SignalBody()
        return ops.send_signal(ctx, name, body.value, body.as_variable)

    @r.post("/exec")
    def run_exec(body: ExecBody, request: Request):
        """Run Python inside Glados (GUI thread). Disabled unless `api_config.allow_exec`;
        local clients only."""
        client = request.client.host if request.client else None
        if not is_loopback(client):
            raise Forbidden("exec is only available to clients on this PC")
        return ops.run_exec(ctx, body.code, settings.allow_exec)

    return r
