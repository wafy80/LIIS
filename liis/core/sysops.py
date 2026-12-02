"""Privileged system operations: users, virtualenvs, pip, entry-point detection.

Every subprocess call uses an argument list (never ``shell=True``).
"""

from __future__ import annotations

import ast
import logging
import os
import pwd
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Optional, TextIO

log = logging.getLogger("liis.core.sysops")


class SysOpError(Exception):
    """A system operation failed; message is safe to show to the admin."""


def run_logged(args: list[str], logfile: TextIO, timeout: int, cwd: Optional[str] = None) -> None:
    """Run ``args`` appending combined stdout/stderr to ``logfile``.

    Raises :class:`SysOpError` containing the tail of the output on failure.
    """
    logfile.write(f"$ {' '.join(args)}\n")
    logfile.flush()
    try:
        proc = subprocess.run(
            args,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout,
            cwd=cwd,
            check=False,
            text=True,
            errors="replace",
            env={"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
                 "LANG": "C.UTF-8", "PIP_DISABLE_PIP_VERSION_CHECK": "1",
                 "PIP_NO_INPUT": "1"},
        )
    except subprocess.TimeoutExpired:
        logfile.write(f"!! timed out after {timeout}s\n")
        raise SysOpError(f"Command timed out after {timeout}s: {args[0]}") from None
    except OSError as exc:
        raise SysOpError(f"Cannot execute {args[0]}: {exc}") from exc
    logfile.write(proc.stdout or "")
    logfile.write(f"-- exit code {proc.returncode}\n")
    logfile.flush()
    if proc.returncode != 0:
        tail = "\n".join((proc.stdout or "").strip().splitlines()[-15:])
        raise SysOpError(f"{Path(args[0]).name} failed (exit {proc.returncode}):\n{tail}")


# -- entry point -------------------------------------------------------------
_CALLABLE_CANDIDATES = ("application", "app")


def detect_entry_point(app_dir: Path) -> tuple[str, str]:
    """Detect ``(module, callable)`` from ``wsgi.py`` or ``app.py``.

    The source is parsed with :mod:`ast` (never imported/executed) and the first
    of ``application`` / ``app`` found at module level is used. ``wsgi.py`` takes
    precedence over ``app.py``.
    """
    for fname in ("wsgi.py", "app.py"):
        candidate = app_dir / fname
        if not candidate.is_file():
            continue
        try:
            tree = ast.parse(candidate.read_text(encoding="utf-8", errors="replace"))
        except SyntaxError as exc:
            raise SysOpError(f"{fname} has a syntax error: {exc}") from exc
        names: set[str] = set()
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        names.add(target.id)
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                names.add(node.target.id)
            elif isinstance(node, (ast.FunctionDef, ast.ClassDef)):
                names.add(node.name)
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                for alias in node.names:
                    names.add((alias.asname or alias.name).split(".")[0])
        for cand in _CALLABLE_CANDIDATES:
            if cand in names:
                return fname[:-3], cand
        raise SysOpError(
            f"{fname} found but it does not define a WSGI callable named "
            f"'application' or 'app'."
        )
    raise SysOpError("No entry point found: expected wsgi.py or app.py in the application directory.")


# -- users -------------------------------------------------------------------
def user_exists(username: str) -> bool:
    """Return True if a system user exists."""
    try:
        pwd.getpwnam(username)
        return True
    except KeyError:
        return False


def create_system_user(username: str, home: Path, logfile: TextIO) -> bool:
    """Create a dedicated system user via ``useradd --system``.

    Returns True if the user was created, False if it already existed.
    The account has no login shell and no home directory creation.
    """
    if user_exists(username):
        logfile.write(f"user {username} already exists, reusing\n")
        return False
    nologin = "/usr/sbin/nologin"
    run_logged(
        [
            "useradd", "--system", "--user-group", "--no-create-home",
            "--home-dir", str(home), "--shell", nologin,
            "--comment", "LIIS managed application", username,
        ],
        logfile,
        timeout=30,
    )
    return True


