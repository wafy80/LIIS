"""liis-core HTTP server on a Unix socket (stdlib ``http.server`` only).

SECURITY: access to the core socket is equivalent to root on the host. The
socket is created with mode 0770 and group ``liis-admins``; only trusted
processes (liis-ui, liisctl run by an administrator) may be members.
"""

from __future__ import annotations

import grp
import json
import logging
import os
import re
import signal
import socket
import socketserver
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import parse_qs, urlsplit

from liis.common.config import Config, load_config
from liis.common.db import Database, utcnow
from liis.common.logging_setup import setup_logging
from liis.common.passwords import WeakPassword, check_policy, hash_password, verify_password
from liis.common.validation import ValidationError, validate_username
from liis.core.service import Conflict, CoreService, NotFound, OperationFailed
from liis.core.unit_client import UnitClient, UnitError

log = logging.getLogger("liis.core.server")

MAX_BODY = 64 * 1024
ACTOR_RE = re.compile(r"^[A-Za-z0-9_.@-]{1,64}$")


class Route:
    """A route: HTTP method + compiled path regex + handler."""

    def __init__(self, method: str, pattern: str, handler: Callable[..., Any]) -> None:
        self.method = method
        self.regex = re.compile("^" + pattern + "$")
        self.handler = handler


class _UnixHTTPServer(socketserver.ThreadingMixIn, HTTPServer):
    """Threaded HTTP server bound to an ``AF_UNIX`` socket."""

    address_family = socket.AF_UNIX
    daemon_threads = True
    request_queue_size = 32

    def server_bind(self) -> None:
        path = self.server_address
        if isinstance(path, str) and os.path.exists(path):
            os.unlink(path)
        self.socket.bind(path)
        self.server_name = "liis-core"
        self.server_port = 0

    def get_request(self) -> tuple[socket.socket, Any]:
        sock, _ = self.socket.accept()
        return sock, ("unix", 0)


