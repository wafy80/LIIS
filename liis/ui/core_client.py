"""Client used by liis-ui to talk to liis-core exclusively via its Unix socket."""

from __future__ import annotations

import http.client
import json
import urllib.parse
from typing import Any, Optional

from liis.common.unixhttp import UnixHTTPConnection


class CoreError(Exception):
    """liis-core returned an error or could not be reached."""

    def __init__(self, message: str, status: int = 0, kind: str = "error") -> None:
        super().__init__(message)
        self.status = status
        self.kind = kind


class CoreClient:
    """JSON client for the liis-core API; the acting admin is passed in a header."""

    def __init__(self, socket_path: str, timeout: float = 1000.0) -> None:
        # Long default: deployments run pip synchronously inside the core.
        self.socket_path = socket_path
        self.timeout = timeout

    def request(self, method: str, path: str, actor: str, body: Optional[dict] = None,
                query: Optional[dict[str, Any]] = None) -> Any:
        """Send a request and return the decoded JSON body; raise :class:`CoreError`."""
        if query:
            path = f"{path}?{urllib.parse.urlencode(query)}"
        conn = UnixHTTPConnection(self.socket_path, timeout=self.timeout)
        headers = {"Accept": "application/json", "X-LIIS-User": actor or "unknown"}
        payload = None
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        try:
            conn.request(method, path, body=payload, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
            status = resp.status
        except (OSError, http.client.HTTPException) as exc:
            raise CoreError(f"liis-core is not reachable: {exc}", 503, "unreachable") from exc
        finally:
            conn.close()
        try:
            data = json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise CoreError("liis-core returned an invalid response.", status) from None
        if status >= 400:
            msg = data.get("message", "Unknown error") if isinstance(data, dict) else "Unknown error"
            kind = data.get("error", "error") if isinstance(data, dict) else "error"
            raise CoreError(msg, status, kind)
        return data
