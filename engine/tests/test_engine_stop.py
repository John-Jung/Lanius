"""The desktop shell's stop: save pending captures, then kill the engine.

The store runs SQLite in WAL mode, so every committed write survives a hard
kill. This runs the engine as a process, sends traffic through its proxy,
calls POST /api/prepare-stop, kills the process without any shutdown, and
reads the database it left behind.
"""

from __future__ import annotations

import contextlib
import http.client
import os
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ENGINE_DIR = Path(__file__).resolve().parents[1]
TOKEN = "engine-stop-test-token"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _api(port: int, method: str, path: str) -> int:
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        method=method,
        data=b"" if method == "POST" else None,
        headers={"Authorization": f"Bearer {TOKEN}"},
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        return response.status


class _Target(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 - http.server naming
        body = b"captured"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args: object) -> None:
        pass


@pytest.fixture()
def target():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Target)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server.server_address[1]
    server.shutdown()
    server.server_close()


@pytest.fixture()
def engine(tmp_path):
    api_port, proxy_port = _free_port(), _free_port()
    db_path = tmp_path / "project.sqlite"
    log_path = tmp_path / "engine.log"
    env = dict(
        os.environ,
        LANIUS_DATA_DIR=str(tmp_path / "data"),
        LANIUS_MITM_CONFDIR=str(tmp_path / "mitm"),
        LANIUS_API_TOKEN=TOKEN,
    )
    with open(log_path, "w", encoding="utf-8") as log:
        process = subprocess.Popen(
            [
                sys.executable, "-m", "app.main",
                "--api-port", str(api_port),
                "--proxy-port", str(proxy_port),
                "--db", str(db_path),
            ],
            cwd=ENGINE_DIR,
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        try:
            deadline = time.monotonic() + 60
            while True:
                with contextlib.suppress(OSError):
                    if _api(api_port, "GET", "/api/status") == 200:
                        break
                if process.poll() is not None or time.monotonic() > deadline:
                    pytest.fail("engine did not start:\n" + log_path.read_text("utf-8"))
                time.sleep(0.2)
            yield process, api_port, proxy_port, db_path
        finally:
            if process.poll() is None:
                process.kill()
            process.wait(10)


def _shell_prepare_stop(port: int) -> str:
    """Send the request exactly as the desktop shell writes it.

    Mirrors ``request_engine_prepare_stop_at`` in shell/src-tauri/src/lib.rs,
    including ``Host: localhost`` without a port, which the engine's Host
    allowlist must accept. A refusal there would silently send the shell
    down its fallback stop path.
    """
    request = (
        "POST /api/prepare-stop HTTP/1.1\r\nHost: localhost\r\n"
        f"Authorization: Bearer {TOKEN}\r\nContent-Length: 0\r\n"
        "Connection: close\r\n\r\n"
    )
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.sendall(request.encode())
        return sock.makefile("rb").readline().decode()


def _read_after_kill(db_path: Path) -> tuple[set[str], str]:
    # Windows releases a killed process's file handles a moment after it
    # exits (about 50 ms here); opening the WAL database sooner fails.
    deadline = time.monotonic() + 10
    while True:
        try:
            with contextlib.closing(sqlite3.connect(db_path)) as db:
                saved = {row[0] for row in db.execute("SELECT path FROM flows")}
                return saved, db.execute("PRAGMA integrity_check").fetchone()[0]
        except sqlite3.OperationalError:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.05)


def test_flushed_captures_survive_a_hard_kill(engine, target) -> None:
    process, api_port, proxy_port, db_path = engine
    paths = [f"/stop-test/{index}" for index in range(5)]
    for path in paths:
        # Straight to the proxy: urllib's ProxyHandler skips it for
        # 127.0.0.1 on macOS, where the system settings bypass localhost.
        conn = http.client.HTTPConnection("127.0.0.1", proxy_port, timeout=10)
        try:
            conn.request("GET", f"http://127.0.0.1:{target}{path}")
            assert conn.getresponse().read() == b"captured"
        finally:
            conn.close()

    assert _shell_prepare_stop(api_port).startswith("HTTP/1.1 200 ")
    # No traffic can arrive between the save and the kill.
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", proxy_port), timeout=2).close()
    process.kill()  # no shutdown of any kind runs after this
    process.wait(10)

    saved, integrity = _read_after_kill(db_path)
    assert set(paths) <= saved
    assert integrity == "ok"
