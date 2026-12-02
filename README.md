# LIIS - Linux Internet Information Service

A centralized web control panel (Flask) for managing WSGI applications on
**Debian 13**, modelled on the IIS Manager experience. An administrator provides
only an **application name, directory and binding**; LIIS creates the virtualenv,
installs requirements, creates a dedicated system user, configures **NGINX Unit**
and manages the lifecycle (start / stop / recycle / on-demand workers).

## Architecture

```
                         HTTPS
   Browser  ------------------------------>  NGINX  (TLS, reverse proxy)
                                                |
                                       127.0.0.1:8000
                                                |
                          +---------------------v----------------------+
                          |  liis-ui  (user: liis-ui, non-privileged)  |
                          |  Gunicorn + Flask + Jinja2                 |
                          |  auth, CSRF, rate limit, UI validation     |
                          +---------------------+----------------------+
                                                |  JSON over unix socket
                                  /run/liis/core.sock (0770 root:liis-admins)
                                                |
                          +---------------------v----------------------+
   liisctl  ------------->|  liis-core  (root, stdlib http.server)     |
   (liis-admins)          |  re-validation, useradd, venv, pip,        |
                          |  SQLite registry, audit, reconciliation    |
                          +--------+----------------------+------------+
                                   |                      |
                    /var/lib/liis/liis.db      Unit control socket (JSON API)
                       (SQLite registry)       /var/run/control.unit.sock
                                                          |
                          +-------------------------------v------------+
                          |  NGINX Unit                                |
                          |  listeners -> routes -> application pools  |
                          |  (dynamic processes, idle_timeout, users)  |
                          +----+------------------+------------------+-+
                               |                  |                  |
                         app A (user        app B (user        app C ...
                         liisapp-a)         liisapp-b)         /opt/webapps/<name>
```

### Filesystem layout

| Path                          | Purpose                                              |
|-------------------------------|------------------------------------------------------|
| `/opt/liis`                   | LIIS code and its own venv (`/opt/liis/venv`)        |
| `/etc/liis/liis.ini`          | Configuration                                        |
| `/var/lib/liis`               | SQLite DB (`liis.db`, 0600) and per-app venvs (`venvs/`); dir is 0711 so app users can reach their venv |
| `/var/log/liis`               | `core.log`, `ui.log`, `deploy/<app>.log`             |
| `/run/liis`                   | `core.sock`                                          |
| `/opt/webapps/<app_name>`     | Managed application source code (never deleted)      |

### Assumptions

* Debian 13 (trixie), system Python 3.13, systemd, root access for installation.
* NGINX Unit comes from the official NGINX repository (`packages.nginx.org/unit`).
  That repository does not publish a `trixie` build, so the installer uses the
  `bookworm` one. It only ships `unit-python3.11`, which does not match Debian 13's
  Python 3.13: when `unit-python<ver>` is not available, `install.sh` **compiles the
  Python module from the Unit sources (same version as the installed `unit` package,
  downloaded from GitHub)** and installs it to `/usr/lib/unit/modules`. This needs
  `build-essential`, `libpython3.13-dev`, `libssl-dev` and `libpcre2-dev` (installed
  automatically). **Note:** the upstream NGINX Unit project has been archived; the
  repository may stop receiving updates. LIIS only relies on the stable JSON control
  API.
* Unit's control socket is `/var/run/control.unit.sock` (Debian package default).
  Unit runs as root so it can switch to each app's dedicated user.
* Per-app virtualenvs live in `/var/lib/liis/venvs/<app>` (outside the source tree so
  deleting a venv can never touch source code). Venvs are created with the system
  Python, so the Unit Python module and the venv interpreter match.
* Application directories must be readable by the dedicated app user
  (e.g. `chmod -R o+rX /opt/webapps/<app>`); LIIS warns in the deployment log.
* One binding per application. Bindings: `8081` (any address), `ip:port`,
  `hostname` (port 80) or `hostname:port`. Hostname bindings are implemented with a
  Unit route `liis-<port>` containing one `match.host` step per hostname; several apps
  may therefore share a port when they use different hostnames.
* "Stop" unpublishes the application and listener from Unit (so the app is truly
  offline); "Start" re-publishes them. "Recycle" uses Unit's graceful
  `/control/applications/<name>/restart`.
* Status values: `running` (processes alive), `idle` (configured, on-demand, no
  process yet), `stopped`, `failed`, `deploying`, `missing` (active in registry, absent
  in Unit), `unknown` (Unit unreachable).
* Uptime is measured from the last state change of the application.
* Passwords are hashed with the stdlib `hashlib.scrypt` (memory-hard) to avoid extra
  dependencies; Flask and Gunicorn are the only third-party packages.
* The login rate limiter is in memory; therefore Gunicorn runs with one worker process
  and several threads.

## Project tree

```
LIIS/
├── README.md  LICENSE  .gitignore  requirements.txt  install.sh
├── etc/liis.ini
├── deploy/
│   ├── liis-core.service
│   ├── liis-ui.service
│   └── nginx-liis.conf.example
├── tests/test_core.py
└── liis/
    ├── common/   config.py db.py logging_setup.py passwords.py unixhttp.py validation.py
    ├── core/     server.py service.py sysops.py unit_client.py
    ├── cli/      liisctl.py
    └── ui/       app.py core_client.py wsgi.py
                  templates/ (base, login, dashboard, _apps_rows, app_new,
                              app_detail, reconcile, audit, error)
                  static/    (liis.css, liis.js)
```

