"""Configuration loading for LIIS (INI based)."""

from __future__ import annotations

import configparser
import os
from dataclasses import dataclass
from pathlib import Path

DEFAULT_CONFIG_PATH = "/etc/liis/liis.ini"


@dataclass(frozen=True)
class Config:
    """Immutable runtime configuration."""

    unit_socket: str
    core_socket: str
    core_socket_group: str
    ui_bind: str
    db_path: str
    webapps_root: Path
    apps_venv_root: Path
    log_dir: Path
    unit_log: Path
    app_user_prefix: str
    pip_timeout: int
    unit_timeout: int
    default_workers_max: int
    max_workers_limit: int
    login_max_attempts: int
    login_window_seconds: int
    session_lifetime_minutes: int
    secret_key_file: str
    cookie_secure: bool


def load_config(path: str | None = None) -> Config:
    """Load configuration from ``path`` or ``$LIIS_CONFIG`` or the default path.

    Missing options fall back to sane defaults so a minimal file works.
    """
    cfg_path = path or os.environ.get("LIIS_CONFIG") or DEFAULT_CONFIG_PATH
    parser = configparser.ConfigParser(interpolation=None)
    if Path(cfg_path).is_file():
        parser.read(cfg_path, encoding="utf-8")

    def get(section: str, key: str, default: str) -> str:
        return parser.get(section, key, fallback=default).strip()

    def get_int(section: str, key: str, default: int) -> int:
        try:
            return int(get(section, key, str(default)))
        except ValueError:
            return default

    def get_bool(section: str, key: str, default: bool) -> bool:
        return get(section, key, str(default)).lower() in ("1", "true", "yes", "on")

    log_dir = Path(get("paths", "log_dir", "/var/log/liis"))
    return Config(
        unit_socket=get("unit", "control_socket", "/var/run/control.unit.sock"),
        core_socket=get("core", "socket", "/run/liis/core.sock"),
        core_socket_group=get("core", "socket_group", "liis-admins"),
        ui_bind=get("ui", "bind", "127.0.0.1:8000"),
        db_path=get("paths", "db", "/var/lib/liis/liis.db"),
        webapps_root=Path(get("paths", "webapps_root", "/opt/webapps")),
        apps_venv_root=Path(get("paths", "venv_root", "/var/lib/liis/venvs")),
        log_dir=log_dir,
        unit_log=Path(get("unit", "log_file", "/var/log/unit.log")),
        app_user_prefix=get("core", "app_user_prefix", "liisapp-"),
        pip_timeout=get_int("core", "pip_timeout", 900),
        unit_timeout=get_int("unit", "timeout", 15),
        default_workers_max=get_int("core", "default_workers_max", 4),
        max_workers_limit=get_int("core", "max_workers_limit", 64),
        login_max_attempts=get_int("ui", "login_max_attempts", 5),
        login_window_seconds=get_int("ui", "login_window_seconds", 300),
        session_lifetime_minutes=get_int("ui", "session_lifetime_minutes", 60),
        secret_key_file=get("ui", "secret_key_file", "/etc/liis/ui_secret_key"),
        cookie_secure=get_bool("ui", "cookie_secure", True),
    )
