"""Start the web UI with Gunicorn using the bind address from ``liis.ini``.

Usage: ``python -m liis.ui.serve`` (used by ``liis-ui.service``).
"""

from __future__ import annotations

import os
import sys

from liis.common.config import load_config


def main() -> None:
    cfg = load_config()
    bind = cfg.ui_bind
    args = [
        "gunicorn",
        "--workers", "1",
        "--threads", "8",
        "--timeout", "1200",
        "--bind", bind,
        "--access-logfile", str(cfg.log_dir / "ui-access.log"),
        "--error-logfile", str(cfg.log_dir / "ui-error.log"),
    ]
    if bind.startswith("unix:"):
        args += ["--umask", "0007"]
    args.append("liis.ui.wsgi:app")
    gunicorn = os.path.join(os.path.dirname(sys.executable), "gunicorn")
    os.execv(gunicorn, args)


if __name__ == "__main__":
    main()
