"""The API server: a FastAPI app served by uvicorn on its own daemon thread.

`ApiServer.start()` binds the socket itself, synchronously, so a port that is
already taken fails right there (uvicorn would otherwise `sys.exit` inside its
thread, silently). It then runs uvicorn with its own asyncio loop; `stop()` asks
it to exit and joins.

Security model (see ``auth.py``):

* bound to loopback by default; any other bind address requires the token;
* the ``Host`` header must name this server (DNS-rebinding guard);
* a request from a *browser page of another origin* needs the token (or an
  allow-listed origin) even on localhost, so an arbitrary website cannot drive
  the microscope through the user's browser;
* ``/`` (the web console), ``/static``, ``/docs`` and ``/openapi.json`` are
  served without a token -- the console then asks for it when needed.
"""
from __future__ import annotations

import dataclasses
import logging
import os
import socket
import threading
import time

from glados_pycromanager.api import API_PREFIX, API_VERSION
from glados_pycromanager.api.auth import is_loopback, token_from_connection, token_matches

logger = logging.getLogger(__name__)

STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")
#: Paths that never need the token (still subject to the Host check).
PUBLIC_PREFIXES = ("/static/", "/docs", "/redoc", "/openapi.json", "/favicon.ico")
PUBLIC_PATHS = ("/", f"{API_PREFIX}/ping")

#: How often the poller thread runs `Hooks.poll` (warning/error overview diff).
POLL_INTERVAL_S = 0.5


@dataclasses.dataclass
class ApiSettings:
    host: str = "127.0.0.1"
    port: int = 8765
    require_token: bool = False
    token: str | None = None
    allowed_origins: tuple = ()
    allow_exec: bool = False
    frame_event_max_hz: float = 5.0
    rt_event_max_hz: float = 5.0
    log_event_level: str = "WARNING"

    @property
    def token_required(self) -> bool:
        return self.require_token or not is_loopback(self.host)

    @classmethod
    def from_config(cls, api_config, **overrides) -> ApiSettings:
        def _bool(v):
            return v.strip().lower() in ("true", "1", "yes") if isinstance(v, str) else bool(v)

        origins = tuple(o.strip().rstrip("/") for o in str(getattr(api_config, "allowed_origins", "") or "").split(",")
                        if o.strip())
        values = dict(
            host=str(getattr(api_config, "host", "127.0.0.1") or "127.0.0.1"),
            port=int(getattr(api_config, "port", 8765)),
            require_token=_bool(getattr(api_config, "require_token", False)),
            allowed_origins=origins,
            allow_exec=_bool(getattr(api_config, "allow_exec", False)),
            frame_event_max_hz=float(getattr(api_config, "frame_event_max_hz", 5.0)),
            rt_event_max_hz=float(getattr(api_config, "rt_event_max_hz", 5.0)),
            log_event_level=str(getattr(api_config, "log_event_level", "WARNING")),
        )
        values.update({k: v for k, v in overrides.items() if v is not None})
        return cls(**values)


# ------------------------------------------------------------- middleware


def _host_name(host_header: str) -> str:
    host = host_header.strip()
    if host.startswith("["):
        return host[1:host.find("]")] if "]" in host else host
    return host.rsplit(":", 1)[0] if host.count(":") == 1 else host


class GuardMiddleware:
    """Host check, cross-origin check and token check, for HTTP and WebSocket."""

    def __init__(self, app, settings: ApiSettings):
        self.app = app
        self.settings = settings

    def _own_origins(self, host_header: str) -> set:
        port = self.settings.port
        names = {"localhost", "127.0.0.1", "[::1]"}
        if host_header:
            names.add(host_header.rsplit(":", 1)[0] if host_header.count(":") == 1 else host_header)
        out = set()
        for n in names:
            out.add(f"http://{n}:{port}")
            out.add(f"http://{n}")
        if host_header:
            out.add(f"http://{host_header}")
        return out

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        from starlette.requests import HTTPConnection
        conn = HTTPConnection(scope)
        path = scope.get("path", "")
        host_header = conn.headers.get("host", "")
        reason = None

        if is_loopback(self.settings.host) and not is_loopback(_host_name(host_header)):
            reason = f"Host {host_header!r} is not this server"
        origin = conn.headers.get("origin")
        if origin:
            origin = origin.rstrip("/")
        cross_origin = bool(origin) and origin not in self._own_origins(host_header) \
            and origin not in self.settings.allowed_origins
        public = path in PUBLIC_PATHS or path.startswith(PUBLIC_PREFIXES)
        if reason is None and not public:
            needs_token = self.settings.token_required or cross_origin
            if needs_token and not token_matches(token_from_connection(conn), self.settings.token):
                reason = ("this request needs the API token"
                          + (" (cross-origin requests always do)" if cross_origin else ""))
        if reason is None:
            return await self.app(scope, receive, send)

        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008, "reason": reason[:120]})
            return
        import json
        body = json.dumps({"error": "forbidden" if "Host" in reason else "unauthorized",
                           "detail": reason}).encode()
        status = 403 if "Host" in reason else 401
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", b"application/json"),
                                (b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body})


# -------------------------------------------------------------------- app


