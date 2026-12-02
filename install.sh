#!/usr/bin/env bash
# LIIS installer for Debian 13 (trixie). Idempotent: safe to run repeatedly.
#
#   sudo ./install.sh [--no-nginx-site] [--skip-unit-repo]
#
# Steps: NGINX Unit repo + packages, users/groups/dirs, venv, config,
# systemd services, example NGINX config.
set -euo pipefail

if [[ $EUID -ne 0 ]]; then
    echo "This installer must run as root." >&2
    exit 1
fi

SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PREFIX=/opt/liis
CONF_DIR=/etc/liis
STATE_DIR=/var/lib/liis
LOG_DIR=/var/log/liis
RUN_DIR=/run/liis
WEBAPPS=/opt/webapps
SKIP_UNIT_REPO=0
INSTALL_SITE=1

for arg in "$@"; do
    case "$arg" in
        --skip-unit-repo) SKIP_UNIT_REPO=1 ;;
        --no-nginx-site) INSTALL_SITE=0 ;;
        -h|--help) sed -n '2,8p' "$0"; exit 0 ;;
        *) echo "Unknown option: $arg" >&2; exit 2 ;;
    esac
done

log() { printf '\033[1;32m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m!!\033[0m %s\n' "$*" >&2; }

# --------------------------------------------------------------------------
# 1. Packages and repositories
# --------------------------------------------------------------------------
export DEBIAN_FRONTEND=noninteractive
log "Installing base packages"
apt-get update -qq
apt-get install -y --no-install-recommends \
    ca-certificates curl gnupg python3 python3-venv python3-pip nginx >/dev/null

# NGINX Unit: Debian 13 does not ship Unit in its main archive; the official
# packages come from packages.nginx.org/unit (Debian 'bookworm' builds are
# used when 'trixie' is not published yet).
if ! dpkg -s unit >/dev/null 2>&1; then
    if [[ $SKIP_UNIT_REPO -eq 0 ]]; then
        log "Configuring the official NGINX Unit repository"
        install -d -m 0755 /usr/share/keyrings
        curl -fsSL https://unit.nginx.org/keys/nginx-keyring.gpg \
            -o /usr/share/keyrings/nginx-keyring.gpg.tmp
        gpg --batch --yes --dearmor </usr/share/keyrings/nginx-keyring.gpg.tmp \
            >/usr/share/keyrings/nginx-keyring.gpg 2>/dev/null \
            || cp /usr/share/keyrings/nginx-keyring.gpg.tmp /usr/share/keyrings/nginx-keyring.gpg
        rm -f /usr/share/keyrings/nginx-keyring.gpg.tmp
        codename="$(. /etc/os-release && echo "${VERSION_CODENAME:-trixie}")"
        repo_codename="$codename"
        if ! curl -fsI "https://packages.nginx.org/unit/debian/dists/${codename}/Release" >/dev/null 2>&1; then
            warn "No Unit repo for '${codename}', falling back to 'bookworm'"
            repo_codename=bookworm
        fi
        cat >/etc/apt/sources.list.d/unit.list <<EOF
deb [signed-by=/usr/share/keyrings/nginx-keyring.gpg] https://packages.nginx.org/unit/debian/ ${repo_codename} unit
EOF
        apt-get update -qq
    fi
fi

PY_MM="$(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])')"
log "Installing NGINX Unit with Python ${PY_MM} module"
apt-get install -y unit >/dev/null

