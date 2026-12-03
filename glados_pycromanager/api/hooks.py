"""Where Glados feeds the external API.

Two kinds of hook:

* **Inline calls** placed in Glados itself, each guarded by
  ``shared_data.api_events is not None`` so they cost one attribute read when the
  API is off: `on_frame` (in `napariHandler.put_data_in_visualisation_and_analysis_queues`,
  the one point every backend's frames pass through), `on_rt_result` (after both
  RT-analysis result assignments in `AnalysisClass`), and `events.publish(...)`
  calls for recipes, the RT panel, MDA start and hardware-mirror changes.
* **Connections** made by `install_hooks` when the server starts: the MDA done
  signal, the live/MDA mode signal and a log handler; plus `Hooks.poll`, run by
  the server's poller thread, which diffs the warning/error overview.
"""
from __future__ import annotations

import logging
import threading
import time

from glados_pycromanager.api.events import publish
from glados_pycromanager.api.serialize import jsonable

logger = logging.getLogger(__name__)

#: Keep this many characters of a node's result summary in an event.
RT_SUMMARY_MAX_CHARS = 4000


def _axes(metadata):
    if isinstance(metadata, dict):
        axes = metadata.get("Axes")
        if isinstance(axes, dict):
            return {str(k): jsonable(v) for k, v in axes.items()}
    return None


def on_frame(shared_data, image, metadata, source: str) -> None:
    """Every acquired frame: newest-frame slot plus a rate-limited ``frame`` event."""
    try:
        counter = shared_data.latest_frame.put(image, metadata, source)
        bus = shared_data.api_events
        if bus is not None:
            shape = getattr(image, "shape", None)
            bus.publish("frame", source, {
                "counter": counter,
                "shape": list(shape) if shape is not None else None,
                "dtype": str(getattr(image, "dtype", "")),
                "axes": _axes(metadata),
            })
    except Exception:  # noqa: BLE001 -- never break the frame path
        logger.debug("API frame hook failed", exc_info=True)


def rt_function_name(analysis_info) -> str:
    """`Module.Function` of an RT-analysis run, from its analysisInfo dict."""
    if not isinstance(analysis_info, dict):
        return str(analysis_info)
    for key in analysis_info:
        parts = str(key).split("#")
        if len(parts) == 3 and parts[0] == "LineEdit":
            return parts[1]
    display = analysis_info.get("__selectedDropdownEntryRTAnalysis__", "")
    mapping = analysis_info.get("__displayNameFunctionNameMap__")
    if isinstance(mapping, (list, tuple)):
        for entry in mapping:
            if isinstance(entry, (list, tuple)) and len(entry) == 2 and entry[0] == display:
                return entry[1]
    return str(display)


def on_rt_result(shared_data, analysis_info, analysis_result, state=None) -> None:
    """An RT-analysis node produced a result: keep the latest, publish a summary.

    `state` is the node's declared state (`__snapshot_attrs__` / `snapshot()`):
    many nodes return nothing from `run()` and keep their output there (FFT_im's
    `fft_display`), so it travels with the result.
    """
    try:
        function = rt_function_name(analysis_info)
        result, metadata = (list(analysis_result) + [None, None])[:2]             if isinstance(analysis_result, (list, tuple)) else (analysis_result, None)
        state = dict(state or {})
        store = shared_data.__dict__.setdefault("_api_rt_results", {})
        store[function] = (result, metadata, time.time(), state)
        publish(shared_data, "rt", "result", rate_key=function, function=function,
                axes=_axes(metadata), result=_summary(result),
                state={k: _summary(v) for k, v in state.items()})
    except Exception:  # noqa: BLE001
        logger.debug("API RT-result hook failed", exc_info=True)


def _summary(value):
    summary = jsonable(value)
    text = repr(summary)
    if len(text) > RT_SUMMARY_MAX_CHARS:
        return {"__truncated__": True, "type": type(value).__name__,
                "preview": text[:RT_SUMMARY_MAX_CHARS]}
    return summary