def create_app(ctx, settings: ApiSettings):
    from fastapi import FastAPI, Request
    from fastapi.middleware.cors import CORSMiddleware
    from fastapi.responses import FileResponse, JSONResponse
    from fastapi.staticfiles import StaticFiles

    from glados_pycromanager.api.context import ApiError
    from glados_pycromanager.api.routes import build_routers

    app = FastAPI(
        title="Glados external API",
        version=API_VERSION,
        description=("Control a running Glados (Micro-Manager + napari) instance: hardware, "
                     "live mode, MDAs, autonomous recipes, real-time analysis and napari layers. "
                     "Events: `WS /api/v1/events` or long-poll `GET /api/v1/events`. "
                     "Web test console: `/`."),
    )
    app.state.ctx = ctx
    app.state.settings = settings

    @app.exception_handler(ApiError)
    async def _api_error(_request: Request, exc: ApiError):
        return JSONResponse({"error": exc.error, "detail": exc.detail}, status_code=exc.status)

    @app.exception_handler(TimeoutError)
    async def _timeout(_request: Request, exc: TimeoutError):
        return JSONResponse({"error": "timeout", "detail": str(exc) or "timed out"}, status_code=504)

    @app.exception_handler(Exception)
    async def _unexpected(request: Request, exc: Exception):
        from glados_pycromanager.Core.microscope_service import ServiceStopped
        if isinstance(exc, ServiceStopped):
            return JSONResponse({"error": "unavailable", "detail": str(exc)}, status_code=503)
        logger.exception("API %s %s failed", request.method, request.url.path)
        return JSONResponse({"error": type(exc).__name__, "detail": str(exc)}, status_code=500)

    @app.middleware("http")
    async def _seq_header(request: Request, call_next):
        # The event seq *before* this request ran: a client that waits for the
        # event a command causes (mda.finished after POST /mda) resumes from it,
        # so even an event published while the command was running is not missed.
        seq = ctx.bus.last_seq if ctx.bus is not None else 0
        response = await call_next(request)
        response.headers["X-Glados-Seq"] = str(seq)
        return response

    for router in build_routers(ctx, settings):
        app.include_router(router, prefix=API_PREFIX)

    if os.path.isdir(STATIC_DIR):
        app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

        @app.get("/", include_in_schema=False)
        def _console():
            return FileResponse(os.path.join(STATIC_DIR, "index.html"),
                                headers={"Cache-Control": "no-cache"})

    app.add_middleware(GuardMiddleware, settings=settings)
    # Outermost: answers CORS preflights. Whether a cross-origin request is then
    # *allowed* is GuardMiddleware's call (token or allow-listed origin).
    app.add_middleware(
        CORSMiddleware, allow_origin_regex=".*", allow_methods=["*"], allow_headers=["*"],
        expose_headers=["X-Glados-Shape", "X-Glados-Dtype", "X-Glados-Frame", "X-Glados-Seq"],
    )
    return app


# ----------------------------------------------------------------- server


def _bind(host: str, port: int) -> socket.socket:
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):  # Windows: refuse to share a port
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    else:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind((host, port))
    except OSError:
        sock.close()
        raise
    sock.listen(128)
    sock.set_inheritable(True)
    return sock


class ApiServer:
    """uvicorn on a daemon thread, plus the hook poller."""

    def __init__(self, ctx, settings: ApiSettings):
        self.ctx = ctx
        self.settings = settings
        self._server = None
        self._thread = None
        self._sock = None
        self._poller = None
        self._stop_poll = threading.Event()
        self.hooks = None

    @property
    def port(self) -> int:
        return self._sock.getsockname()[1] if self._sock is not None else self.settings.port

    @property
    def url(self) -> str:
        host = self.settings.host
        if host in ("0.0.0.0", "::", ""):
            host = "127.0.0.1"
        if ":" in host:
            host = f"[{host}]"
        return f"http://{host}:{self.port}"

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self, timeout: float = 10.0) -> ApiServer:
        import uvicorn

        self._sock = _bind(self.settings.host, self.settings.port)
        self.settings.port = self.port  # resolves port 0 (tests)
        app = create_app(self.ctx, self.settings)
        config = uvicorn.Config(app, log_level="warning", access_log=False, lifespan="off",
                                ws="websockets-sansio", timeout_graceful_shutdown=2)
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(target=self._run, name="GladosApiServer", daemon=True)
        self._thread.start()
        deadline = time.monotonic() + timeout
        while not self._server.started:
            if not self._thread.is_alive():
                raise RuntimeError("the API server thread exited during startup")
            if time.monotonic() > deadline:
                raise TimeoutError("the API server did not start in time")
            time.sleep(0.01)
        self._stop_poll.clear()
        self._poller = threading.Thread(target=self._poll_loop, name="GladosApiPoller", daemon=True)
        self._poller.start()
        logger.info("External API listening on %s (token %s)", self.url,
                    "required" if self.settings.token_required else "for cross-origin only")
        return self

    def _run(self):
        try:
            self._server.run(sockets=[self._sock])
        except BaseException:  # noqa: BLE001 -- includes uvicorn's SystemExit
            logger.exception("The API server stopped unexpectedly")

    def _poll_loop(self):
        while not self._stop_poll.wait(POLL_INTERVAL_S):
            hooks = self.hooks
            if hooks is not None:
                try:
                    hooks.poll()
                except Exception:  # noqa: BLE001
                    logger.debug("API hook poll failed", exc_info=True)

    def stop(self, timeout: float = 5.0) -> None:
        self._stop_poll.set()
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout)
            if self._thread.is_alive():
                self._server.force_exit = True
                self._thread.join(1.0)
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
        self._thread = None
