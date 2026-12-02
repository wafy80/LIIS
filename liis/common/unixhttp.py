"""Minimal HTTP/1.1 client over a Unix domain socket (stdlib only)."""

from __future__ import annotations

import http.client
import json
import socket
from typing import Any, Optional


class UnixHTTPConnection(http.client.HTTPConnection):
    """``http.client`` connection that talks to an ``AF_UNIX`` socket."""

    def __init__(self, socket_path: str, timeout: float = 15.0) -> None:
        super().__init__("localhost", timeout=timeout)
        self.socket_path = socket_path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self.socket_path)
        self.sock = sock


class UnixHTTPError(Exception):
    """Transport-level failure (socket missing, refused, timeout, bad JSON)."""


def request_json(
    socket_path: str,
    method: str,
    path: str,
    body: Optional[Any] = None,
    timeout: float = 15.0,
) -> tuple[int, Any]:
    """Send a JSON request and return ``(status_code, parsed_json_or_None)``.

    Raises :class:`UnixHTTPError` for transport problems.
    """
    conn = UnixHTTPConnection(socket_path, timeout=timeout)
    headers = {"Accept": "application/json"}
    payload: Optional[bytes] = None
    if body is not None:
        payload = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    try:
        conn.request(method, path, body=payload, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        status = resp.status
    except (OSError, http.client.HTTPException) as exc:
        raise UnixHTTPError(f"{type(exc).__name__}: {exc}") from exc
    finally:
        conn.close()
    if not raw:
        return status, None
    try:
        return status, json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise UnixHTTPError(f"Invalid JSON in response: {exc}") from exc
