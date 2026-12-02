"""Start and stop the external API for a `Shared_data`.

`start_api` is what ``GUI_napari.main`` calls on startup-ready (and
``api/headless.py`` for the headless boilerplate). It wires everything in order:
event bus -> ``shared_data.api_events`` (switches the hooks on) -> hooks ->
server -> discovery file. `stop_api` undoes it in reverse.
"""
from __future__ import annotations

import logging
import os

from glados_pycromanager.api import API_VERSION

logger = logging.getLogger(__name__)


def start_api(shared_data, *, has_gui: bool = True, port: int | None = None,
              host: str | None = None, write_runtime_file: bool = True):
    """Start serving; returns the running `ApiServer`. Raises OSError if the port is taken."""
    from glados_pycromanager.api.auth import load_or_create_token
    from glados_pycromanager.api.context import GuiContext, HeadlessContext
    from glados_pycromanager.api.events import EventBus
    from glados_pycromanager.api.hooks import install_hooks
    from glados_pycromanager.api.server import ApiServer, ApiSettings

    existing = getattr(shared_data, "api_server", None)
    if existing is not None and existing.running:
        return existing

    settings = ApiSettings.from_config(shared_data.config.api_config, port=port, host=host)
    settings.token = load_or_create_token()
    bus = EventBus(rate_limits_hz={"frame": settings.frame_event_max_hz,
                                   "rt.result": settings.rt_event_max_hz})
    ctx = (GuiContext if has_gui else HeadlessContext)(shared_data, bus, settings)
    if has_gui:
        # Create the bridge here, on the GUI thread: its first creation is unlocked.
        from glados_pycromanager.GUI.napari_bridge import get_bridge
        get_bridge(shared_data)

    server = ApiServer(ctx, settings)
    shared_data.api_events = bus
    try:
        server.hooks = install_hooks(shared_data, settings.log_event_level)
        server.start()
    except BaseException:
        shared_data.api_events = None
        if server.hooks is not None:
            server.hooks.uninstall()
        raise
    shared_data.api_server = server
    if write_runtime_file:
        from glados_pycromanager.api.auth import write_runtime_file as _write
        try:
            _write({"url": server.url, "host": settings.host, "port": server.port,
                    "pid": os.getpid(), "token_required": settings.token_required,
                    "token": settings.token, "version": API_VERSION, "has_gui": has_gui})
        except OSError:
            logger.warning("Could not write the API discovery file", exc_info=True)
    bus.publish("api", "started", {"url": server.url})
    return server


def stop_api(shared_data, timeout: float = 3.0) -> None:
    server = getattr(shared_data, "api_server", None)
    if server is None:
        return
    try:
        bus = shared_data.api_events
        if bus is not None:
            bus.publish("api", "stopping", {})
        if server.hooks is not None:
            server.hooks.uninstall()
        server.stop(timeout)
    finally:
        shared_data.api_events = None
        shared_data.api_server = None
        from glados_pycromanager.api.auth import remove_runtime_file
        remove_runtime_file(os.getpid())