# The official repository only publishes Python modules for the interpreters of
# the distribution it targets (bookworm: 3.11). When no package matches the
# system Python, the module is compiled from the Unit sources that correspond
# exactly to the installed 'unit' package version.
MODULES_DIR=/usr/lib/unit/modules
MODULE_BEFORE="$(ls -l --time-style=+%s "$MODULES_DIR"/python*.unit.so 2>/dev/null || true)"
if ! apt-get install -y "unit-python${PY_MM}" >/dev/null 2>&1; then
    if [[ -f "$MODULES_DIR/python${PY_MM}.unit.so" ]]; then
        log "Python ${PY_MM} module for Unit already present"
    else
        warn "unit-python${PY_MM} package not available: building the module from source"
        UNIT_VERSION="$(dpkg-query -W -f='${Version}' unit | sed 's/-.*//')"
        apt-get install -y --no-install-recommends build-essential "libpython${PY_MM}-dev" \
            python3-dev libssl-dev libpcre2-dev >/dev/null
        BUILD_DIR="$(mktemp -d)"
        trap 'rm -rf "$BUILD_DIR"' EXIT
        curl -fsSL "https://codeload.github.com/nginx/unit/tar.gz/refs/tags/${UNIT_VERSION}" \
            -o "$BUILD_DIR/unit.tar.gz"
        tar -xzf "$BUILD_DIR/unit.tar.gz" -C "$BUILD_DIR"
        (
            cd "$BUILD_DIR/unit-${UNIT_VERSION}"
            ./configure --prefix=/usr --modulesdir="$MODULES_DIR" --openssl >/dev/null
            ./configure python --config="python${PY_MM}-config" --module="python${PY_MM}" >/dev/null
            make -j"$(nproc)" "python${PY_MM}" >/dev/null
            install -d -m 0755 "$MODULES_DIR"
            install -m 0755 "build/lib/unit/modules/python${PY_MM}.unit.so" \
                "$MODULES_DIR/python${PY_MM}.unit.so"
        )
        rm -rf "$BUILD_DIR"
        trap - EXIT
        [[ -f "$MODULES_DIR/python${PY_MM}.unit.so" ]] || {
            echo "Cannot build the Unit Python ${PY_MM} module." >&2
            exit 1
        }
        log "Built $MODULES_DIR/python${PY_MM}.unit.so (Unit ${UNIT_VERSION})"
    fi
fi

# --------------------------------------------------------------------------
# 2. Users, groups, directories
# --------------------------------------------------------------------------
log "Creating users and groups"
getent group liis-admins >/dev/null || groupadd --system liis-admins
getent group liis-ui >/dev/null || groupadd --system liis-ui
id -u liis-ui >/dev/null 2>&1 || useradd --system --gid liis-ui --no-create-home \
    --home-dir /nonexistent --shell /usr/sbin/nologin --comment "LIIS web UI" liis-ui
id -nG liis-ui | tr ' ' '\n' | grep -qx liis-admins || usermod -aG liis-admins liis-ui
# NGINX (www-data) may connect to the UI when it is bound to a unix socket (group liis-ui)
id -nG www-data | tr ' ' '\n' | grep -qx liis-ui || usermod -aG liis-ui www-data

log "Creating directories"
install -d -m 0755 -o root -g root "$PREFIX"
install -d -m 0755 -o root -g root "$CONF_DIR"
# $STATE_DIR must be traversable (--x) by everyone: Unit switches to each app's
# dedicated user *before* initialising Python, and that user must reach its venv in
# $STATE_DIR/venvs. The directory cannot be listed, and liis.db stays 0600 root.
install -d -m 0711 -o root -g root "$STATE_DIR"
install -d -m 0755 -o root -g root "$STATE_DIR/venvs"
chmod 0711 "$STATE_DIR"
install -d -m 0770 -o root -g liis-ui "$LOG_DIR"
install -d -m 0755 -o root -g root "$LOG_DIR/deploy"
install -d -m 0755 -o root -g root "$WEBAPPS"
# Socket directory (tmpfs): recreated at boot by systemd-tmpfiles.
printf 'd /run/liis 0775 root liis-admins -\n' >/etc/tmpfiles.d/liis.conf
systemd-tmpfiles --create /etc/tmpfiles.d/liis.conf

# --------------------------------------------------------------------------
# 3. Code and virtualenv
# --------------------------------------------------------------------------
log "Deploying code to $PREFIX"
rm -rf "$PREFIX/liis"
cp -a "$SRC_DIR/liis" "$PREFIX/liis"
find "$PREFIX/liis" -name '__pycache__' -type d -prune -exec rm -rf {} +
chown -R root:root "$PREFIX/liis"
chmod -R go-w "$PREFIX/liis"
install -m 0644 "$SRC_DIR/requirements.txt" "$PREFIX/requirements.txt"

if [[ ! -x "$PREFIX/venv/bin/python" ]]; then
    log "Creating virtualenv $PREFIX/venv"
    python3 -m venv "$PREFIX/venv"