## Installation (Debian 13)

```bash
git clone <your-repo-url> LIIS && cd LIIS
sudo ./install.sh                       # idempotent; re-run to upgrade
sudo liisctl init --username admin      # prompts for a password (min. 10 chars)
sudo liisctl status
```

Then configure NGINX with TLS:

```bash
sudo cp /etc/nginx/sites-available/liis.conf.example /etc/nginx/sites-available/liis.conf
sudo editor /etc/nginx/sites-available/liis.conf    # server_name + certificate paths
sudo ln -s /etc/nginx/sites-available/liis.conf /etc/nginx/sites-enabled/liis.conf
sudo nginx -t && sudo systemctl reload nginx
```

Deploy a first application:

```bash
sudo mkdir -p /opt/webapps/hello
sudo tee /opt/webapps/hello/app.py >/dev/null <<'EOF'
def app(environ, start_response):
    start_response("200 OK", [("Content-Type", "text/plain")])
    return [b"hello from LIIS\n"]
EOF
sudo chmod -R o+rX /opt/webapps/hello
```

Open the UI, choose **Add app**, enter name `hello`, path `/opt/webapps/hello`,
binding `8081`, then `curl http://127.0.0.1:8081/`.

The web UI listens on **`127.0.0.1:8000`** by default (`[ui] bind` in
`/etc/liis/liis.ini`; a unix socket such as `unix:/run/liis/ui.sock` is also accepted).
To use it directly over plain HTTP on the local machine, set `cookie_secure = false`
in the same file and `sudo systemctl restart liis-ui`, then open
`http://127.0.0.1:8000/`. Never do this in production or on a non-loopback address.

### Operations

| Task                  | Command                                              |
|-----------------------|------------------------------------------------------|
| Core / UI logs        | `/var/log/liis/core.log`, `/var/log/liis/ui.log`     |
| Deployment logs       | `/var/log/liis/deploy/<app>.log`                     |
| Restart services      | `systemctl restart liis-core liis-ui`                |
| Detect drift          | UI -> *Reconcile*                                    |
| Create another admin  | `sudo liisctl init --username alice`                 |

## Security model

* **Two-process split.** All privileged work (useradd, venv, pip, Unit API) happens in
  `liis-core` (root). The web tier (`liis-ui`) runs as an unprivileged, sandboxed user
  and has no capability other than talking to the core socket.
* **The core socket is root-equivalent.** Anyone who can write to
  `/run/liis/core.sock` (mode 0770, group `liis-admins`) can create users, run `pip`
  (arbitrary code execution as root through package build scripts) and reconfigure
  Unit. Only add fully trusted accounts to `liis-admins`. The `liis-ui` user is a
  member, so a compromise of the UI process is a compromise of the host - keep the UI
  patched, behind TLS and ideally restricted to an admin network.
* **Authentication.** scrypt-hashed passwords with per-user salt, constant-time
  comparison, timing equalisation for unknown users, `HttpOnly` + `Secure` +
  `SameSite=Strict` session cookies, 60-minute session lifetime, per-IP and
  per-username login rate limiting (5 failures / 5 min by default).
* **CSRF.** Every state-changing request (forms and `fetch`) must carry the
  session-bound token (`_csrf` field or `X-CSRF-Token` header); comparison is
  constant-time.
* **Dual-layer validation.** The UI validates, the core re-validates with the same
  code: strict regex for names, bounded integers, binding parser, and
  `Path.resolve(strict=True)` plus an ancestor check so application paths must be
  existing directories strictly inside `/opt/webapps` (symlink escapes rejected).
* **No shell.** All subprocess calls use argument lists and a minimal environment;
  entry points are detected by parsing source with `ast` - app code is never imported
  by LIIS.
* **Least privilege for apps.** Each app runs as its own `--system` user with no login
  shell; Unit drops privileges per app. The source tree is never modified or deleted.
* **Consistency.** Registry rows move to `active` only after Unit accepted the config.
  Failed deployments are rolled back in Unit and recorded as `failed` with the error.
  Updates write to the registry only after Unit accepted them.
* **Secrets.** Passwords are never logged or placed on command lines; the session key
  lives in `/etc/liis/ui_secret_key` (0600, owned by `liis-ui`); the DB is 0600 root.
* **Audit.** Every operation (including logins and bulk actions) is stored in
  `audit_logs` with user, action, target, outcome and UTC timestamp.
* **Hardening of the UI.** CSP without inline scripts/styles, `X-Frame-Options: DENY`,
  `nosniff`, `no-store`, strict `systemd` sandboxing.
* **Known limits.** `pip install -r requirements.txt` runs as root inside the core;
  only deploy applications you trust. Rate limiting is per Gunicorn process.

## Development / tests

```bash
python3 -m unittest discover -s tests -v
```

The tests run the core against a fake in-process Unit server on a temporary socket.

## License

MIT - see [LICENSE](LICENSE).

```
MIT License

Copyright (c) 2026 LIIS contributors

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, ... (full text in the LICENSE file)
```
