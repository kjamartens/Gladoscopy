"""External control API for a running Glados instance.

Other programs (Python, MATLAB, a web browser) drive Glados over HTTP + WebSocket:
JSON REST for commands and queries, a WebSocket (or a long-poll for clients without
one) for the events Glados pushes back, and binary endpoints for image data.

Layout:

* ``events``     -- `EventBus`, the thread-safe event ring every hook publishes into.
* ``latest``     -- `LatestFrameSlot`, the newest acquired frame.
* ``context``    -- `ApiContext`: how an endpoint reaches hardware (owner thread)
  and the GUI (napari bridge). `GuiContext` for a running app, `HeadlessContext`
  as the boilerplate for a GUI-less instance.
* ``ops/``       -- transport-free operations, one module per capability group.
* ``routes/``    -- the FastAPI routers wrapping ``ops``.
* ``server``     -- `ApiServer`, uvicorn on its own daemon thread.
* ``client``     -- the Python client (no Qt or Glados imports; copyable on its own).
* ``static/``    -- the web test console served at ``/``.

Nothing here is imported at Glados startup unless the API is enabled.
"""

API_VERSION = "1.0"
API_PREFIX = "/api/v1"
