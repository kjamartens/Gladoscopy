"""Autonomous-microscopy recipes: load, run, stop, inspect, variables.

Everything touching the Nodz flowchart runs on the GUI thread via `ctx.gui_call`.
Run progress arrives as ``recipe.*`` events (``run_started``, ``node``,
``region_finished``, ``position_done``, ``run_finished``, ``run_aborted``).
"""
from __future__ import annotations

import glob
import logging
import os

from glados_pycromanager.api.context import BadRequest, Busy, NotFound
from glados_pycromanager.api.events import publish
from glados_pycromanager.api.serialize import jsonable

logger = logging.getLogger(__name__)

RUN_MODES = {
    "full": "fullAutonomousRunStart",
    "init": "runInitOnly",
    "scoring": "runScoringOnly",
    "acquire": "runAcquiring",
}


def examples_dir() -> str:
    import glados_pycromanager
    return os.path.join(os.path.dirname(glados_pycromanager.__file__),
                        "AutonomousMicroscopy", "ExampleRecipes")


def list_examples(ctx) -> list[dict]:
    return [{"name": os.path.basename(p), "path": os.path.abspath(p)}
            for p in sorted(glob.glob(os.path.join(examples_dir(), "*.json")))]


def _run_ongoing(fc) -> bool:
    return bool(getattr(fc, "fullRunOngoing", False)) and not getattr(fc, "_runAborted", False)


def load(ctx, path: str) -> dict:
    from glados_pycromanager.autonomous import recipe_io
    from glados_pycromanager.errors import RecipeError
    fc = ctx.flowchart()
    if not path:
        raise BadRequest("path is required")
    path = os.path.abspath(os.path.expanduser(path))
    if not os.path.isfile(path):
        raise NotFound(f"no recipe file {path!r}")
    try:
        recipe_io.load_recipe(path)
    except RecipeError as exc:
        raise BadRequest(str(exc))
    if _run_ongoing(fc):
        raise Busy("a recipe run is ongoing; stop it first")
    ctx.gui_call(recipe_io.load_graph_from_path, fc, path, timeout=60)
    return state(ctx)


def run(ctx, mode: str = "full") -> dict:
    fc = ctx.flowchart()
    method = RUN_MODES.get(mode)
    if method is None:
        raise BadRequest(f"mode must be one of {sorted(RUN_MODES)}")
    if not getattr(fc, "nodes", None):
        raise BadRequest("no recipe is loaded")
    if _run_ongoing(fc):
        raise Busy("a full run is still going; stop it first")

    def _start():
        try:
            getattr(fc, method)()
        except Exception as exc:  # noqa: BLE001
            # A start that raises (e.g. a missing positions file) has already set
            # fullRunOngoing; stop the run so the next start is not refused.
            fc._abortRun(f"could not start: {exc}")
            raise BadRequest(f"could not start the {mode} run: {exc}") from exc

    ctx.gui_call(_start)
    return state(ctx)


def stop(ctx) -> dict:
    fc = ctx.flowchart()
    ctx.gui_call(fc.interruptRun)
    return state(ctx)


def _node_info(node) -> dict:
    name = str(getattr(node, "name", ""))
    return {"name": name, "type": "_".join(name.split("_")[:-1]) or name,
            "status": getattr(node, "status", None)}


def _state_on_gui(fc) -> dict:
    positions = getattr(fc, "fullRunPositions", None)
    return {
        "loaded": bool(getattr(fc, "nodes", None)),
        "full_run_ongoing": bool(getattr(fc, "fullRunOngoing", False)),
        "single_run_ongoing": bool(getattr(fc, "singleRunOngoing", False)),
        "aborted": bool(getattr(fc, "_runAborted", False)),
        "position": getattr(fc, "fullRunCurrentPos", None),
        "positions": positions.get("nrPositions") if isinstance(positions, dict) else None,
        "nodes": [_node_info(n) for n in getattr(fc, "nodes", [])],
    }


def state(ctx) -> dict:
    fc = ctx.flowchart()
    return ctx.gui_call(_state_on_gui, fc)


# ---------------------------------------------------------------- variables


def _variable_view(name, entry) -> dict:
    if not isinstance(entry, dict):
        return {"name": name, "value": jsonable(entry)}
    t = entry.get("type")
    types = t if isinstance(t, (list, tuple)) else [t]
    return {"name": name, "value": jsonable(entry.get("data")),
            "type": [getattr(x, "__name__", str(x)) for x in types if x is not None],
            "importance": entry.get("importance")}


def get_variables(ctx) -> list[dict]:
    fc = ctx.flowchart()
    return ctx.gui_call(lambda: [_variable_view(k, v) for k, v in fc.globalVariables.items()])


def get_variable(ctx, name: str) -> dict:
    fc = ctx.flowchart()

    def _get():
        if name not in fc.globalVariables:
            raise NotFound(f"no global variable {name!r}")
        return _variable_view(name, fc.globalVariables[name])

    return ctx.gui_call(_get)


def set_variable(ctx, name: str, value, importance: str | None = None) -> dict:
    """Create or overwrite a global variable recipes can read."""
    fc = ctx.flowchart()

    def _set():
        entry = fc.globalVariables.get(name)
        if not isinstance(entry, dict):
            entry = {"type": type(value), "data": value, "importance": importance or "Informative"}
            fc.globalVariables[name] = entry
        else:
            entry["data"] = value
            if importance:
                entry["importance"] = importance
        refresh = getattr(fc, "_scheduleVariablesRefresh", None)
        if callable(refresh):
            refresh()
        return _variable_view(name, entry)

    result = ctx.gui_call(_set)
    publish(ctx.shared_data, "recipe", "variable_set", name=name, value=result["value"])
    return result


def get_core_variables(ctx) -> dict:
    fc = ctx.flowchart()
    # Swapped in with a single assignment on the owner thread: safe to read here.
    return {str(k): jsonable(v.get("data") if isinstance(v, dict) else v)
            for k, v in dict(getattr(fc, "coreVariables", {}) or {}).items()}
