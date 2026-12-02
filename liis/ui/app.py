"""liis-ui Flask application factory and routes.

The UI never touches privileged resources: it validates input (layer 1) and
forwards requests to liis-core (layer 2 re-validates) over the Unix socket.
"""

from __future__ import annotations

import hmac
import logging
import os
import secrets
import threading
import time
from collections import defaultdict, deque
from datetime import timedelta
from functools import wraps
from pathlib import Path
from typing import Any, Callable, Optional

from flask import (
    Flask, abort, flash, jsonify, redirect, render_template, request, session, url_for,
)

from liis.common.config import Config, load_config
from liis.common.logging_setup import setup_logging
from liis.common.validation import (
    ValidationError, validate_app_name, validate_binding, validate_group_name, validate_int,
)
from liis.ui.core_client import CoreClient, CoreError

log = logging.getLogger("liis.ui")


class RateLimiter:
    """In-memory sliding-window limiter for failed logins (per IP and per username).

    Note: state is per Gunicorn worker; the UI is therefore run with a single
    worker process (threads for concurrency) so limits are authoritative.
    """

    def __init__(self, max_attempts: int, window: int) -> None:
        self.max_attempts = max_attempts
        self.window = window
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def _prune(self, key: str, now: float) -> deque[float]:
        q = self._hits[key]
        while q and now - q[0] > self.window:
            q.popleft()
        return q

    def blocked(self, *keys: str) -> int:
        """Return seconds until unblocked (0 if not blocked)."""
        now = time.time()
        with self._lock:
            wait = 0
            for k in keys:
                q = self._prune(k, now)
                if len(q) >= self.max_attempts:
                    wait = max(wait, int(self.window - (now - q[0])) + 1)
            return wait

    def fail(self, *keys: str) -> None:
        """Record a failed attempt for each key."""
        now = time.time()
        with self._lock:
            for k in keys:
                self._prune(k, now).append(now)

    def reset(self, *keys: str) -> None:
        """Clear counters after a successful login."""
        with self._lock:
            for k in keys:
                self._hits.pop(k, None)


def _load_secret_key(path: str) -> bytes:
    """Load (or create with 0600) the persistent session signing key."""
    p = Path(path)
    try:
        return p.read_bytes()
    except FileNotFoundError:
        key = secrets.token_bytes(32)
        try:
            fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write(key)
            return key
        except OSError:
            log.warning("Cannot persist secret key at %s; using an ephemeral key.", path)
            return key


