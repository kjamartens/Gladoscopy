"""Signals sent into Glados from outside, and (opt-in) remote Python execution."""
from __future__ import annotations

import contextlib
import io
import logging
import time
import traceback

from glados_pycromanager.api.context import Forbidden
from glados_pycromanager.api.events import publish
from glados_pycromanager.api.serialize import jsonable

logger = logging.getLogger(__name__)


def _emit_signal(shared_data, name, value):
    signal = getattr(shared_data, "external_signal", None)
    if signal is not None:
        signal.emit(name, value)


def send_signal(ctx, name: str, value=None, as_variable: bool = False) -> dict:
    """Record ``value`` under ``name``, emit `Shared_data.external_signal`, publish
    an ``external.signal`` event, and optionally mirror it into a recipe global
    variable (so a recipe can branch on it)."""
    sd = ctx.shared_data
    sd.external_signals[name] = {"value": value, "t": time.time()}
    if ctx.has_gui:
        ctx.gui_post(_emit_signal, sd, name, value)
    else:
        _emit_signal(sd, name, value)
    variable = None
    if as_variable:
        from glados_pycromanager.api.ops.recipes import set_variable
        variable = set_variable(ctx, name, value)
    publish(sd, "external", "signal", name=name, value=jsonable(value))
    return {"name": name, "value": jsonable(value), "variable": variable}


def get_signals(ctx) -> dict:
    return {k: {"value": jsonable(v["value"]), "t": v["t"]}
            for k, v in dict(ctx.shared_data.external_signals).items()}


def run_exec(ctx, code: str, allowed: bool) -> dict:
    """Run Python inside Glados on the GUI thread (opt-in, local clients only).

    The namespace matches the Controls dock's script runner: ``shared_data``,
    ``core`` (the MIL), ``np`` and ``viewer``. The value of a variable named
    ``result``, if set, is returned along with captured stdout.
    """
    if not allowed:
        raise Forbidden("remote exec is disabled (api_config.allow_exec)")

    def _run():
        import numpy as np
        sd = ctx.shared_data
        namespace = {"shared_data": sd, "core": getattr(sd, "MILcore", None), "np": np,
                     "viewer": getattr(sd, "napariViewer", None), "result": None}
        out = io.StringIO()
        error = None
        with contextlib.redirect_stdout(out):
            try:
                exec(compile(code, "<glados-api-exec>", "exec"), namespace)  # noqa: S102
            except Exception:  # noqa: BLE001 -- reported back to the caller
                error = traceback.format_exc()
        return {"stdout": out.getvalue(), "error": error, "result": jsonable(namespace.get("result"))}

    logger.warning("API exec of %d characters of code", len(code))
    return ctx.gui_call(_run, timeout=300)