def delete_system_user(username: str, logfile: TextIO) -> None:
    """Delete a system user previously created by LIIS."""
    if not user_exists(username):
        return
    if pwd.getpwnam(username).pw_uid == 0:
        raise SysOpError("Refusing to delete uid 0.")
    run_logged(["userdel", username], logfile, timeout=30)


# -- venv --------------------------------------------------------------------
def create_venv(venv_dir: Path, logfile: TextIO, timeout: int) -> None:
    """Create a virtualenv using the system Python (``python3 -m venv``)."""
    venv_dir.parent.mkdir(parents=True, exist_ok=True)
    run_logged(["/usr/bin/python3", "-m", "venv", str(venv_dir)], logfile, timeout)


def install_requirements(venv_dir: Path, app_dir: Path, logfile: TextIO, timeout: int) -> None:
    """Install ``requirements.txt`` (if present) into the venv with pip."""
    req = app_dir / "requirements.txt"
    pip = venv_dir / "bin" / "pip"
    if not req.is_file():
        logfile.write("no requirements.txt found, skipping pip install\n")
        hint = _guess_missing_requirements(app_dir)
        if hint:
            logfile.write(
                "WARNING: the application imports third-party packages "
                f"({', '.join(hint)}) but has no requirements.txt: the virtualenv will "
                "not contain them and Unit will report 'Failed to initialise config'. "
                "Add a requirements.txt to the application directory and redeploy.\n"
            )
        return
    run_logged(
        [str(pip), "install", "--no-input", "-r", str(req)],
        logfile,
        timeout,
        cwd=str(app_dir),
    )


def _guess_missing_requirements(app_dir: Path) -> list[str]:
    """Top-level imports of ``*.py`` files in ``app_dir`` that are not stdlib/local."""
    import ast

    local = {p.stem for p in app_dir.glob("*.py")} | {p.name for p in app_dir.iterdir() if p.is_dir()}
    found: set[str] = set()
    for src in app_dir.glob("*.py"):
        try:
            tree = ast.parse(src.read_text(encoding="utf-8", errors="replace"))
        except (SyntaxError, OSError):
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                found.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                found.add(node.module.split(".")[0])
    return sorted(found - local - set(sys.stdlib_module_names))


def remove_venv(venv_dir: Path, venv_root: Path) -> None:
    """Delete a venv directory, only if it is strictly inside ``venv_root``."""
    root = venv_root.resolve()
    target = venv_dir.resolve()
    if root not in target.parents:
        raise SysOpError("Refusing to delete a venv outside the venv root.")
    shutil.rmtree(target, ignore_errors=False)


def check_user_can_read(username: str, app_dir: Path) -> Optional[str]:
    """Return a warning string if ``username`` cannot read ``app_dir`` (best effort)."""
    try:
        info = pwd.getpwnam(username)
    except KeyError:
        return None
    st = app_dir.stat()
    mode = st.st_mode
    if mode & 0o005 == 0o005:
        return None
    if st.st_uid == info.pw_uid and mode & 0o500 == 0o500:
        return None
    return (
        f"Directory {app_dir} may not be readable by user '{username}'. "
        f"Grant read access (e.g. chmod o+rX or a shared group)."
    )


def detect_unit_python_type() -> str:
    """Return the Unit application ``type`` for the installed Python module.

    Debian's ``unit-python3.x`` packages register ``python 3.x``; if a matching
    module is installed we use the precise type, otherwise plain ``python3``.
    """
    major_minor = f"{sys.version_info.major}.{sys.version_info.minor}"
    for libdir in ("/usr/lib/unit/modules", "/usr/lib/x86_64-linux-gnu/unit/modules",
                   "/usr/lib/aarch64-linux-gnu/unit/modules"):
        if os.path.isdir(libdir):
            for entry in os.listdir(libdir):
                m = re.match(r"python(\d+\.\d+)\.unit\.so$", entry)
                if m:
                    return f"python {m.group(1)}"
    return f"python {major_minor}"
