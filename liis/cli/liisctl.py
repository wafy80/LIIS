"""``liisctl``: administrative command line interface.

Talks to liis-core over its Unix socket. The invoking user must be a member of
the ``liis-admins`` group (or root). Passwords are read with ``getpass`` and are
never accepted on the command line.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
from typing import Optional

from liis.common.config import load_config
from liis.common.passwords import WeakPassword, check_policy
from liis.common.unixhttp import UnixHTTPError, request_json
from liis.common.validation import ValidationError, validate_username


def _call(method: str, path: str, body: Optional[dict] = None) -> dict:
    cfg = load_config()
    try:
        status, data = request_json(cfg.core_socket, method, path, body, timeout=30)
    except UnixHTTPError as exc:
        raise SystemExit(
            f"Cannot reach liis-core at {cfg.core_socket}: {exc}\n"
            "Is the service running (systemctl status liis-core) and are you in group 'liis-admins'?"
        ) from None
    if status >= 400:
        msg = data.get("message") if isinstance(data, dict) else str(data)
        raise SystemExit(f"Error ({status}): {msg}")
    return data if isinstance(data, dict) else {}


def cmd_init(args: argparse.Namespace) -> int:
    """Create a UI administrator with a hashed password."""
    try:
        username = validate_username(args.username)
    except ValidationError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    if args.password_stdin:
        password = sys.stdin.readline().rstrip("\n")
    else:
        password = getpass.getpass("Password: ")
        if password != getpass.getpass("Repeat password: "):
            print("Error: passwords do not match.", file=sys.stderr)
            return 2
    try:
        check_policy(password)
    except WeakPassword as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    _call("POST", "/v1/admins", {"username": username, "password": password})
    print(f"Admin user '{username}' created.")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    """Print core / Unit health and a registry summary."""
    data = _call("GET", "/v1/status")
    if args.json:
        print(json.dumps(data, indent=2))
        return 0
    apps = data.get("apps", {})
    print(f"liis-core      : {data.get('core')} (uptime {data.get('uptime_seconds')}s)")
    print(f"NGINX Unit     : {'reachable' if data.get('unit_reachable') else 'UNREACHABLE'}")
    print(f"UI admins      : {data.get('admins')}")
    print("Applications   : " + (", ".join(f"{k}={v}" for k, v in sorted(apps.items())) or "none"))
    return 0 if data.get("unit_reachable") else 1


def build_parser() -> argparse.ArgumentParser:
    """Build the argument parser."""
    parser = argparse.ArgumentParser(prog="liisctl", description="LIIS command line tool")
    sub = parser.add_subparsers(dest="command", required=True)
    p_init = sub.add_parser("init", help="create a UI administrator")
    p_init.add_argument("--username", default="admin", help="admin username (default: admin)")
    p_init.add_argument("--password-stdin", action="store_true",
                        help="read the password from the first line of stdin")
    p_init.set_defaults(func=cmd_init)
    p_status = sub.add_parser("status", help="show LIIS status")
    p_status.add_argument("--json", action="store_true", help="machine readable output")
    p_status.set_defaults(func=cmd_status)
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    """Entry point."""
    args = build_parser().parse_args(argv)
    os.umask(0o077)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
