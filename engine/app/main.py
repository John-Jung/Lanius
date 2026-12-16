"""Lanius engine entrypoint: mitmproxy + REST/WS API in one asyncio loop.

Usage::

    python -m app.main [--proxy-port 8080] [--api-port 12954]
    python -m app.main --doctor    # preflight report as JSON, then exit
    python -m app.main --migration-status    # pending schema upgrade as JSON
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import threading
import time
from typing import Any

from .config import Settings

logger = logging.getLogger(__name__)

# How often the watchdog checks that the shell is still alive. Two seconds
# is unnoticeable in use, but the tests wait for a real poll, so they set
# this lower rather than sleeping through the production interval.
PARENT_POLL_SECONDS = float(os.environ.get("LANIUS_PARENT_POLL_SECONDS", "2.0"))
# How long the watchdog lets the engine end traffic and save captures before
# it exits. That normally takes milliseconds; this only bounds a stuck one.
PREPARE_STOP_TIMEOUT_SECONDS = 2.0

# The application once ``main`` has built it, for the watchdog's last save.
_app: Any = None


def watch_parent(parent_pid: int) -> None:
    """Exit when the supervising process disappears.

    The desktop shell runs the engine as a sidecar. If the shell is killed
    hard (SIGKILL, crash), its cleanup never runs, and without this watchdog
    the proxy would keep holding its ports forever.

    The PID is explicit rather than ``os.getppid()`` because a frozen
    bootloader can sit between the engine and the desktop shell.
    """

    def _watch() -> None:
        while True:
            time.sleep(PARENT_POLL_SECONDS)
            if not _pid_alive(parent_pid):
                logger.warning("supervisor %s exited; shutting down", parent_pid)
                _prepare_exit()
                os._exit(0)

    thread = threading.Thread(target=_watch, name="parent-watchdog", daemon=True)
    thread.start()


def _supervisor_pid() -> int | None:
    """Which process are we meant to outlive, if any?

    ``LANIUS_SUPERVISOR_PID`` is what the desktop shell passes. Falling back
    to ``os.getppid()`` is racy: if the supervisor dies before we get here,
    the kernel has already reparented us and getppid() reports the reaper
    (pid 1 on macOS, or an arbitrary subreaper on Linux). Watching that pid
    would mean watching a process that never exits, so the watchdog would
    sleep forever and the engine would outlive the shell it was meant to
    follow. Treat a missing parent as "already orphaned" instead.
    """
    explicit = os.environ.get("LANIUS_SUPERVISOR_PID")
    if explicit:
        try:
            return int(explicit)
        except ValueError:
            logger.warning("ignoring malformed LANIUS_SUPERVISOR_PID %r", explicit)

    parent = os.getppid()
    if parent <= 1:
        return None  # reparented already: nothing meaningful left to watch
    return parent


def _prepare_exit() -> None:
    """End traffic and save captures, then let the caller exit at once.

    The store keeps every committed write through a hard exit (SQLite WAL),
    so this, not a full graceful shutdown, is what an exit must wait for.
    It also avoids signalling ourselves: on Windows ``os.kill`` with SIGINT
    or SIGTERM is TerminateProcess.
    """
    app = _app
    prepare = getattr(getattr(app, "state", None), "prepare_stop_from_thread", None)
    if prepare is None:
        return
    try:
        prepare(PREPARE_STOP_TIMEOUT_SECONDS)
    except Exception:
        logger.warning("could not save pending captures before exit", exc_info=True)


def _pid_alive(pid: int) -> bool:
    """Is this process still running?

    ``os.kill(pid, 0)`` is the POSIX probe. On Windows it raises for a pid
    that exists but has already exited, so query the process table instead.
    """
    if pid <= 1:
        return True  # no meaningful supervisor to watch

    if os.name == "nt":
        return _pid_alive_windows(pid)

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists but owned by someone else
    return True


def _pid_alive_windows(pid: int) -> bool:
    import ctypes

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    STILL_ACTIVE = 259

    kernel32 = _kernel32()

    # A HANDLE is pointer-sized. ctypes defaults every return value to
    # c_int, which would truncate it on 64-bit Windows and leave us closing
    # a bogus handle, so the signatures are declared explicitly.
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.GetExitCodeProcess.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_ulong),
    ]

    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return False
    try:
        code = ctypes.c_ulong()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        return code.value == STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def _kernel32():  # pragma: no cover - trivial, and Windows only
    """Indirection so the Win32 probe can be tested on any platform."""
    import ctypes

    return ctypes.windll.kernel32  # type: ignore[attr-defined]


def parse_args(argv: list[str] | None = None) -> tuple[Settings, bool, str | None]:
    """Settings, whether to watch the parent, and a one-shot command if any."""
    parser = argparse.ArgumentParser(prog="lanius-engine")
    defaults = Settings.from_env()
    parser.add_argument("--proxy-host", default=defaults.proxy_host)
    parser.add_argument("--proxy-port", type=int, default=defaults.proxy_port)
    parser.add_argument("--api-host", default=defaults.api_host)
    parser.add_argument("--api-port", type=int, default=defaults.api_port)
    parser.add_argument("--db", dest="db_path", default=None)
    parser.add_argument("--log-level", default=defaults.log_level)
    parser.add_argument(
        "--watch-parent",
        action="store_true",
        help="exit when the launching process does (used by the desktop shell)",
    )
    parser.add_argument(
        "--doctor",
        action="store_true",
        help="print preflight checks as JSON and exit, without opening a project",
    )
    parser.add_argument(
        "--migration-status",
        action="store_true",
        help="print whether the project database needs a schema upgrade, and exit",
    )
    args = parser.parse_args(argv)
    settings = Settings(
        proxy_host=args.proxy_host,
        proxy_port=args.proxy_port,
        startup_proxy=defaults.startup_proxy,
        api_host=args.api_host,
        api_port=args.api_port,
        api_token=defaults.api_token,
        disable_mcp=defaults.disable_mcp,
        db_path=args.db_path,
        log_level=args.log_level,
    )
    command = "doctor" if args.doctor else "migration-status" if args.migration_status else None
    return settings, bool(args.watch_parent), command


def main(argv: list[str] | None = None) -> None:
    settings, watch, command = parse_args(argv)
    if command == "doctor":
        from . import doctor as preflight

        json.dump(preflight.run(settings), sys.stdout)
        sys.stdout.write("\n")
        return
    if command == "migration-status":
        from .db.schema import migration_status

        json.dump(migration_status(settings.db_path), sys.stdout)
        sys.stdout.write("\n")
        return
    logging.basicConfig(
        level=settings.log_level.upper(),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    if watch or os.environ.get("LANIUS_WATCH_PARENT") == "1":
        supervisor = _supervisor_pid()
        if supervisor is None:
            logger.warning("no supervisor to watch; continuing unsupervised")
        else:
            watch_parent(supervisor)
    # Imported here so --doctor can still report on a broken mitmproxy install.
    import uvicorn

    from .api import create_app

    global _app
    app = create_app(settings)
    _app = app
    uvicorn.run(
        app,
        host=settings.api_host,
        port=settings.api_port,
        log_level=settings.log_level,
    )


if __name__ == "__main__":  # pragma: no cover
    main()