fi
log "Installing Python dependencies (Flask, Gunicorn)"
"$PREFIX/venv/bin/pip" install --quiet --disable-pip-version-check -r "$PREFIX/requirements.txt"

# liisctl wrapper
cat >/usr/local/bin/liisctl <<'EOF'
#!/bin/sh
export PYTHONPATH=/opt/liis
export LIIS_CONFIG="${LIIS_CONFIG:-/etc/liis/liis.ini}"
exec /opt/liis/venv/bin/python -m liis.cli.liisctl "$@"
EOF
chmod 0755 /usr/local/bin/liisctl

# --------------------------------------------------------------------------
# 4. Configuration (never overwrite an existing config)
# --------------------------------------------------------------------------
if [[ ! -f "$CONF_DIR/liis.ini" ]]; then
    log "Installing default configuration"
    install -m 0644 "$SRC_DIR/etc/liis.ini" "$CONF_DIR/liis.ini"
else
    log "Keeping existing $CONF_DIR/liis.ini"
fi
if [[ ! -f "$CONF_DIR/ui_secret_key" ]]; then
    log "Generating UI session key"
    umask 077
    head -c 32 /dev/urandom >"$CONF_DIR/ui_secret_key"
fi
chown liis-ui:liis-ui "$CONF_DIR/ui_secret_key"
chmod 0600 "$CONF_DIR/ui_secret_key"

# Warn when serving over plain HTTP is configured
grep -qE '^\s*cookie_secure\s*=\s*false' "$CONF_DIR/liis.ini" \
    && warn "cookie_secure=false: only acceptable for testing without TLS."

# --------------------------------------------------------------------------
# 5. systemd
# --------------------------------------------------------------------------
log "Installing systemd services"
install -m 0644 "$SRC_DIR/deploy/liis-core.service" /etc/systemd/system/liis-core.service
install -m 0644 "$SRC_DIR/deploy/liis-ui.service" /etc/systemd/system/liis-ui.service
systemctl daemon-reload

systemctl enable --now unit.service >/dev/null 2>&1 || systemctl enable --now unit >/dev/null 2>&1 \
    || warn "Could not enable the NGINX Unit service; check 'systemctl status unit'."
# Unit loads language modules only at startup: restart it when the module set
# changed (or was never loaded), otherwise "python X.Y" is "not found" on PUT.
MODULE_AFTER="$(ls -l --time-style=+%s "$MODULES_DIR"/python*.unit.so 2>/dev/null || true)"
if [[ "$MODULE_BEFORE" != "$MODULE_AFTER" ]] \
    || [[ -n "$(find "$MODULES_DIR" -name "python${PY_MM}.unit.so" -newer /run/unit.pid 2>/dev/null)" ]]; then
    log "Restarting NGINX Unit to load the Python ${PY_MM} module"
    systemctl restart unit.service >/dev/null 2>&1 || systemctl restart unit >/dev/null 2>&1 \
        || warn "Could not restart NGINX Unit."
fi
systemctl enable liis-core.service liis-ui.service >/dev/null
systemctl restart liis-core.service
sleep 1
systemctl restart liis-ui.service

# --------------------------------------------------------------------------
# 6. NGINX example site
# --------------------------------------------------------------------------
install -d -m 0755 /etc/nginx/sites-available
install -m 0644 "$SRC_DIR/deploy/nginx-liis.conf.example" /etc/nginx/sites-available/liis.conf.example
if [[ $INSTALL_SITE -eq 1 ]]; then
    log "Example NGINX config installed at /etc/nginx/sites-available/liis.conf.example"
    log "Edit server_name/certificates, copy to /etc/nginx/sites-available/liis.conf, enable it, then:"
    log "    nginx -t && systemctl reload nginx"
fi

# --------------------------------------------------------------------------
# 7. Summary
# --------------------------------------------------------------------------
echo
log "Installation complete."
echo "  1. Create the first UI administrator:   sudo liisctl init --username admin"
echo "  2. Check status:                        sudo liisctl status"
echo "  3. Put your apps under ${WEBAPPS}/<name> (needs wsgi.py or app.py)."
echo "  4. Configure NGINX with TLS (see /etc/nginx/sites-available/liis.conf.example)."
echo "  Add trusted operators to run liisctl:   usermod -aG liis-admins <user>   (== root access!)"