class _ApiLogHandler(logging.Handler):
    """Forward log records at or above a level as ``log`` events."""

    def __init__(self, shared_data, level):
        super().__init__(level)
        self._shared_data = shared_data
        self._local = threading.local()

    def emit(self, record):
        # A publish that itself logs must not recurse.
        if getattr(self._local, "busy", False) or record.name.startswith(("uvicorn", "glados_pycromanager.api")):
            return
        self._local.busy = True
        try:
            publish(self._shared_data, "log", record.levelname.lower(),
                    name=record.name, message=record.getMessage()[:2000])
        except Exception:  # noqa: BLE001
            pass
        finally:
            self._local.busy = False


class Hooks:
    """The connections `install_hooks` made, so `uninstall` can undo them."""

    def __init__(self, shared_data):
        self.shared_data = shared_data
        self._connections = []
        self._log_handler = None
        self._last_warn_state = None

    # ---------------------------------------------------------------- slots

    def _on_mda_done(self, success):
        sd = self.shared_data
        cancelled = bool(getattr(sd, "_mdaCancelRequested", False))
        sd._mdaCancelRequested = False
        path = None
        try:
            from glados_pycromanager.api.ops.acquisition import last_acquisition_path
            path = last_acquisition_path(sd)
        except Exception:  # noqa: BLE001
            logger.debug("Could not resolve the finished MDA's path", exc_info=True)
        metadata_path = (getattr(sd, "mdaMetadataPaths", None) or {}).get("metadata")
        publish(sd, "mda", "finished", success=bool(success) and not cancelled,
                cancelled=cancelled, path=path, metadata_path=metadata_path,
                fiji_hyperstack=getattr(sd, "mdaFijiHyperstack", None))

    def _on_acq_mode(self, mode, on):
        publish(self.shared_data, "acq", "mode_changed", mode=mode, on=bool(on))

    # --------------------------------------------------------------- install

    def _connect(self, signal, slot, connection_type=None):
        try:
            if connection_type is None:
                signal.connect(slot)
            else:
                signal.connect(slot, connection_type)
            self._connections.append((signal, slot))
        except (AttributeError, TypeError, RuntimeError):
            logger.debug("API hook connect failed", exc_info=True)

    def install(self, log_level: str = "WARNING"):
        from PyQt5.QtCore import Qt
        sd = self.shared_data
        # Direct: these may be emitted from worker threads, and publish() is
        # thread-safe -- no need to bounce through any event loop.
        self._connect(sd.mda_acq_done_signal, self._on_mda_done, Qt.DirectConnection)
        if hasattr(sd, "acqModeChanged"):
            self._connect(sd.acqModeChanged, self._on_acq_mode, Qt.DirectConnection)
        level = str(log_level or "").upper()
        if level and level != "OFF":
            self._log_handler = _ApiLogHandler(sd, getattr(logging, level, logging.WARNING))
            logging.getLogger().addHandler(self._log_handler)
        return self

    def poll(self):
        """Called periodically by the server's poller thread.

        The warning/error overview is a nest of dicts whose change notifications
        do not all reach `Shared_data`, so it is diffed here instead.
        """
        self._publish_warning_state()

    def _publish_warning_state(self):
        try:
            info = self.shared_data.warningErrorInfoInfo
            state = {
                "errors": jsonable(list(info.get("Errors", []))),
                "warnings": jsonable(list(info.get("Warnings", []))),
                "info": jsonable(dict(info.get("Info", {}))),
            }
        except Exception:  # noqa: BLE001
            return
        if state == self._last_warn_state:
            return
        self._last_warn_state = state
        publish(self.shared_data, "status", "messages", **state)

    def uninstall(self):
        for signal, slot in self._connections:
            try:
                signal.disconnect(slot)
            except (TypeError, RuntimeError):
                pass
        self._connections.clear()
        if self._log_handler is not None:
            logging.getLogger().removeHandler(self._log_handler)
            self._log_handler = None


def install_hooks(shared_data, log_level: str = "WARNING") -> Hooks:
    return Hooks(shared_data).install(log_level)
