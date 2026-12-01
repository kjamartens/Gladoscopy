"""Bearer-token check and the runtime discovery file.

The token is required when the server binds anything other than loopback, or when
``api_config.require_token`` is set. Clients send it as ``Authorization: Bearer
<token>`` or, where headers are awkward (browser WebSockets, quick MATLAB calls),
as ``?token=<token>``.

The token lives in ``<AppData>/Glados-PycroManager/api_token`` (created on first
use) and is also written into the discovery file ``api_runtime.json`` next to it,
which only the same user can read -- the same model as Jupyter's runtime files.
"""
from __future__ import annotations

import ipaddress
import json
import logging
import os
import secrets

logger = logging.getLogger(__name__)

TOKEN_FILE = "api_token"
RUNTIME_FILE = "api_runtime.json"


def _root() -> str:
    from glados_pycromanager.io.appdata import appdata_root
    return appdata_root()


def is_loopback(host: str | None) -> bool:
    if not host:
        return False
    if host in ("localhost",):
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def load_or_create_token(root: str | None = None) -> str:
    path = os.path.join(root or _root(), TOKEN_FILE)
    try:
        with open(path, encoding="utf-8") as fh:
            token = fh.read().strip()
        if token:
            return token
    except OSError:
        pass
    token = secrets.token_urlsafe(24)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(token)
    return token


def token_matches(given: str | None, expected: str | None) -> bool:
    if not expected:
        return True
    return bool(given) and secrets.compare_digest(given, expected)


def token_from_connection(conn) -> str | None:
    """The token a request or WebSocket presented, if any."""
    auth = conn.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return conn.query_params.get("token") or None


def runtime_file_path(root: str | None = None) -> str:
    return os.path.join(root or _root(), RUNTIME_FILE)


def write_runtime_file(info: dict, root: str | None = None) -> str:
    path = runtime_file_path(root)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(info, fh, indent=2)
    os.replace(tmp, path)
    return path


def remove_runtime_file(pid: int | None = None, root: str | None = None) -> None:
    """Remove the discovery file -- only if it is still ours (`pid`)."""
    path = runtime_file_path(root)
    try:
        if pid is not None:
            with open(path, encoding="utf-8") as fh:
                if json.load(fh).get("pid") != pid:
                    return
        os.remove(path)
    except (OSError, ValueError):
        pass
