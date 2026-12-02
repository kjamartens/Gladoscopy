"""The web test console has a control for every API operation.

`console.js` lists the operations its curated tabs exercise in `CURATED`; this
fails when a route is added without a control (the generic "All endpoints" tab
would still reach it, but the curated tabs are what the console is for), and when
an operation has a request body the generic builder cannot render.
"""
import os
import re

import pytest

pytest.importorskip("fastapi")

from glados_pycromanager.api.context import HeadlessContext  # noqa: E402
from glados_pycromanager.api.events import EventBus  # noqa: E402
from glados_pycromanager.api.server import STATIC_DIR, ApiSettings, create_app  # noqa: E402


def _curated():
    with open(os.path.join(STATIC_DIR, "console.js"), encoding="utf-8") as fh:
        text = fh.read()
    block = re.search(r"export const CURATED = \[(.*?)\];", text, re.S).group(1)
    return set(re.findall(r'"([A-Z]+ [^"]+)"', block))


def _operations():
    from types import SimpleNamespace

    from fastapi.routing import APIRoute, APIWebSocketRoute

    from glados_pycromanager.api.latest import LatestFrameSlot
    shared = SimpleNamespace(latest_frame=LatestFrameSlot())
    app = create_app(HeadlessContext(shared, EventBus()), ApiSettings(token="t"))
    from glados_pycromanager.api.routes import build_routers
    ops = set()
    for router in build_routers(HeadlessContext(shared, EventBus()), ApiSettings(token="t")):
        for route in router.routes:
            if isinstance(route, APIRoute):
                ops |= {f"{m} {route.path}" for m in route.methods if m != "HEAD"}
            elif isinstance(route, APIWebSocketRoute):
                ops.add(f"WS {route.path}")
    return ops, app


def test_every_operation_has_a_curated_control():
    ops, _ = _operations()
    missing = sorted(ops - _curated())
    assert not missing, f"no web-console control for: {missing}"


def test_curated_list_names_no_stale_operations():
    ops, _ = _operations()
    stale = sorted(_curated() - ops)
    assert not stale, f"CURATED lists operations that no longer exist: {stale}"


def test_generic_builder_can_render_every_request_body():
    _, app = _operations()
    for path, item in app.openapi()["paths"].items():
        for method, op in item.items():
            content = (op.get("requestBody") or {}).get("content", {})
            assert not content or {"application/json", "application/octet-stream"} & set(content), \
                (method, path, list(content))
