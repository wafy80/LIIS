"""Strict input validation shared by liis-ui (layer 1) and liis-core (layer 2)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

APP_NAME_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,30}[a-z0-9])?$")
GROUP_NAME_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,30}[a-z0-9])?$")
HOSTNAME_RE = re.compile(
    r"^(?=.{1,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)(\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*$"
)
USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,32}$")

RESERVED_NAMES = frozenset({"liis", "root", "core", "ui", "status", "config", "control"})


class ValidationError(ValueError):
    """Raised when user supplied data is invalid."""


def validate_app_name(name: Any) -> str:
    """Validate an application name (lowercase letters, digits, hyphens)."""
    if not isinstance(name, str) or not APP_NAME_RE.fullmatch(name):
        raise ValidationError(
            "Application name must be 1-32 chars: lowercase letters, digits and "
            "hyphens, starting and ending with a letter or digit."
        )
    if name in RESERVED_NAMES:
        raise ValidationError(f"Application name '{name}' is reserved.")
    return name


def validate_group_name(name: Any) -> str:
    """Validate a group name (same alphabet as application names)."""
    if not isinstance(name, str) or not GROUP_NAME_RE.fullmatch(name):
        raise ValidationError(
            "Group name must be 1-32 chars: lowercase letters, digits and hyphens."
        )
    return name


def validate_username(name: Any) -> str:
    """Validate an admin username."""
    if not isinstance(name, str) or not USERNAME_RE.fullmatch(name):
        raise ValidationError(
            "Username must be 3-32 chars: letters, digits, '_', '.', '-'."
        )
    return name


def validate_int(value: Any, field: str, minimum: int, maximum: int) -> int:
    """Validate an integer in ``[minimum, maximum]``; rejects bools and floats."""
    if isinstance(value, bool):
        raise ValidationError(f"{field} must be an integer.")
    try:
        if isinstance(value, str):
            if not re.fullmatch(r"-?\d{1,9}", value.strip()):
                raise ValueError
            ivalue = int(value.strip())
        elif isinstance(value, int):
            ivalue = value
        else:
            raise ValueError
    except ValueError:
        raise ValidationError(f"{field} must be an integer.") from None
    if not minimum <= ivalue <= maximum:
        raise ValidationError(f"{field} must be between {minimum} and {maximum}.")
    return ivalue


def validate_binding(value: Any) -> dict[str, Any]:
    """Validate and normalise a binding description.

    Accepted forms (strings):
      * ``8080``               -> listener ``*:8080``
      * ``0.0.0.0:8080``       -> listener ``0.0.0.0:8080``
      * ``example.com``        -> hostname binding on port 80 (``*:80`` + host match)
      * ``example.com:8081``   -> hostname binding on port 8081

    Returns ``{"listener": "*:8080", "host": None | "example.com", "port": 8080}``.
    """
    if not isinstance(value, str) or not value.strip():
        raise ValidationError("Binding is required (port, host:port or hostname).")
    raw = value.strip().lower()
    if re.fullmatch(r"\d{1,5}", raw):
        port = validate_int(raw, "Port", 1, 65535)
        return {"listener": f"*:{port}", "host": None, "port": port}

    host, sep, port_s = raw.rpartition(":")
    if not sep:
        host, port = raw, 80
    else:
        port = validate_int(port_s, "Port", 1, 65535)
    if re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}", host):
        octets = [int(o) for o in host.split(".")]
        if any(o > 255 for o in octets):
            raise ValidationError("Invalid IPv4 address in binding.")
        return {"listener": f"{host}:{port}", "host": None, "port": port}
    if host == "*":
        return {"listener": f"*:{port}", "host": None, "port": port}
    if not HOSTNAME_RE.fullmatch(host):
        raise ValidationError("Invalid hostname in binding.")
    return {"listener": f"*:{port}", "host": host, "port": port}


def validate_app_path(value: Any, root: Path) -> Path:
    """Resolve ``value`` and ensure it is an existing directory inside ``root``.

    ``Path.resolve()`` follows symlinks, so a symlink escaping ``root`` is rejected.
    """
    if not isinstance(value, str) or not value.strip():
        raise ValidationError("Application path is required.")
    if "\x00" in value:
        raise ValidationError("Invalid application path.")
    root_resolved = root.resolve()
    try:
        resolved = Path(value.strip()).resolve(strict=True)
    except (FileNotFoundError, NotADirectoryError, RuntimeError, OSError):
        raise ValidationError("Application path does not exist.") from None
    if not resolved.is_dir():
        raise ValidationError("Application path must be a directory.")
    if resolved == root_resolved or root_resolved not in resolved.parents:
        raise ValidationError(f"Application path must be inside {root_resolved}.")
    return resolved
