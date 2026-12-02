"""Business logic of liis-core.

Consistency rules
-----------------
* An app row is inserted with state ``deploying`` first (so the failure is
  visible), but only promoted to ``active`` after Unit accepted the config and
  the verification passed. On any error the row is kept as ``failed`` with the
  error message and any Unit config that was written is rolled back.
* Registry fields describing the desired state (workers, binding...) are
  updated only after Unit accepted the change.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from pathlib import Path
from typing import Any, Optional

from liis.common.config import Config
from liis.common.db import Database, utcnow
from liis.common.validation import (
    ValidationError,
    validate_app_name,
    validate_app_path,
    validate_binding,
    validate_group_name,
    validate_int,
)
from liis.core import sysops
from liis.core.unit_client import UnitClient, UnitError, build_application

log = logging.getLogger("liis.core.service")


class NotFound(Exception):
    """Requested object does not exist."""


class Conflict(Exception):
    """Operation conflicts with existing state."""


class OperationFailed(Exception):
    """An operation failed after validation; message is shown to the admin."""


_LOG_NAME_RE = re.compile(r"^[a-z0-9-]+$")


class CoreService:
    """All privileged operations; one instance per core process."""

    def __init__(self, cfg: Config, db: Database, unit: UnitClient) -> None:
        self.cfg = cfg
        self.db = db
        self.unit = unit
        self._lock = threading.RLock()  # serialise mutating operations
        self._started = time.time()

    # ------------------------------------------------------------------ utils
    def _deploy_log_path(self, name: str) -> Path:
        d = self.cfg.log_dir / "deploy"
        d.mkdir(parents=True, exist_ok=True)
        return d / f"{name}.log"

    def _row(self, name: str) -> Any:
        validate_app_name(name)
        row = self.db.query_one(
            "SELECT a.*, g.name AS group_name, b.listener, b.host, b.port "
            "FROM apps a LEFT JOIN groups g ON g.id = a.group_id "
            "LEFT JOIN bindings b ON b.app_id = a.id WHERE a.name = ?",
            (name,),
        )
        if row is None:
            raise NotFound(f"Application '{name}' not found.")
        return row

    @staticmethod
    def _binding_str(row: Any) -> str:
        if row["host"]:
            return f"{row['host']}:{row['port']}"
        return str(row["listener"]) if row["listener"] else ""

    def _route_name(self, port: int) -> str:
        return f"liis-{port}"

    # ----------------------------------------------------------- Unit helpers
    def _unit_apply_binding(self, name: str, binding: dict[str, Any]) -> None:
        """Create the listener/route for ``name`` in Unit (granular calls)."""
        if binding["host"]:
            route = self._route_name(binding["port"])
            self.unit.add_host_route(route, binding["host"], name)
            self.unit.put_listener(binding["listener"], f"routes/{route}")
        else:
            self.unit.put_listener(binding["listener"], f"applications/{name}")

    def _unit_remove_binding(self, name: str, listener: str, host: Optional[str], port: int) -> None:
        """Remove the listener/route for ``name`` from Unit."""
        if host:
            route = self._route_name(port)
            empty = self.unit.remove_host_route(route, host)
            if empty:
                self.unit.delete_listener(listener)
                self.unit.delete_route(route)
        else:
            self.unit.delete_listener(listener)

    def _binding_conflict(self, binding: dict[str, Any], ignore_app: Optional[str] = None) -> None:
        """Raise Conflict if the binding collides with another registered app."""
        rows = self.db.query(
            "SELECT a.name, b.host, b.listener FROM bindings b JOIN apps a ON a.id=b.app_id "
            "WHERE b.listener = ?",
            (binding["listener"],),
        )
        for r in rows:
            if r["name"] == ignore_app:
                continue
            if binding["host"] is None or r["host"] is None or r["host"] == binding["host"]:
                raise Conflict(
                    f"Binding {binding['listener']}"
                    f"{' host ' + binding['host'] if binding['host'] else ''} "
                    f"is already used by application '{r['name']}'."
                )

    # ------------------------------------------------------------------ views
    def _unit_state(self) -> tuple[bool, dict[str, Any], dict[str, Any]]:
        """Return (unit_reachable, status_apps, config_apps)."""
        try:
            status = self.unit.get_status("/applications") or {}
            conf = self.unit.list_applications()
            return True, status, conf
        except UnitError:
            return False, {}, {}

    def _app_view(self, row: Any, ustatus: dict[str, Any], uconf: dict[str, Any], reachable: bool) -> dict[str, Any]:
        name = row["name"]
        st = ustatus.get(name) or {}
        procs = st.get("processes") or {}
        running = int(procs.get("running", 0))
        starting = int(procs.get("starting", 0))
        in_unit = name in uconf
        if row["state"] == "failed":
            status = "failed"
        elif row["state"] == "deploying":
            status = "deploying"
        elif row["state"] == "stopped":
            status = "stopped"
        elif not reachable:
            status = "unknown"
        elif not in_unit:
            status = "missing"
        elif running + starting > 0:
            status = "running"
        else:
            status = "idle"  # configured, on-demand: no process yet
        return {
            "name": name,
            "path": row["path"],
            "module": row["module"],
            "callable": row["callable"],
            "system_user": row["system_user"],
            "venv_path": row["venv_path"],
            "state": row["state"],
            "status": status,
            "workers": row["workers"],
            "idle_timeout": row["idle_timeout"],
            "workers_running": running,
            "workers_starting": starting,
            "workers_idle": int(procs.get("idle", 0)),
            "requests_active": int((st.get("requests") or {}).get("active", 0)),
            "binding": self._binding_str(row),
            "listener": row["listener"],
            "host": row["host"],
            "port": row["port"],
            "group": row["group_name"],
            "last_error": row["last_error"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "uptime_seconds": self._uptime(row) if status in ("running", "idle") else None,
        }

    def _uptime(self, row: Any) -> Optional[int]:
        """Seconds since the app last became active (``updated_at``)."""
        try:
            t = time.strptime(row["updated_at"], "%Y-%m-%dT%H:%M:%SZ")
            import calendar
            return max(0, int(time.time() - calendar.timegm(t)))
        except (ValueError, TypeError):
            return None

    def list_apps(self) -> dict[str, Any]:
        """Dashboard data: all apps with live status and the group list."""
        reachable, ustatus, uconf = self._unit_state()
        rows = self.db.query(
            "SELECT a.*, g.name AS group_name, b.listener, b.host, b.port "
            "FROM apps a LEFT JOIN groups g ON g.id = a.group_id "
            "LEFT JOIN bindings b ON b.app_id = a.id ORDER BY a.name"
        )
        groups = [r["name"] for r in self.db.query("SELECT name FROM groups ORDER BY name")]
        return {
            "unit_reachable": reachable,
            "apps": [self._app_view(r, ustatus, uconf, reachable) for r in rows],
            "groups": groups,
        }

    def get_app(self, name: str) -> dict[str, Any]:
        """Details of a single app including raw Unit status."""
        row = self._row(name)
        reachable, ustatus, uconf = self._unit_state()
        view = self._app_view(row, ustatus, uconf, reachable)
        view["unit_status"] = ustatus.get(name)
        view["unit_config"] = uconf.get(name)
        view["unit_reachable"] = reachable
        return view

    # ----------------------------------------------------------------- create
    def create_app(self, payload: dict[str, Any], actor: str) -> dict[str, Any]:
        """Deploy a new application end-to-end (see module docstring)."""
        try:
            name = validate_app_name(payload.get("name"))
            app_dir = validate_app_path(payload.get("path"), self.cfg.webapps_root)
            binding = validate_binding(payload.get("binding"))
            workers = validate_int(payload.get("workers", 1), "Workers", 1, self.cfg.max_workers_limit)
            idle = validate_int(payload.get("idle_timeout", 60), "Idle timeout", 1, 86400)
            group = payload.get("group") or None
            if group is not None:
                group = validate_group_name(group)
        except ValidationError as exc:
            self.db.audit(actor, "app.create", str(payload.get("name")), "failure", str(exc))
            raise

        with self._lock:
            target = name
            try:
                if self.db.query_one("SELECT 1 FROM apps WHERE name=?", (name,)):
                    raise Conflict(f"Application '{name}' already exists.")
                self._binding_conflict(binding)
                if self.db.query_one("SELECT 1 FROM apps WHERE path=?", (str(app_dir),)):
                    raise Conflict("Another application already uses this directory.")
                if not self.unit.ping():
                    raise OperationFailed("NGINX Unit is not reachable on its control socket.")
                if name in self.unit.list_applications():
                    raise Conflict(f"An application named '{name}' already exists in Unit (unmanaged).")
            except (Conflict, OperationFailed) as exc:
                self.db.audit(actor, "app.create", target, "failure", str(exc))
                raise

            return self._deploy(name, app_dir, binding, workers, idle, group, actor)

    def _deploy(self, name: str, app_dir: Path, binding: dict[str, Any], workers: int,
                idle: int, group: Optional[str], actor: str) -> dict[str, Any]:
        venv_dir = self.cfg.apps_venv_root / name
        username = f"{self.cfg.app_user_prefix}{name}"[:32]
        logpath = self._deploy_log_path(name)
        created_user = False
        unit_app_written = False
        unit_binding_written = False
        app_id: Optional[int] = None
        try:
            with open(logpath, "w", encoding="utf-8") as lf:
                lf.write(f"=== Deployment of '{name}' started {utcnow()} by {actor} ===\n")
                module, callable_name = sysops.detect_entry_point(app_dir)
                lf.write(f"entry point: {module}:{callable_name}\n")

                group_id = self._ensure_group(group) if group else None
                now = utcnow()
                with self.db.transaction() as conn:
                    cur = conn.execute(
                        "INSERT INTO apps (name,path,venv_path,module,callable,system_user,"
                        "workers,idle_timeout,group_id,state,created_at,updated_at) "
                        "VALUES (?,?,?,?,?,?,?,?,?,'deploying',?,?)",
                        (name, str(app_dir), str(venv_dir), module, callable_name, username,
                         workers, idle, group_id, now, now),
                    )
                    app_id = cur.lastrowid

                sysops.create_venv(venv_dir, lf, self.cfg.pip_timeout)
                sysops.install_requirements(venv_dir, app_dir, lf, self.cfg.pip_timeout)
                created_user = sysops.create_system_user(username, app_dir, lf)
                warn = sysops.check_user_can_read(username, app_dir)
                if warn:
                    lf.write(f"WARNING: {warn}\n")

                definition = build_application(
                    str(app_dir), str(venv_dir), module, callable_name, username,
                    workers, idle, sysops.detect_unit_python_type(),
                )
                lf.write(f"configuring Unit application: {definition}\n")
                self.unit.put_application(name, definition)
                unit_app_written = True
                self._unit_apply_binding(name, binding)
                unit_binding_written = True

                self._verify_startup(name, lf)

                with self.db.transaction() as conn:
                    conn.execute(
                        "INSERT INTO bindings (app_id, listener, host, port) VALUES (?,?,?,?)",
                        (app_id, binding["listener"], binding["host"], binding["port"]),
                    )
                    conn.execute(
                        "UPDATE apps SET state='active', last_error=NULL, updated_at=? WHERE id=?",
                        (utcnow(), app_id),
                    )
                lf.write(f"=== Deployment succeeded {utcnow()} ===\n")
        except (sysops.SysOpError, UnitError, OperationFailed, OSError) as exc:
            msg = str(exc)
            log.error("Deployment of %s failed: %s", name, msg)
            try:
                with open(logpath, "a", encoding="utf-8") as lf:
                    lf.write(f"=== Deployment FAILED {utcnow()}: {msg} ===\n")
            except OSError:
                pass
            self._rollback_unit(name, binding, unit_app_written, unit_binding_written)
            if app_id is not None:
                self.db.execute(
                    "UPDATE apps SET state='failed', last_error=?, updated_at=? WHERE id=?",
                    (msg[:2000], utcnow(), app_id),
                )
            self.db.audit(actor, "app.create", name, "failure", msg)
            raise OperationFailed(msg) from exc
        self.db.audit(actor, "app.create", name, "success",
                      f"user={username} binding={binding['listener']}")
        return self.get_app(name)

    def _verify_startup(self, name: str, lf: Any) -> None:
        """Check that Unit accepted the app and (best effort) can start a process.

        With ``spare: 0`` no process starts until the first request, so a failing
        import would only surface later; we therefore check Unit's config echo
        and, when a process is already reported, its state.
        """
        deadline = time.time() + 5
        conf = None
        while time.time() < deadline:
            conf = self.unit.get_application(name)
            if conf is not None:
                break
            time.sleep(0.2)
        if conf is None:
            raise OperationFailed("Unit did not report the application after configuration.")
        status = self.unit.application_status(name)
        lf.write(f"unit status after configuration: {status}\n")
        if status is None:
            raise OperationFailed("Unit reports no status entry for the application.")
        procs = status.get("processes") or {}
        lf.write(
            f"verification OK: configured, running={procs.get('running', 0)} "
            f"starting={procs.get('starting', 0)} idle={procs.get('idle', 0)} "
            "(processes start on demand)\n"
        )

    def _rollback_unit(self, name: str, binding: dict[str, Any], app_written: bool, binding_written: bool) -> None:
        """Best-effort removal of Unit config written by a failed deployment."""
        try:
            if binding_written:
                self._unit_remove_binding(name, binding["listener"], binding["host"], binding["port"])
            if app_written:
                self.unit.delete_application(name)
        except UnitError as exc:
            log.error("Rollback in Unit for %s failed: %s", name, exc)

    def _ensure_group(self, group: str) -> int:
        row = self.db.query_one("SELECT id FROM groups WHERE name=?", (group,))
        if row:
            return int(row["id"])
        return self.db.execute("INSERT INTO groups (name, created_at) VALUES (?,?)", (group, utcnow()))

    # ----------------------------------------------------------------- update
    def update_app(self, name: str, payload: dict[str, Any], actor: str) -> dict[str, Any]:
        """Modify workers / idle_timeout / binding / group of an existing app."""
        try:
            validate_app_name(name)
            workers = payload.get("workers")
            idle = payload.get("idle_timeout")
            new_binding = payload.get("binding")
            if workers is not None:
                workers = validate_int(workers, "Workers", 1, self.cfg.max_workers_limit)
            if idle is not None:
                idle = validate_int(idle, "Idle timeout", 1, 86400)
            binding = validate_binding(new_binding) if new_binding else None
            group_given = "group" in payload
            group = payload.get("group") or None
            if group is not None:
                group = validate_group_name(group)
        except ValidationError as exc:
            self.db.audit(actor, "app.update", name, "failure", str(exc))
            raise

        with self._lock:
            try:
                row = self._row(name)
                if row["state"] not in ("active", "stopped"):
                    raise Conflict(f"Application is in state '{row['state']}'; cannot modify.")
                old_conf = self.unit.get_application(name)
                new_workers = workers if workers is not None else row["workers"]
                new_idle = idle if idle is not None else row["idle_timeout"]

                if old_conf is not None and (new_workers != row["workers"] or new_idle != row["idle_timeout"]):
                    conf = dict(old_conf)
                    conf["processes"] = {"max": new_workers, "spare": 0, "idle_timeout": new_idle}
                    self.unit.put_application(name, conf)

                if binding and (binding["listener"] != row["listener"] or binding["host"] != row["host"]):
                    self._binding_conflict(binding, ignore_app=name)
                    self._change_binding(name, row, binding, running=row["state"] == "active")

                with self.db.transaction() as conn:
                    conn.execute(
                        "UPDATE apps SET workers=?, idle_timeout=?, updated_at=? WHERE name=?",
                        (new_workers, new_idle, utcnow(), name),
                    )
                    if binding:
                        conn.execute(
                            "UPDATE bindings SET listener=?, host=?, port=? WHERE app_id=?",
                            (binding["listener"], binding["host"], binding["port"], row["id"]),
                        )
                    if group_given:
                        gid = self._ensure_group(group) if group else None
                        conn.execute("UPDATE apps SET group_id=? WHERE name=?", (gid, name))
            except (NotFound, Conflict, UnitError) as exc:
                self.db.audit(actor, "app.update", name, "failure", str(exc))
                raise
            self.db.audit(actor, "app.update", name, "success", str({k: v for k, v in payload.items()}))
            return self.get_app(name)

    def _change_binding(self, name: str, row: Any, binding: dict[str, Any], running: bool) -> None:
        """Move an app to a new binding, restoring the old one on failure."""
        old = {"listener": row["listener"], "host": row["host"], "port": row["port"]}
        if running:
            try:
                self._unit_apply_binding(name, binding)
            except UnitError:
                self._unit_remove_binding(name, binding["listener"], binding["host"], binding["port"])
                raise
            self._unit_remove_binding(name, old["listener"], old["host"], old["port"])

    # ------------------------------------------------------------- lifecycle
    def start_app(self, name: str, actor: str) -> dict[str, Any]:
        """Re-publish a stopped app (application + binding) in Unit."""
        with self._lock:
            try:
                row = self._row(name)
                if row["state"] == "failed":
                    raise Conflict("Application is in failed state; remove and re-create it.")
                if row["state"] == "active" and self.unit.get_application(name) is not None:
                    return self.get_app(name)
                conf = build_application(
                    row["path"], row["venv_path"], row["module"], row["callable"],
                    row["system_user"], row["workers"], row["idle_timeout"],
                    sysops.detect_unit_python_type(),
                )
                self.unit.put_application(name, conf)
                try:
                    self._unit_apply_binding(
                        name, {"listener": row["listener"], "host": row["host"], "port": row["port"]})
                except UnitError:
                    self.unit.delete_application(name)
                    raise
                self.db.execute("UPDATE apps SET state='active', last_error=NULL, updated_at=? WHERE name=?",
                                (utcnow(), name))
            except (NotFound, Conflict, UnitError) as exc:
                self.db.audit(actor, "app.start", name, "failure", str(exc))
                raise
            self.db.audit(actor, "app.start", name, "success")
            return self.get_app(name)

    def stop_app(self, name: str, actor: str) -> dict[str, Any]:
        """Unpublish the app from Unit (listener + application); registry keeps it."""
        with self._lock:
            try:
                row = self._row(name)
                if row["state"] == "failed":
                    raise Conflict("Application is in failed state.")
                self._unit_remove_binding(name, row["listener"], row["host"], row["port"])
                self.unit.delete_application(name)
                self.db.execute("UPDATE apps SET state='stopped', updated_at=? WHERE name=?",
                                (utcnow(), name))
            except (NotFound, Conflict, UnitError) as exc:
                self.db.audit(actor, "app.stop", name, "failure", str(exc))
                raise
            self.db.audit(actor, "app.stop", name, "success")
            return self.get_app(name)

    def recycle_app(self, name: str, actor: str) -> dict[str, Any]:
        """Gracefully restart the application's processes."""
        with self._lock:
            try:
                row = self._row(name)
                if row["state"] != "active":
                    raise Conflict("Only active applications can be recycled.")
                if self.unit.get_application(name) is None:
                    raise Conflict("Application is not present in Unit; start it first.")
                self.unit.restart_application(name)
                self.db.execute("UPDATE apps SET updated_at=? WHERE name=?", (utcnow(), name))
            except (NotFound, Conflict, UnitError) as exc:
                self.db.audit(actor, "app.recycle", name, "failure", str(exc))
                raise
            self.db.audit(actor, "app.recycle", name, "success")
            return self.get_app(name)

    def bulk_action(self, action: str, scope: str, group: Optional[str], actor: str) -> dict[str, Any]:
        """Run start/stop/recycle for ``scope`` in ``all`` or ``group``."""
        if action not in ("start", "stop", "recycle"):
            raise ValidationError("Unknown action.")
        if scope == "group":
            group = validate_group_name(group)
            rows = self.db.query(
                "SELECT a.name FROM apps a JOIN groups g ON g.id=a.group_id WHERE g.name=? ORDER BY a.name",
                (group,),
            )
        elif scope == "all":
            rows = self.db.query("SELECT name FROM apps ORDER BY name")
        else:
            raise ValidationError("Scope must be 'all' or 'group'.")
        fn = {"start": self.start_app, "stop": self.stop_app, "recycle": self.recycle_app}[action]
        results: dict[str, str] = {}
        for r in rows:
            try:
                fn(r["name"], actor)
                results[r["name"]] = "ok"
            except (NotFound, Conflict, UnitError) as exc:
                results[r["name"]] = f"error: {exc}"
        self.db.audit(actor, f"bulk.{action}", scope if scope == "all" else f"group:{group}",
                      "success" if all(v == "ok" for v in results.values()) else "failure",
                      f"{len(results)} apps")
        return {"results": results}

    # ----------------------------------------------------------------- remove
    def remove_app(self, name: str, delete_user: bool, delete_venv: bool, actor: str) -> dict[str, Any]:
        """Remove an app. Source code is never deleted."""
        validate_app_name(name)
        with self._lock:
            try:
                row = self._row(name)
            except NotFound as exc:
                self.db.audit(actor, "app.remove", name, "failure", str(exc))
                raise
            notes: list[str] = []
            try:
                if row["listener"]:
                    self._unit_remove_binding(name, row["listener"], row["host"], row["port"])
                self.unit.delete_application(name)
            except UnitError as exc:
                self.db.audit(actor, "app.remove", name, "failure", str(exc))
                raise OperationFailed(f"Unit removal failed, registry left untouched: {exc}") from exc

            logpath = self._deploy_log_path(name)
            try:
                with open(logpath, "a", encoding="utf-8") as lf:
                    lf.write(f"=== Removal {utcnow()} by {actor} ===\n")
                    if delete_user:
                        try:
                            sysops.delete_system_user(row["system_user"], lf)
                            notes.append("system user deleted")
                        except sysops.SysOpError as exc:
                            notes.append(f"user deletion failed: {exc}")
                    if delete_venv:
                        try:
                            sysops.remove_venv(Path(row["venv_path"]), self.cfg.apps_venv_root)
                            notes.append("venv deleted")
                        except (sysops.SysOpError, OSError) as exc:
                            notes.append(f"venv deletion failed: {exc}")
                    for n in notes:
                        lf.write(n + "\n")
            except OSError as exc:
                notes.append(f"log write failed: {exc}")

            self.db.execute("DELETE FROM apps WHERE name=?", (name,))
            ok = not any("failed" in n for n in notes)
            self.db.audit(actor, "app.remove", name, "success" if ok else "failure", "; ".join(notes))
            return {"removed": name, "notes": notes}

    # ------------------------------------------------------------------- logs
    def get_logs(self, name: str, kind: str, lines: int) -> dict[str, Any]:
        """Return the tail of the deployment log and/or the filtered Unit log."""
        validate_app_name(name)
        lines = validate_int(lines, "Lines", 1, 2000)
        self._row(name)
        out: dict[str, Any] = {"deploy": "", "unit": ""}
        if kind in ("deploy", "all"):
            out["deploy"] = _tail_file(self._deploy_log_path(name), lines)
        if kind in ("unit", "all"):
            out["unit"] = _tail_file(self.cfg.unit_log, 5000, needle=name, limit=lines)
        return out

    # --------------------------------------------------------- reconciliation
    def reconcile(self) -> dict[str, Any]:
        """Compare SQLite registry with Unit ``/config`` and report drift."""
        try:
            uapps = self.unit.list_applications()
            ulisteners = self.unit.list_listeners()
        except UnitError as exc:
            raise OperationFailed(f"Cannot read Unit configuration: {exc}") from exc
        rows = self.db.query(
            "SELECT a.*, b.listener, b.host, b.port FROM apps a LEFT JOIN bindings b ON b.app_id=a.id"
        )
        issues: list[dict[str, str]] = []
        known: set[str] = set()
        expected_listeners: set[str] = set()
        for r in rows:
            name = r["name"]
            known.add(name)
            if r["listener"]:
                expected_listeners.add(r["listener"])
            if r["state"] in ("failed", "deploying"):
                issues.append({"app": name, "type": "failed_state",
                               "message": f"Registry state is '{r['state']}': {r['last_error'] or ''}"})
                continue
            should_exist = r["state"] == "active"
            conf = uapps.get(name)
            if should_exist and conf is None:
                issues.append({"app": name, "type": "missing_in_unit",
                               "message": "Active in registry but not configured in Unit."})
                continue
            if not should_exist and conf is not None:
                issues.append({"app": name, "type": "unexpected_in_unit",
                               "message": "Stopped in registry but present in Unit."})
                continue
            if conf is None:
                continue
            procs = conf.get("processes") if isinstance(conf.get("processes"), dict) else {}
            if procs.get("max") != r["workers"]:
                issues.append({"app": name, "type": "drift_workers",
                               "message": f"workers: registry={r['workers']} unit={procs.get('max')}"})
            if procs.get("idle_timeout") != r["idle_timeout"]:
                issues.append({"app": name, "type": "drift_idle_timeout",
                               "message": f"idle_timeout: registry={r['idle_timeout']} unit={procs.get('idle_timeout')}"})
            for key, expect in (("path", r["path"]), ("home", r["venv_path"]), ("user", r["system_user"])):
                if conf.get(key) != expect:
                    issues.append({"app": name, "type": f"drift_{key}",
                                   "message": f"{key}: registry={expect} unit={conf.get(key)}"})
            if r["listener"] and r["listener"] not in ulisteners:
                issues.append({"app": name, "type": "missing_listener",
                               "message": f"Listener {r['listener']} not present in Unit."})
        for uname in uapps:
            if uname not in known:
                issues.append({"app": uname, "type": "unmanaged_in_unit",
                               "message": "Present in Unit but not in the LIIS registry."})
        for listener in ulisteners:
            if listener not in expected_listeners:
                issues.append({"app": "-", "type": "unmanaged_listener",
                               "message": f"Listener {listener} is not registered in LIIS."})
        result = {"in_sync": not issues, "issues": issues, "checked_at": utcnow()}
        self.db.audit("system", "reconcile", "-", "success" if not issues else "failure",
                      f"{len(issues)} issue(s)")
        return result

    # ------------------------------------------------------------------ audit
    def get_audit(self, limit: int, offset: int) -> list[dict[str, Any]]:
        """Return audit records, newest first."""
        limit = validate_int(limit, "Limit", 1, 500)
        offset = validate_int(offset, "Offset", 0, 10_000_000)
        rows = self.db.query(
            "SELECT ts, username, action, target, outcome, detail FROM audit_logs "
            "ORDER BY id DESC LIMIT ? OFFSET ?", (limit, offset))
        return [dict(r) for r in rows]

    def record_audit(self, username: str, action: str, target: str, outcome: str, detail: str) -> None:
        """Record an audit entry submitted by the UI (login, logout, ...)."""
        if outcome not in ("success", "failure"):
            raise ValidationError("Invalid outcome.")
        self.db.audit(str(username)[:64], str(action)[:64], str(target)[:128], outcome, str(detail)[:500])

    def status(self) -> dict[str, Any]:
        """Core health summary used by ``liisctl status``."""
        reachable = self.unit.ping()
        counts = {r["state"]: r["c"] for r in self.db.query(
            "SELECT state, COUNT(*) AS c FROM apps GROUP BY state")}
        return {
            "core": "ok",
            "uptime_seconds": int(time.time() - self._started),
            "unit_reachable": reachable,
            "apps": counts,
            "admins": self.db.query_one("SELECT COUNT(*) AS c FROM admin_users")["c"],
        }


def _tail_file(path: Path, lines: int, needle: Optional[str] = None, limit: Optional[int] = None) -> str:
    """Return the last ``lines`` lines of ``path`` (optionally filtered by ``needle``).

    Reads at most the last 2 MiB so huge logs are cheap.
    """
    try:
        size = path.stat().st_size
        with open(path, "rb") as fh:
            fh.seek(max(0, size - 2 * 1024 * 1024))
            data = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return ""
    all_lines = data.splitlines()
    if needle:
        all_lines = [ln for ln in all_lines if needle in ln]
        return "\n".join(all_lines[-(limit or lines):])
    return "\n".join(all_lines[-lines:])
