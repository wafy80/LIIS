"""Functional tests: real core service + HTTP server against a fake NGINX Unit."""

from __future__ import annotations

import json
import os
import socketserver
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from liis.common.config import load_config  # noqa: E402
from liis.common.db import Database  # noqa: E402
from liis.common.unixhttp import request_json  # noqa: E402
from liis.common.validation import (  # noqa: E402
    ValidationError, validate_app_name, validate_app_path, validate_binding,
)
from liis.core import server as core_server  # noqa: E402
from liis.core import sysops  # noqa: E402
from liis.core.service import CoreService  # noqa: E402
from liis.core.unit_client import UnitClient  # noqa: E402


class FakeUnit:
    """Tiny in-memory implementation of the parts of the Unit API LIIS uses."""

    def __init__(self) -> None:
        self.config: dict = {"listeners": {}, "applications": {}}
        self.calls: list[tuple[str, str]] = []

    def _walk(self, path: str, create: bool = False):
        parts = [p for p in path.split("/") if p]
        from urllib.parse import unquote
        parts = [unquote(p) for p in parts]
        return parts

    @staticmethod
    def _child(node, key):
        if isinstance(node, list):
            try:
                return node[int(key)]
            except (ValueError, IndexError):
                return None
        if isinstance(node, dict):
            return node.get(key)
        return None

    def handle(self, method: str, path: str, body):
        self.calls.append((method, path))
        parts = self._walk(path)
        if parts[:1] == ["status"]:
            apps = {n: {"processes": {"running": 0, "starting": 0, "idle": 0}, "requests": {"active": 0}}
                    for n in self.config.get("applications", {})}
            node = {"applications": apps}
            for p in parts[1:]:
                if not isinstance(node, dict) or p not in node:
                    return 404, {"error": "Value doesn't exist."}
                node = node[p]
            return 200, node
        if parts[:1] == ["control"]:
            return 200, {"success": "Ok"}
        root = {"config": self.config}
        if not parts:
            return 404, {"error": "bad path"}
        parent: object = root
        for p in parts[:-1]:
            parent = self._child(parent, p)
            if parent is None:
                return 404, {"error": "Value doesn't exist."}
        key = parts[-1]
        cur = self._child(parent, key)
        if method == "GET":
            return (200, cur) if cur is not None else (404, {"error": "Value doesn't exist."})
        if method == "PUT":
            if isinstance(parent, list):
                parent[int(key)] = body
            else:
                parent[key] = body
            return 200, {"success": "Reconfiguration done."}
        if method == "POST":
            if not isinstance(cur, list):
                return 400, {"error": "not an array"}
            cur.append(body)
            return 200, {"success": "Reconfiguration done."}
        if method == "DELETE":
            if cur is None:
                return 404, {"error": "Value doesn't exist."}
            if isinstance(parent, list):
                parent.pop(int(key))
            else:
                del parent[key]
            return 200, {"success": "Reconfiguration done."}
        return 405, {"error": "method"}


class _UnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