def create_app(cfg: Optional[Config] = None, core: Optional[CoreClient] = None) -> Flask:
    """Application factory."""
    cfg = cfg or load_config()
    setup_logging("liis", cfg.log_dir, "ui.log")
    app = Flask(__name__, static_folder="static", template_folder="templates")
    app.config.update(
        SECRET_KEY=_load_secret_key(cfg.secret_key_file),
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SECURE=cfg.cookie_secure,
        SESSION_COOKIE_SAMESITE="Strict",
        SESSION_COOKIE_NAME="liis_session",
        PERMANENT_SESSION_LIFETIME=timedelta(minutes=cfg.session_lifetime_minutes),
        MAX_CONTENT_LENGTH=64 * 1024,
    )
    client = core or CoreClient(cfg.core_socket)
    limiter = RateLimiter(cfg.login_max_attempts, cfg.login_window_seconds)

    # ----------------------------------------------------------- security
    @app.after_request
    def security_headers(resp: Any) -> Any:
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["Referrer-Policy"] = "same-origin"
        resp.headers["Cache-Control"] = "no-store"
        resp.headers["Content-Security-Policy"] = (
            "default-src 'self'; style-src 'self'; script-src 'self'; frame-ancestors 'none'; "
            "form-action 'self'"
        )
        return resp

    def csrf_token() -> str:
        if "csrf" not in session:
            session["csrf"] = secrets.token_urlsafe(32)
        return str(session["csrf"])

    app.jinja_env.globals["csrf_token"] = csrf_token

    @app.before_request
    def csrf_protect() -> None:
        if request.method in ("POST", "PUT", "DELETE", "PATCH"):
            sent = request.form.get("_csrf") or request.headers.get("X-CSRF-Token", "")
            expected = session.get("csrf", "")
            if not expected or not hmac.compare_digest(str(sent), str(expected)):
                abort(400, "Invalid or missing CSRF token.")

    def login_required(fn: Callable[..., Any]) -> Callable[..., Any]:
        @wraps(fn)
        def wrapper(*a: Any, **kw: Any) -> Any:
            if "user" not in session:
                if request.headers.get("X-Requested-With") == "fetch":
                    return jsonify(error="auth", message="Session expired."), 401
                return redirect(url_for("login", next=request.path))
            return fn(*a, **kw)
        return wrapper

    def actor() -> str:
        return str(session.get("user", "anonymous"))

    def audit_ui(action: str, target: str, outcome: str, detail: str = "", user: Optional[str] = None) -> None:
        try:
            client.request("POST", "/v1/audit", user or actor(),
                           {"action": action, "target": target, "outcome": outcome, "detail": detail})
        except CoreError:
            log.warning("Could not record audit entry for %s", action)

    def client_ip() -> str:
        return request.headers.get("X-Real-IP") or request.remote_addr or "unknown"

    def core_call(method: str, path: str, body: Optional[dict] = None,
                  query: Optional[dict[str, Any]] = None) -> Any:
        return client.request(method, path, actor(), body, query)

    # --------------------------------------------------------------- auth
    @app.route("/login", methods=["GET", "POST"])
    def login() -> Any:
        if request.method == "POST":
            username = request.form.get("username", "")[:64]
            password = request.form.get("password", "")[:256]
            ip_key, user_key = f"ip:{client_ip()}", f"user:{username.lower()}"
            wait = limiter.blocked(ip_key, user_key)
            if wait:
                flash(f"Too many failed attempts. Try again in {wait} seconds.", "error")
                return render_template("login.html"), 429
            try:
                result = client.request("POST", "/v1/auth/verify", "login",
                                        {"username": username, "password": password})
            except CoreError as exc:
                flash(f"Authentication service unavailable: {exc}", "error")
                return render_template("login.html"), 503
            if result.get("ok"):
                limiter.reset(ip_key, user_key)
                session.clear()
                session.permanent = True
                session["user"] = result["username"]
                csrf_token()
                audit_ui("login", result["username"], "success", f"ip={client_ip()}", result["username"])
                nxt = request.args.get("next", "")
                return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else url_for("dashboard"))
            limiter.fail(ip_key, user_key)
            audit_ui("login", username[:64] or "-", "failure", f"ip={client_ip()}", "anonymous")
            flash("Invalid username or password.", "error")
            return render_template("login.html"), 401
        return render_template("login.html")

    @app.route("/logout", methods=["POST"])
    @login_required
    def logout() -> Any:
        audit_ui("logout", actor(), "success")
        session.clear()
        return redirect(url_for("login"))

    # ---------------------------------------------------------- dashboard
    @app.route("/")
    @login_required
    def dashboard() -> Any:
        try:
            data = core_call("GET", "/v1/apps")
        except CoreError as exc:
            flash(str(exc), "error")
            data = {"apps": [], "groups": [], "unit_reachable": False}
        return render_template("dashboard.html", data=data)

    @app.route("/partials/apps")
    @login_required
    def partial_apps() -> Any:
        try:
            data = core_call("GET", "/v1/apps")
        except CoreError as exc:
            return f'<tr><td colspan="8" class="error">{_esc(str(exc))}</td></tr>', 502
        return render_template("_apps_rows.html", data=data)

    @app.route("/bulk", methods=["POST"])
    @login_required
    def bulk() -> Any:
        action = request.form.get("action", "")
        scope = request.form.get("scope", "")
        group = request.form.get("group") or None
        try:
            if action not in ("start", "stop", "recycle") or scope not in ("all", "group"):
                raise ValidationError("Invalid bulk request.")
            if scope == "group":
                validate_group_name(group)
            res = core_call("POST", "/v1/bulk", {"action": action, "scope": scope, "group": group})
            bad = {k: v for k, v in res["results"].items() if v != "ok"}
            if bad:
                flash("Some applications failed: " + "; ".join(f"{k}: {v}" for k, v in bad.items()), "error")
            else:
                flash(f"{action} completed for {len(res['results'])} application(s).", "ok")
        except (ValidationError, CoreError) as exc:
            flash(str(exc), "error")
        return redirect(url_for("dashboard"))

    # --------------------------------------------------------- app create
    @app.route("/apps/new", methods=["GET", "POST"])
    @login_required
    def app_new() -> Any:
        form = {"name": "", "path": "/opt/webapps/", "binding": "", "workers": "2",
                "idle_timeout": "60", "group": ""}
        if request.method == "POST":
            form.update({k: request.form.get(k, "").strip() for k in form})
            try:
                validate_binding(form["binding"])
                payload = {
                    "name": validate_app_name(form["name"]),
                    "path": form["path"],
                    "binding": form["binding"],
                    "workers": validate_int(form["workers"], "Workers", 1, cfg.max_workers_limit),
                    "idle_timeout": validate_int(form["idle_timeout"], "Idle timeout", 1, 86400),
                    "group": validate_group_name(form["group"]) if form["group"] else None,
                }
                if not form["path"].startswith(str(cfg.webapps_root) + "/"):
                    raise ValidationError(f"Path must be inside {cfg.webapps_root}.")
                app_view = core_call("POST", "/v1/apps", payload)
                flash(f"Application '{app_view['name']}' deployed.", "ok")
                return redirect(url_for("app_detail", name=app_view["name"]))
            except ValidationError as exc:
                flash(str(exc), "error")
            except CoreError as exc:
                flash(f"Deployment failed: {exc}", "error")
        return render_template("app_new.html", form=form, webapps_root=str(cfg.webapps_root),
                               max_workers=cfg.max_workers_limit)

    # -------------------------------------------------------- app details
    @app.route("/apps/<name>")
    @login_required
    def app_detail(name: str) -> Any:
        try:
            validate_app_name(name)
            view = core_call("GET", f"/v1/apps/{name}")
            logs = core_call("GET", f"/v1/apps/{name}/logs", query={"kind": "all", "lines": 200})
        except ValidationError:
            abort(404)
        except CoreError as exc:
            if exc.status == 404:
                abort(404)
            flash(str(exc), "error")
            return redirect(url_for("dashboard"))
        return render_template("app_detail.html", a=view, logs=logs, max_workers=cfg.max_workers_limit)

    @app.route("/apps/<name>/logs")
    @login_required
    def app_logs(name: str) -> Any:
        kind = request.args.get("kind", "all")
        try:
            validate_app_name(name)
            lines = validate_int(request.args.get("lines", "200"), "Lines", 1, 2000)
            return jsonify(core_call("GET", f"/v1/apps/{name}/logs", query={"kind": kind, "lines": lines}))
        except ValidationError as exc:
            return jsonify(error="validation", message=str(exc)), 400
        except CoreError as exc:
            return jsonify(error=exc.kind, message=str(exc)), exc.status or 502

    @app.route("/apps/<name>/update", methods=["POST"])
    @login_required
    def app_update(name: str) -> Any:
        try:
            validate_app_name(name)
            payload: dict[str, Any] = {
                "workers": validate_int(request.form.get("workers", ""), "Workers", 1, cfg.max_workers_limit),
                "idle_timeout": validate_int(request.form.get("idle_timeout", ""), "Idle timeout", 1, 86400),
                "group": validate_group_name(request.form["group"]) if request.form.get("group") else None,
            }
            binding = request.form.get("binding", "").strip()
            if binding:
                validate_binding(binding)
                payload["binding"] = binding
            core_call("PUT", f"/v1/apps/{name}", payload)
            flash("Application updated.", "ok")
        except (ValidationError, CoreError) as exc:
            flash(str(exc), "error")
        return redirect(url_for("app_detail", name=name))

    @app.route("/apps/<name>/<action>", methods=["POST"])
    @login_required
    def app_action(name: str, action: str) -> Any:
        wants_json = request.headers.get("X-Requested-With") == "fetch"
        try:
            validate_app_name(name)
            if action not in ("start", "stop", "recycle"):
                abort(404)
            core_call("POST", f"/v1/apps/{name}/{action}", {})
            msg = f"{name}: {action} OK"
            if wants_json:
                return jsonify(ok=True, message=msg)
            flash(msg, "ok")
        except (ValidationError, CoreError) as exc:
            if wants_json:
                return jsonify(ok=False, message=str(exc)), 400
            flash(str(exc), "error")
        nxt = request.form.get("next") or ""
        return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else url_for("dashboard"))

    @app.route("/apps/<name>/delete", methods=["POST"])
    @login_required
    def app_delete(name: str) -> Any:
        try:
            validate_app_name(name)
            if request.form.get("confirm") != name:
                raise ValidationError("Type the application name to confirm removal.")
            res = core_call("DELETE", f"/v1/apps/{name}", {
                "delete_user": request.form.get("delete_user") == "on",
                "delete_venv": request.form.get("delete_venv") == "on",
            })
            flash(f"Application '{name}' removed. " + "; ".join(res.get("notes", [])), "ok")
            return redirect(url_for("dashboard"))
        except (ValidationError, CoreError) as exc:
            flash(str(exc), "error")
            return redirect(url_for("app_detail", name=name))

    # ---------------------------------------------- reconcile & audit pages
    @app.route("/reconcile")
    @login_required
    def reconcile() -> Any:
        try:
            result = core_call("GET", "/v1/reconcile")
        except CoreError as exc:
            flash(str(exc), "error")
            result = None
        return render_template("reconcile.html", result=result)

    @app.route("/audit")
    @login_required
    def audit() -> Any:
        try:
            page = validate_int(request.args.get("page", "1"), "Page", 1, 100000)
        except ValidationError:
            page = 1
        per = 50
        try:
            entries = core_call("GET", "/v1/audit", query={"limit": per, "offset": (page - 1) * per})["entries"]
        except CoreError as exc:
            flash(str(exc), "error")
            entries = []
        return render_template("audit.html", entries=entries, page=page, per=per)

    @app.errorhandler(400)
    def bad_request(e: Any) -> Any:
        return render_template("error.html", code=400, message=getattr(e, "description", "Bad request")), 400

    @app.errorhandler(404)
    def not_found(e: Any) -> Any:
        return render_template("error.html", code=404, message="Not found."), 404

    @app.errorhandler(413)
    def too_large(e: Any) -> Any:
        return render_template("error.html", code=413, message="Request too large."), 413

    @app.errorhandler(500)
    def server_error(e: Any) -> Any:
        return render_template("error.html", code=500, message="Internal error."), 500

    return app


def _esc(text: str) -> str:
    """Minimal HTML escaping for the few places where markup is built by hand."""
    return (text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;"))
