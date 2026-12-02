"""How an API operation reaches the microscope and the GUI.

Endpoints run on FastAPI's worker threadpool -- never on the Qt GUI thread and never
on the hardware owner thread -- and follow Glados' threading invariants through
this object:

* hardware: `ctx.mil()` is `shared_data.microscope_proxy()`, so every MIL call is
  queued on the `MicroscopeService` owner thread (FIFO, frame path first) and
  blocks only the API worker;
* GUI / napari / nodz: `ctx.gui_call(fn, ...)` runs `fn` on the GUI thread through
  the `NapariBridge` and hands back its result or exception.

`GuiContext` is the running-application implementation. `HeadlessContext` is the
boilerplate for a Glados without widgets (``api/headless.py``): hardware works the
same, and operations that need the GUI raise `NeedsGui` (HTTP 501).
"""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

#: Default wait for a GUI-thread call. Generous: loading a recipe or starting an
#: MDA does real work there.
GUI_CALL_TIMEOUT_S = 30.0


class ApiError(Exception):
    """An error with an HTTP status, rendered as ``{"error", "detail"}``."""

    status = 500
    error = "internal_error"

    def __init__(self, detail: str = "", *, status: int | None = None,
                 error: str | None = None):
        super().__init__(detail)
        self.detail = detail
        if status is not None:
            self.status = status
        if error is not None:
            self.error = error


class BadRequest(ApiError):
    status, error = 400, "bad_request"


class Forbidden(ApiError):
    status, error = 403, "forbidden"


class NotFound(ApiError):
    status, error = 404, "not_found"


class Busy(ApiError):
    status, error = 409, "busy"


class NeedsGui(ApiError):
    status, error = 501, "requires_gui"

    def __init__(self, what: str = "this operation"):
        super().__init__(f"{what} needs a running Glados GUI instance")


class Unavailable(ApiError):
    status, error = 503, "unavailable"


class ApiContext:
    """Base: hardware via the owner thread, GUI calls inline."""

    has_gui = False

    def __init__(self, shared_data, bus, settings=None):
        self.shared_data = shared_data
        self.bus = bus
        self.settings = settings

    # ------------------------------------------------------------- hardware

    def mil(self, priority=None):
        """MIL-shaped facade on the owner thread (raw MIL when none runs)."""
        sd = self.shared_data
        proxy = sd.microscope_proxy(priority) if hasattr(sd, "microscope_proxy") \
            else getattr(sd, "MILcore", None)
        if proxy is None:
            raise Unavailable("no microscope backend is bound")
        return proxy

    def raw_mil(self):
        mil = getattr(self.shared_data, "MILcore", None)
        if mil is None:
            raise Unavailable("no microscope backend is bound")
        return mil

    def on_owner(self, fn, *args, label: str = "api", timeout: float | None = None):
        """Run `fn(raw_mil, *args)` as **one** job on the hardware owner thread.

        Use this when several MIL calls must not interleave with other requests
        (snap + get_image); a single call can just use `mil()`.
        """
        mil = self.raw_mil()
        service = getattr(self.shared_data, "microscope_service", None)
        if service is None or not service.running:
            return fn(mil, *args)
        kwargs = {"label": f"api.{label}"}
        if timeout is not None:
            kwargs["timeout"] = timeout
        return service.call(fn, mil, *args, **kwargs)

    # ------------------------------------------------------------------ GUI

    def require_gui(self, what: str = "this operation") -> None:
        if not self.has_gui:
            raise NeedsGui(what)

    def gui_call(self, fn, *args, timeout: float = GUI_CALL_TIMEOUT_S, **kwargs):
        return fn(*args, **kwargs)

    def gui_post(self, fn, *args, **kwargs) -> None:
        """Fire-and-forget on the GUI thread."""
        fn(*args, **kwargs)

    def viewer(self):
        self.require_gui("napari")
        viewer = getattr(self.shared_data, "napariViewer", None)
        if viewer is None:
            raise NeedsGui("napari")
        return viewer

    def flowchart(self):
        self.require_gui("the autonomous-microscopy flowchart")
        fc = getattr(self.shared_data, "nodzInstance", None)
        if fc is None:
            raise Unavailable("the autonomous-microscopy dock is not built (yet)")
        return fc

    def rt_panel(self):
        self.require_gui("the real-time-analysis panel")
        panel = getattr(self.shared_data, "rtAnalysisPanel", None)
        if panel is None:
            raise Unavailable("the real-time-analysis panel is not built (yet)")
        return panel


class GuiContext(ApiContext):
    """A running Glados: GUI work goes through the napari bridge."""

    has_gui = True

    def _bridge(self):
        from glados_pycromanager.GUI.napari_bridge import get_bridge
        return get_bridge(self.shared_data)

    def gui_call(self, fn, *args, timeout: float = GUI_CALL_TIMEOUT_S, **kwargs):
        bridge = self._bridge()
        if bridge is None:
            return fn(*args, **kwargs)
        return bridge.submit(lambda _viewer: fn(*args, **kwargs), wait=True, timeout=timeout)

    def gui_post(self, fn, *args, **kwargs) -> None:
        bridge = self._bridge()
        if bridge is None:
            fn(*args, **kwargs)
            return
        bridge.submit(lambda _viewer: fn(*args, **kwargs), wait=False)


class HeadlessContext(ApiContext):
    """Boilerplate for a Glados without a GUI: hardware only (see ``api/headless.py``).

    TODO(headless): live mode, MDA and RT analysis are built around napari
    handlers today; giving them a GUI-free path is what turns this into a full
    headless instance.
    """

    has_gui = False
