"""NGINX Unit control API client.

Only granular updates are performed (PUT/DELETE on specific config paths);
the full ``/config`` document is never overwritten.

Binding model
-------------
* Port / IP bindings:   ``/config/listeners/<addr>`` -> ``{"pass": "applications/<app>"}``
* Hostname bindings:    ``/config/listeners/<addr>`` -> ``{"pass": "routes/liis-<port>"}``
  and ``/config/routes/liis-<port>/<n>`` holds one step per host, each matched
  on ``match.host`` and passing to ``applications/<app>``. Steps are
  addressed by index, so we always re-read the array and edit single elements.
"""

from __future__ import annotations

import logging
import urllib.parse
from typing import Any, Optional

from liis.common.unixhttp import UnixHTTPError, request_json

log = logging.getLogger("liis.core.unit")


class UnitError(Exception):
    """Error reported by Unit or while talking to it."""

    def __init__(self, message: str, status: int = 0, detail: Any = None) -> None:
        super().__init__(message)
        self.status = status
        self.detail = detail


def _q(segment: str) -> str:
    """Percent-encode a single URL path segment (listener addresses contain ':' and '*')."""
    return urllib.parse.quote(segment, safe="")


class UnitClient:
    """Client for the Unit JSON control API on a Unix socket."""

    def __init__(self, socket_path: str, timeout: float = 15.0) -> None:
        self.socket_path = socket_path
        self.timeout = timeout

    # -- low level -------------------------------------------------------
    def _call(self, method: str, path: str, body: Optional[Any] = None, ok_404: bool = False) -> Any:
        try:
            status, data = request_json(self.socket_path, method, path, body, self.timeout)
        except UnixHTTPError as exc:
            raise UnitError(f"Cannot reach NGINX Unit control socket: {exc}") from exc
        if status == 404 and ok_404:
            return None
        if status >= 400:
            msg = ""
            detail = None
            if isinstance(data, dict):
                msg = str(data.get("error", ""))
                detail = data.get("detail")
            raise UnitError(
                f"Unit {method} {path} failed ({status}): {msg} {detail or ''}".strip(),
                status=status,
                detail=data,
            )
        return data

    def get_config(self, path: str = "") -> Any:
        """GET ``/config<path>``; returns ``None`` if the path does not exist."""
        return self._call("GET", f"/config{path}", ok_404=True)

    def get_status(self, path: str = "") -> Any:
        """GET ``/status<path>``."""
        return self._call("GET", f"/status{path}", ok_404=True)

    def ping(self) -> bool:
        """Return True if Unit answers on its control socket."""
        try:
            self._call("GET", "/config")
            return True
        except UnitError:
            return False

    # -- applications ----------------------------------------------------
    def put_application(self, name: str, definition: dict[str, Any]) -> None:
        """Create or replace ``/config/applications/<name>``."""
        self._ensure_collection("/config/applications")
        self._call("PUT", f"/config/applications/{_q(name)}", definition)

    def delete_application(self, name: str) -> None:
        """Delete ``/config/applications/<name>`` (404 ignored)."""
        self._call("DELETE", f"/config/applications/{_q(name)}", ok_404=True)

    def get_application(self, name: str) -> Optional[dict[str, Any]]:
        """Return the application config or ``None``."""
        return self.get_config(f"/applications/{_q(name)}")

    def list_applications(self) -> dict[str, Any]:
        """Return all applications currently configured in Unit."""
        return self.get_config("/applications") or {}

    def restart_application(self, name: str) -> None:
        """Gracefully restart all processes of an application."""
        self._call("GET", f"/control/applications/{_q(name)}/restart")

    def application_status(self, name: str) -> Optional[dict[str, Any]]:
        """Return Unit's status object for the application (processes, requests)."""
        return self.get_status(f"/applications/{_q(name)}")

    # -- listeners / routes ---------------------------------------------
    def list_listeners(self) -> dict[str, Any]:
        """Return all configured listeners."""
        return self.get_config("/listeners") or {}

    def put_listener(self, listener: str, target: str) -> None:
        """Create or replace ``/config/listeners/<listener>`` passing to ``target``."""
        self._ensure_collection("/config/listeners")
        self._call("PUT", f"/config/listeners/{_q(listener)}", {"pass": target})

    def delete_listener(self, listener: str) -> None:
        """Delete a listener (404 ignored)."""
        self._call("DELETE", f"/config/listeners/{_q(listener)}", ok_404=True)

    def get_routes(self, route_name: str) -> Optional[list[dict[str, Any]]]:
        """Return the route step array for ``route_name``."""
        data = self.get_config(f"/routes/{_q(route_name)}")
        return data if isinstance(data, list) else None

    def add_host_route(self, route_name: str, host: str, app: str) -> None:
        """Append (or replace) the step for ``host`` in route ``route_name``.

        Creates the route array if absent. Only single array elements are touched.
        """
        step = {"match": {"host": host}, "action": {"pass": f"applications/{app}"}}
        self._ensure_collection("/config/routes")
        steps = self.get_routes(route_name)
        if steps is None:
            self._call("PUT", f"/config/routes/{_q(route_name)}", [step])
            return
        idx = self._find_host_step(steps, host)
        if idx is not None:
            self._call("PUT", f"/config/routes/{_q(route_name)}/{idx}", step)
        else:
            self._call("POST", f"/config/routes/{_q(route_name)}", step)

    def remove_host_route(self, route_name: str, host: str) -> bool:
        """Remove the step for ``host``; return True if the route is now empty."""
        steps = self.get_routes(route_name)
        if steps is None:
            return True
        idx = self._find_host_step(steps, host)
        if idx is not None:
            self._call("DELETE", f"/config/routes/{_q(route_name)}/{idx}", ok_404=True)
            steps.pop(idx)
        return len(steps) == 0

    def delete_route(self, route_name: str) -> None:
        """Delete a whole named route (404 ignored)."""
        self._call("DELETE", f"/config/routes/{_q(route_name)}", ok_404=True)

    @staticmethod
    def _find_host_step(steps: list[dict[str, Any]], host: str) -> Optional[int]:
        for i, step in enumerate(steps):
            match = step.get("match") if isinstance(step, dict) else None
            if isinstance(match, dict) and match.get("host") == host:
                return i
        return None

    def _ensure_collection(self, path: str) -> None:
        """Make sure a top-level config object (applications/listeners/routes) exists.

        A fresh Unit has ``{"listeners": {}, "applications": {}}`` but ``routes``
        may be absent. We create an empty *object* (named routes) with a granular
        PUT. If ``routes`` already exists as an unnamed array, LIIS refuses to
        mix styles and the error from Unit is surfaced.
        """
        if self._call("GET", path, ok_404=True) is None:
            self._call("PUT", path, {})


def build_application(
    path: str,
    venv: str,
    module: str,
    callable_name: str,
    user: str,
    workers: int,
    idle_timeout: int,
    python_type: str = "python",
) -> dict[str, Any]:
    """Build a Unit Python application object with dynamic process management.

    ``spare`` is 0 so no process runs until the first request (on-demand start);
    processes above ``spare`` are stopped after ``idle_timeout`` seconds.
    """
    return {
        "type": python_type,
        "path": path,
        "home": venv,
        "module": module,
        "callable": callable_name,
        "user": user,
        "processes": {"max": workers, "spare": 0, "idle_timeout": idle_timeout},
    }