def start_fake_unit(path: str, fake: FakeUnit) -> _UnixServer:
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):  # silence
            pass

        def _do(self):
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n)) if n else None
            status, data = fake.handle(self.command, self.path, body)
            raw = json.dumps(data).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        do_GET = do_PUT = do_POST = do_DELETE = _do

    class S(_UnixServer):
        def get_request(self):
            sock, _ = self.socket.accept()
            return sock, ("unix", 0)

    srv = S(path, H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


class CoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        self.webapps = t / "webapps"
        (self.webapps / "hello").mkdir(parents=True)
        (self.webapps / "hello" / "app.py").write_text("def app(e, s):\n    return []\n")
        ini = t / "liis.ini"
        ini.write_text(
            f"[unit]\ncontrol_socket={t}/unit.sock\nlog_file={t}/unit.log\n"
            f"[core]\nsocket={t}/core.sock\n"
            f"[paths]\ndb={t}/liis.db\nwebapps_root={self.webapps}\nvenv_root={t}/venvs\nlog_dir={t}/log\n"
        )
        self.cfg = load_config(str(ini))
        self.fake = FakeUnit()
        self.unit_srv = start_fake_unit(f"{t}/unit.sock", self.fake)
        self.db = Database(self.cfg.db_path)
        self.db.init_schema()
        svc = CoreService(self.cfg, self.db, UnitClient(self.cfg.unit_socket))
        app = core_server.CoreApp(self.cfg, self.db, svc)
        self.core_srv = core_server._UnixHTTPServer(self.cfg.core_socket, core_server.make_handler(app))
        threading.Thread(target=self.core_srv.serve_forever, daemon=True).start()

        self.patches = [
            mock.patch.object(sysops, "create_venv", lambda d, lf, t: d.mkdir(parents=True, exist_ok=True)),
            mock.patch.object(sysops, "install_requirements", lambda *a, **k: None),
            mock.patch.object(sysops, "create_system_user", lambda u, h, lf: True),
            mock.patch.object(sysops, "delete_system_user", lambda u, lf: None),
            mock.patch.object(sysops, "check_user_can_read", lambda u, d: None),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self) -> None:
        for p in self.patches:
            p.stop()
        self.core_srv.shutdown()
        self.unit_srv.shutdown()
        self.tmp.cleanup()

    def call(self, method, path, body=None):
        return request_json(self.cfg.core_socket, method, path, body)

    def test_validation(self) -> None:
        with self.assertRaises(ValidationError):
            validate_app_name("Bad_Name")
        with self.assertRaises(ValidationError):
            validate_app_path(str(self.webapps / ".." / ".."), self.webapps)
        with self.assertRaises(ValidationError):
            validate_app_path(str(self.webapps), self.webapps)
        self.assertEqual(validate_binding("8080")["listener"], "*:8080")
        self.assertEqual(validate_binding("a.example.com:81")["host"], "a.example.com")
        with self.assertRaises(ValidationError):
            validate_binding("bad host!")

    def test_symlink_escape(self) -> None:
        link = self.webapps / "evil"
        os.symlink("/tmp", link)
        with self.assertRaises(ValidationError):
            validate_app_path(str(link), self.webapps)

    def test_lifecycle(self) -> None:
        body = {"name": "hello", "path": str(self.webapps / "hello"), "binding": "8081",
                "workers": 3, "idle_timeout": 30, "group": "prod"}
        status, data = self.call("POST", "/v1/apps", body)
        self.assertEqual(status, 200, data)
        self.assertEqual(data["state"], "active")
        app_conf = self.fake.config["applications"]["hello"]
        self.assertEqual(app_conf["processes"], {"max": 3, "spare": 0, "idle_timeout": 30})
        self.assertEqual(app_conf["module"], "app")
        self.assertEqual(self.fake.config["listeners"]["*:8081"], {"pass": "applications/hello"})

        # duplicate binding / name rejected, no partial state
        s, d = self.call("POST", "/v1/apps", dict(body, name="other",
                                                  path=str(self.webapps / "hello")))
        self.assertEqual(s, 409)

        # update
        s, d = self.call("PUT", "/v1/apps/hello", {"workers": 5, "idle_timeout": 10})
        self.assertEqual(s, 200, d)
        self.assertEqual(self.fake.config["applications"]["hello"]["processes"]["max"], 5)

        # stop / start / recycle
        s, d = self.call("POST", "/v1/apps/hello/stop", {})
        self.assertEqual(d["state"], "stopped")
        self.assertNotIn("hello", self.fake.config["applications"])
        self.assertEqual(self.fake.config["listeners"], {})
        s, d = self.call("POST", "/v1/apps/hello/start", {})
        self.assertEqual(d["state"], "active")
        s, d = self.call("POST", "/v1/apps/hello/recycle", {})
        self.assertEqual(s, 200, d)

        # reconcile: in sync, then drift
        s, d = self.call("GET", "/v1/reconcile")
        self.assertTrue(d["in_sync"], d)
        del self.fake.config["applications"]["hello"]
        self.fake.config["applications"]["rogue"] = {"type": "python"}
        s, d = self.call("GET", "/v1/reconcile")
        types = {i["type"] for i in d["issues"]}
        self.assertIn("missing_in_unit", types)
        self.assertIn("unmanaged_in_unit", types)

        # restore and remove
        self.call("POST", "/v1/apps/hello/stop", {})
        s, d = self.call("DELETE", "/v1/apps/hello", {"delete_user": True, "delete_venv": True})
        self.assertEqual(s, 200, d)
        self.assertTrue((self.webapps / "hello" / "app.py").exists())  # source preserved
        s, d = self.call("GET", "/v1/apps")
        self.assertEqual(d["apps"], [])

        # audit trail has entries
        s, d = self.call("GET", "/v1/audit?limit=50")
        actions = {e["action"] for e in d["entries"]}
        self.assertTrue({"app.create", "app.update", "app.stop", "app.remove"} <= actions)

    def test_hostname_binding(self) -> None:
        for n in ("a", "b"):
            (self.webapps / n).mkdir()
            (self.webapps / n / "wsgi.py").write_text("application = None\n")
        for n, host in (("a", "a.example.com"), ("b", "b.example.com")):
            s, d = self.call("POST", "/v1/apps", {"name": n, "path": str(self.webapps / n),
                                                  "binding": host, "workers": 1, "idle_timeout": 5})
            self.assertEqual(s, 200, d)
        self.assertEqual(self.fake.config["listeners"]["*:80"], {"pass": "routes/liis-80"})
        self.assertEqual(len(self.fake.config["routes"]["liis-80"]), 2)
        self.call("DELETE", "/v1/apps/a", {})
        self.assertEqual(len(self.fake.config["routes"]["liis-80"]), 1)
        self.call("DELETE", "/v1/apps/b", {})
        self.assertNotIn("*:80", self.fake.config["listeners"])
        self.assertNotIn("liis-80", self.fake.config["routes"])

    def test_failed_deploy_marks_failed_and_rolls_back(self) -> None:
        (self.webapps / "bad").mkdir()  # no entry point
        s, d = self.call("POST", "/v1/apps", {"name": "bad", "path": str(self.webapps / "bad"),
                                              "binding": "9000"})
        self.assertEqual(s, 502)
        self.assertEqual(self.fake.config["applications"], {})
        # entry-point failure happens before the registry insert -> no row
        s, d = self.call("GET", "/v1/apps")
        self.assertEqual(d["apps"], [])

        with mock.patch.object(sysops, "install_requirements",
                               side_effect=sysops.SysOpError("pip exploded")):
            s, d = self.call("POST", "/v1/apps", {"name": "hello", "path": str(self.webapps / "hello"),
                                                  "binding": "9001"})
        self.assertEqual(s, 502)
        self.assertIn("pip exploded", d["message"])
        s, d = self.call("GET", "/v1/apps")
        self.assertEqual(d["apps"][0]["state"], "failed")
        self.assertEqual(self.fake.config["applications"], {})

    def test_admin_auth(self) -> None:
        s, d = self.call("POST", "/v1/admins", {"username": "admin", "password": "Str0ngPassw0rd!"})
        self.assertEqual(s, 200, d)
        s, d = self.call("POST", "/v1/admins", {"username": "weak", "password": "short"})
        self.assertEqual(s, 400)
        s, d = self.call("POST", "/v1/auth/verify", {"username": "admin", "password": "Str0ngPassw0rd!"})
        self.assertTrue(d["ok"])
        s, d = self.call("POST", "/v1/auth/verify", {"username": "admin", "password": "wrong"})
        self.assertFalse(d["ok"])
        s, d = self.call("POST", "/v1/auth/verify", {"username": "nobody", "password": "x"})
        self.assertFalse(d["ok"])

    def test_entry_point_detection(self) -> None:
        d = self.webapps / "hello"
        self.assertEqual(sysops.detect_entry_point(d), ("app", "app"))
        (d / "wsgi.py").write_text("from x import create\napplication = create()\n")
        self.assertEqual(sysops.detect_entry_point(d), ("wsgi", "application"))


class UITest(unittest.TestCase):
    """Smoke test of the Flask UI with a stubbed core."""

    def test_login_and_csrf(self) -> None:
        try:
            import flask  # noqa: F401
        except ImportError:
            self.skipTest("Flask not installed")
        from liis.ui.app import create_app
        from liis.ui.core_client import CoreClient

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ini = Path(tmp.name) / "liis.ini"
        ini.write_text(f"[ui]\nsecret_key_file={tmp.name}/key\ncookie_secure=false\n"
                       f"[paths]\nlog_dir={tmp.name}/log\n")
        cfg = load_config(str(ini))

        class StubCore(CoreClient):
            def request(self, method, path, actor, body=None, query=None):
                if path == "/v1/auth/verify":
                    ok = body["password"] == "good"
                    return {"ok": ok, "username": body["username"]}
                if path == "/v1/apps":
                    return {"apps": [], "groups": [], "unit_reachable": True}
                return {}

        app = create_app(cfg, StubCore("/nonexistent"))
        c = app.test_client()
        self.assertEqual(c.get("/").status_code, 302)
        r = c.get("/login")
        import re
        token = re.search(r'name="_csrf" value="([^"]+)"', r.get_data(as_text=True)).group(1)
        # missing CSRF -> 400
        self.assertEqual(c.post("/login", data={"username": "a", "password": "good"}).status_code, 400)
        # wrong password -> 401, then rate limit after 5
        for _ in range(5):
            self.assertEqual(c.post("/login", data={"_csrf": token, "username": "a",
                                                    "password": "bad"}).status_code, 401)
        self.assertEqual(c.post("/login", data={"_csrf": token, "username": "a",
                                                "password": "good"}).status_code, 429)
        # other user can log in
        r = c.post("/login", data={"_csrf": token, "username": "b", "password": "good"},
                   headers={"X-Real-IP": "203.0.113.9"})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(c.get("/").status_code, 200)


if __name__ == "__main__":
    unittest.main()