def make_handler(app: "CoreApp") -> type[BaseHTTPRequestHandler]:
    """Create a request handler class bound to ``app``."""

    class Handler(BaseHTTPRequestHandler):
        server_version = "liis-core"
        sys_version = ""
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:  # route to logging
            log.info("%s", fmt % args)

        def _send(self, status: int, payload: Any) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            if length < 0 or length > MAX_BODY:
                raise ValidationError("Request body too large.")
            if length == 0:
                return {}
            try:
                data = json.loads(self.rfile.read(length).decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise ValidationError("Request body is not valid JSON.") from None
            if not isinstance(data, dict):
                raise ValidationError("JSON body must be an object.")
            return data

        def _dispatch(self, method: str) -> None:
            parts = urlsplit(self.path)
            query = {k: v[0] for k, v in parse_qs(parts.query).items()}
            try:
                for route in app.routes:
                    m = route.regex.match(parts.path)
                    if m and route.method == method:
                        body = self._read_json() if method in ("POST", "PUT", "DELETE", "PATCH") else {}
                        actor = self.headers.get("X-LIIS-User", "unknown")
                        if not ACTOR_RE.fullmatch(actor):
                            actor = "unknown"
                        result = route.handler(m.groupdict(), body, query, actor)
                        self._send(200, result)
                        return
                self._send(404, {"error": "not_found", "message": "Unknown endpoint."})
            except ValidationError as exc:
                self._send(400, {"error": "validation", "message": str(exc)})
            except NotFound as exc:
                self._send(404, {"error": "not_found", "message": str(exc)})
            except Conflict as exc:
                self._send(409, {"error": "conflict", "message": str(exc)})
            except (OperationFailed, UnitError) as exc:
                self._send(502, {"error": "operation_failed", "message": str(exc)})
            except WeakPassword as exc:
                self._send(400, {"error": "validation", "message": str(exc)})
            except Exception:  # noqa: BLE001 - last-resort handler, details only in log
                log.exception("Unhandled error on %s %s", method, self.path)
                self._send(500, {"error": "internal", "message": "Internal error; see liis-core log."})

        def do_GET(self) -> None:  # noqa: N802
            self._dispatch("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._dispatch("POST")

        def do_PUT(self) -> None:  # noqa: N802
            self._dispatch("PUT")

        def do_DELETE(self) -> None:  # noqa: N802
            self._dispatch("DELETE")

    return Handler


class CoreApp:
    """Routing table + request handlers calling :class:`CoreService`."""

    def __init__(self, cfg: Config, db: Database, service: CoreService) -> None:
        self.cfg = cfg
        self.db = db
        self.svc = service
        n = r"(?P<name>[a-z0-9-]{1,32})"
        self.routes: list[Route] = [
            Route("GET", r"/v1/status", self.h_status),
            Route("GET", r"/v1/apps", lambda g, b, q, a: self.svc.list_apps()),
            Route("POST", r"/v1/apps", lambda g, b, q, a: self.svc.create_app(b, a)),
            Route("GET", rf"/v1/apps/{n}", lambda g, b, q, a: self.svc.get_app(g["name"])),
            Route("PUT", rf"/v1/apps/{n}", lambda g, b, q, a: self.svc.update_app(g["name"], b, a)),
            Route("DELETE", rf"/v1/apps/{n}", self.h_remove),
            Route("POST", rf"/v1/apps/{n}/start", lambda g, b, q, a: self.svc.start_app(g["name"], a)),
            Route("POST", rf"/v1/apps/{n}/stop", lambda g, b, q, a: self.svc.stop_app(g["name"], a)),
            Route("POST", rf"/v1/apps/{n}/recycle", lambda g, b, q, a: self.svc.recycle_app(g["name"], a)),
            Route("GET", rf"/v1/apps/{n}/logs", self.h_logs),
            Route("POST", r"/v1/bulk", self.h_bulk),
            Route("GET", r"/v1/reconcile", lambda g, b, q, a: self.svc.reconcile()),
            Route("GET", r"/v1/audit", self.h_audit),
            Route("POST", r"/v1/audit", self.h_audit_post),
            Route("POST", r"/v1/auth/verify", self.h_auth_verify),
            Route("POST", r"/v1/admins", self.h_admin_create),
            Route("GET", r"/v1/admins", self.h_admin_list),
        ]

    # -- handlers --------------------------------------------------------
    def h_status(self, g: dict, b: dict, q: dict, actor: str) -> dict[str, Any]:
        return self.svc.status()

    def h_remove(self, g: dict, b: dict, q: dict, actor: str) -> dict[str, Any]:
        return self.svc.remove_app(g["name"], bool(b.get("delete_user")), bool(b.get("delete_venv")), actor)

    def h_logs(self, g: dict, b: dict, q: dict, actor: str) -> dict[str, Any]:
        kind = q.get("kind", "all")
        if kind not in ("all", "deploy", "unit"):
            raise ValidationError("kind must be all, deploy or unit.")
        return self.svc.get_logs(g["name"], kind, q.get("lines", "200"))  # type: ignore[arg-type]

    def h_bulk(self, g: dict, b: dict, q: dict, actor: str) -> dict[str, Any]:
        return self.svc.bulk_action(str(b.get("action")), str(b.get("scope")), b.get("group"), actor)

    def h_audit(self, g: dict, b: dict, q: dict, actor: str) -> dict[str, Any]:
        return {"entries": self.svc.get_audit(q.get("limit", "100"), q.get("offset", "0"))}  # type: ignore[arg-type]

    def h_audit_post(self, g: dict, b: dict, q: dict, actor: str) -> dict[str, Any]:
        self.svc.record_audit(actor, str(b.get("action", "")), str(b.get("target", "-")),
                              str(b.get("outcome", "")), str(b.get("detail", "")))
        return {"ok": True}

    def h_auth_verify(self, g: dict, b: dict, q: dict, actor: str) -> dict[str, Any]:
        """Verify admin credentials for the UI. Never logs the password."""
        username = str(b.get("username", ""))
        password = str(b.get("password", ""))
        row = None
        if len(username) <= 64 and len(password) <= 256:
            row = self.db.query_one("SELECT * FROM admin_users WHERE username=?", (username,))
        ok = verify_password(password, row["password_hash"] if row else None)
        if ok and row:
            self.db.execute("UPDATE admin_users SET last_login_at=? WHERE id=?", (utcnow(), row["id"]))
            return {"ok": True, "username": row["username"]}
        return {"ok": False}

    def h_admin_create(self, g: dict, b: dict, q: dict, actor: str) -> dict[str, Any]:
        username = validate_username(b.get("username"))
        password = str(b.get("password", ""))
        check_policy(password)
        if self.db.query_one("SELECT 1 FROM admin_users WHERE username=?", (username,)):
            self.db.audit(actor, "admin.create", username, "failure", "exists")
            raise Conflict(f"Admin user '{username}' already exists.")
        self.db.execute(
            "INSERT INTO admin_users (username, password_hash, created_at) VALUES (?,?,?)",
            (username, hash_password(password), utcnow()),
        )
        self.db.audit(actor, "admin.create", username, "success")
        return {"created": username}

    def h_admin_list(self, g: dict, b: dict, q: dict, actor: str) -> dict[str, Any]:
        rows = self.db.query("SELECT username, created_at, last_login_at FROM admin_users ORDER BY username")
        return {"admins": [dict(r) for r in rows]}


def _bind_socket(cfg: Config, server: _UnixHTTPServer) -> None:
    """Apply 0770 + group ownership to the listening socket."""
    path = cfg.core_socket
    try:
        gid = grp.getgrnam(cfg.core_socket_group).gr_gid
    except KeyError:
        log.error("Group %s does not exist; refusing to start.", cfg.core_socket_group)
        raise SystemExit(1) from None
    os.chown(path, 0, gid)
    os.chmod(path, 0o770)


def main(argv: Optional[list[str]] = None) -> int:
    """Entry point of ``liis-core``."""
    cfg = load_config()
    setup_logging("liis", cfg.log_dir, "core.log")
    if os.geteuid() != 0:
        log.error("liis-core must run as root.")
        return 1
    Path(cfg.core_socket).parent.mkdir(parents=True, exist_ok=True)
    Path(cfg.db_path).parent.mkdir(parents=True, exist_ok=True)
    cfg.apps_venv_root.mkdir(parents=True, exist_ok=True)
    # Unit runs apps as their dedicated users, which must be able to traverse the
    # state directory and the venv root to reach their virtualenv (the DB itself
    # is 0600). Enforce it on every start so existing installs are repaired too.
    os.chmod(Path(cfg.db_path).parent, 0o711)
    os.chmod(cfg.apps_venv_root, 0o755)

    old_umask = os.umask(0o077)
    try:
        db = Database(cfg.db_path)
        db.init_schema()
    finally:
        os.umask(old_umask)
    os.chmod(cfg.db_path, 0o600)

    service = CoreService(cfg, db, UnitClient(cfg.unit_socket, cfg.unit_timeout))
    app = CoreApp(cfg, db, service)

    old_umask = os.umask(0o077)  # socket created restrictive, then chmod'ed to 0770
    try:
        server = _UnixHTTPServer(cfg.core_socket, make_handler(app))
    finally:
        os.umask(old_umask)
    _bind_socket(cfg, server)
    log.info("liis-core listening on %s", cfg.core_socket)

    def _stop(signum: int, frame: Any) -> None:
        log.info("Signal %s received, shutting down.", signum)
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    try:
        server.serve_forever()
    finally:
        server.server_close()
        try:
            os.unlink(cfg.core_socket)
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
