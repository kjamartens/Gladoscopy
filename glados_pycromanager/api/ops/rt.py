"""Real-time analysis: list methods, set parameters, activate/deactivate, results.

Drives the Controls dock's `RTAnalysisPanel` (GUI thread), so a method started
over the API looks and behaves exactly like one started from its button.
Results arrive as rate-limited ``rt.result`` events and via `latest_result`.
"""
from __future__ import annotations

import logging
import time

from glados_pycromanager.api.context import BadRequest, NotFound
from glados_pycromanager.api.serialize import jsonable

logger = logging.getLogger(__name__)


def _kwargs_meta(function: str) -> list[dict]:
    """The method's kwargs from its node metadata: name, type, default, description,
    and the conditional-parameter keys (choices, visible_if, restart_on_change)."""
    try:
        from glados_pycromanager.autonomous.registry import get_metadata
        meta = get_metadata(function) or {}
        entry = meta.get(function.rsplit(".", maxsplit=1)[-1], {}) if isinstance(meta, dict) else {}
    except Exception:  # noqa: BLE001
        entry = {}
    out = []
    for group in ("required_kwargs", "optional_kwargs"):
        for kw in entry.get(group, []) or []:
            if not isinstance(kw, dict):
                continue
            t = kw.get("type")
            out.append({
                "name": kw.get("name"),
                "required": group == "required_kwargs",
                "type": getattr(t, "__name__", None) if t is not None else None,
                "default": jsonable(kw.get("default")),
                "description": kw.get("description", ""),
                "display_name": kw.get("display_name", kw.get("name")),
                # Conditional parameters (autonomous/kwarg_conditions.py).
                "choices": [str(c) for c in kw["choices"]] if kw.get("choices") else None,
                "visible_if": {k: jsonable(v) for k, v in kw["visible_if"].items()}
                if isinstance(kw.get("visible_if"), dict) else None,
                "restart_on_change": bool(kw.get("restart_on_change", False)),
            })
    return out


def list_methods(ctx) -> list[dict]:
    panel = ctx.rt_panel()

    def _collect():
        running = set(panel.runningFunctions())
        return [{"function": f, "display_name": d, "running": f in running,
                 "params": panel.paramsOf(f)} for d, f in panel.displayNameMap]

    methods = ctx.gui_call(_collect)
    for m in methods:
        m["kwargs"] = _kwargs_meta(m["function"])
    return methods


def _resolve(panel, function: str) -> str:
    names = panel.functionNames()
    if function in names:
        return function
    for display, f in panel.displayNameMap:
        if function in (display, f.split(".")[-1], f.split(".")[0]):
            return f
    raise NotFound(f"no RT-analysis method {function!r}; available: {names}")


def get_method(ctx, function: str) -> dict:
    panel = ctx.rt_panel()
    f = ctx.gui_call(_resolve, panel, function)
    return next(m for m in list_methods(ctx) if m["function"] == f)


def running(ctx) -> list[str]:
    panel = ctx.rt_panel()
    return ctx.gui_call(panel.runningFunctions)


def set_params(ctx, function: str, params: dict) -> dict:
    panel = ctx.rt_panel()

    def _set():
        f = _resolve(panel, function)
        try:
            return f, panel.setParams(f, params or {})
        except KeyError as exc:
            raise BadRequest(str(exc.args[0]) if exc.args else str(exc))

    f, values = ctx.gui_call(_set)
    return {"function": f, "params": values}


def activate(ctx, function: str, params: dict | None = None) -> dict:
    panel = ctx.rt_panel()

    def _activate():
        f = _resolve(panel, function)
        if params:
            try:
                panel.setParams(f, params)
            except KeyError as exc:
                raise BadRequest(str(exc.args[0]) if exc.args else str(exc))
        if not panel.isActive(f):
            panel.activate(f, raise_errors=True)
        return {"function": f, "running": panel.isActive(f), "params": panel.paramsOf(f)}

    return ctx.gui_call(_activate, timeout=120)  # a node's init may load a model


def deactivate(ctx, function: str) -> dict:
    panel = ctx.rt_panel()

    def _deactivate():
        f = _resolve(panel, function)
        panel.deactivate(f)
        return {"function": f, "running": panel.isActive(f)}

    return ctx.gui_call(_deactivate)


def latest_result(ctx, function: str):
    """``(result, metadata, t, function, state)`` of the newest result of a method."""
    store = ctx.shared_data.__dict__.get("_api_rt_results", {})
    if function not in store:
        panel = ctx.rt_panel()
        function = ctx.gui_call(_resolve, panel, function)
    if function not in store:
        raise NotFound(f"{function} has produced no result yet (is it active, and are frames arriving?)")
    result, metadata, t, state = store[function]
    return result, metadata, t, function, state


def latest_result_json(ctx, function: str) -> dict:
    result, metadata, t, function, state = latest_result(ctx, function)
    axes = metadata.get("Axes") if isinstance(metadata, dict) else None
    return {"function": function, "t": t, "age_s": time.time() - t,
            "axes": jsonable(axes), "result": jsonable(result),
            "state": {k: jsonable(v) for k, v in state.items()}}


def result_image(ctx, function: str, attr: str | None = None):
    """The newest result as an image: the result itself if it is one, else the
    node state attribute `attr`, else the first 2-D array in the node's state."""
    import numpy as np
    result, metadata, _t, function, state = latest_result(ctx, function)
    if attr:
        if attr not in state:
            raise NotFound(f"{function} state has no {attr!r}; it has {sorted(state)}")
        candidates = [state[attr]]
    else:
        candidates = [result, *state.values()]
    for value in candidates:
        if isinstance(value, np.ndarray) and value.ndim >= 2:
            return value, metadata
    raise BadRequest(f"no image in the latest result of {function} "
                     f"(result is {type(result).__name__}; state: {sorted(state)})")
