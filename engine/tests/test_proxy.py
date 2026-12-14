from __future__ import annotations

from contextlib import suppress
import json
import os
from pathlib import Path

import asyncio
import socket
from unittest import mock

import pytest

from app.config import Settings
from app.db.store import FlowStore
from app.events import EventBroker
from app.proxy import (
    ProxyEngine,
    ProxyListenerConfig,
    ProxyStartError,
    normalize_upstream_url,
)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_upstream_address_validation() -> None:
    assert normalize_upstream_url("http://proxy.example") == "http://proxy.example:80"
    assert normalize_upstream_url("https://[::1]:8443/") == "https://[::1]:8443"
    assert normalize_upstream_url("socks5://proxy.example") == "socks5://proxy.example:1080"
    for bad in (
        "http://user:pass@proxy.example:8080",
        "http://proxy.example:8080/path",
        "http://proxy.example:0",
        "http://proxy.example:abc",
        "proxy.example:8080",
    ):
        with pytest.raises(ValueError):
            normalize_upstream_url(bad)


def engine(tmp_path, port: int) -> ProxyEngine:
    settings = Settings(
        proxy_port=port,
        api_port=free_port(),
        data_dir=tmp_path,
        db_path=tmp_path / "p.sqlite",
        confdir=tmp_path / "mitm",
    )
    return ProxyEngine(settings, FlowStore(settings.db_path), EventBroker())


def _await_exit(pid: int, timeout: float = 15.0) -> bool:
    """Wait for a pid to disappear. Uses the engine's own liveness probe so
    the check works on Windows as well as POSIX."""
    import time as _time

    from app.main import _pid_alive

    deadline = _time.time() + timeout
    while _time.time() < deadline:
        if not _pid_alive(pid):
            return True
        _time.sleep(0.25)
    return False


def _force_kill(pid: int) -> None:
    """Best-effort cleanup of a test child on any platform."""
    import subprocess

    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            capture_output=True,
            check=False,
        )
        return
    try:
        os.kill(pid, 9)
    except OSError:
        pass


@pytest.mark.asyncio
async def test_start_binds_and_accepts_connections(tmp_path) -> None:
    port = free_port()
    eng = engine(tmp_path, port)
    await eng.start()
    assert eng.running
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.close()
    await eng.stop()
    assert not eng.running
    eng.store.close()


@pytest.mark.asyncio
async def test_start_raises_when_port_is_taken(tmp_path) -> None:
    blocker = socket.socket()
    blocker.bind(("127.0.0.1", 0))
    blocker.listen(1)
    port = blocker.getsockname()[1]
    eng = engine(tmp_path, port)
    try:
        # mitmproxy refuses to bind; start() must fail fast, not silently.
        with pytest.raises(ProxyStartError):
            await eng.start()
    finally:
        blocker.close()
        eng.store.close()


# --- CLI / watchdog -------------------------------------------------------


def test_parse_args_defaults() -> None:
    from app.main import parse_args

    settings, watch, _command = parse_args([])
    assert settings.proxy_port == 8080
    assert settings.api_port == 12954
    assert watch is False


def test_parse_args_overrides() -> None:
    from app.main import parse_args

    settings, watch, _command = parse_args(
        ["--proxy-port", "9090", "--api-port", "9091", "--watch-parent"]
    )
    assert settings.proxy_port == 9090
    assert settings.api_port == 9091
    assert watch is True


def test_parse_args_carries_the_shell_session_token(monkeypatch) -> None:
    from app.main import parse_args

    monkeypatch.setenv("LANIUS_API_TOKEN", "desktop-session-token")
    settings, _watch, _command = parse_args([])
    assert settings.api_token == "desktop-session-token"


def test_watchdog_exits_when_the_parent_dies(tmp_path) -> None:
    """The sidecar must not outlive the desktop shell (verified for real)."""
    import subprocess
    import sys
    import time as _time

    engine_dir = str(Path(__file__).resolve().parents[1])
    # The pid to watch is passed in rather than read with getppid(): on a
    # slow machine the launcher can die before the child reaches this line,
    # and getppid() would then report the reaper instead of the launcher.
    # That is the shell's real arrangement, which passes its own pid.
    child_code = (
        "import os, sys, time\n"
        f"sys.path.insert(0, {engine_dir!r})\n"
        "from app.main import watch_parent\n"
        "watch_parent(int(sys.argv[1]))\n"
        "time.sleep(30)\n"
    )
    pid_file = tmp_path / "child.pid"
    launcher_code = (
        "import os, subprocess, sys, time\n"
        "env = dict(os.environ, LANIUS_PARENT_POLL_SECONDS='0.1')\n"
        "child = subprocess.Popen(\n"
        f"    [sys.executable, '-c', {child_code!r}, str(os.getpid())], env=env\n"
        ")\n"
        f"open({str(pid_file)!r}, 'w').write(str(child.pid))\n"
        "time.sleep(1)\n"
        "os._exit(0)\n"  # die hard: no cleanup, like a crashed shell
    )
    subprocess.run([sys.executable, "-c", launcher_code], timeout=30, check=False)
    child_pid = int(pid_file.read_text())

    if _await_exit(child_pid):
        return  # child exited: watchdog worked
    _force_kill(child_pid)
    raise AssertionError(
        f"watchdog did not stop the orphaned engine (pid {child_pid} still "
        "alive after 15s)"
    )


def test_supervisor_pid_treats_a_reparented_engine_as_orphaned() -> None:
    """An engine that has already lost its parent must not watch the reaper.

    Without this, getppid() returns 1 after reparenting, _pid_alive treats
    pid 1 as "no supervisor" and answers True forever, and the watchdog
    sleeps while the proxy keeps holding its ports.
    """
    from app.main import _supervisor_pid

    with mock.patch.dict(os.environ, {}, clear=True):
        with mock.patch("os.getppid", return_value=1):
            assert _supervisor_pid() is None
        with mock.patch("os.getppid", return_value=4242):
            assert _supervisor_pid() == 4242

    with mock.patch.dict(os.environ, {"LANIUS_SUPERVISOR_PID": "99"}):
        assert _supervisor_pid() == 99

    # A malformed value must not crash the engine on startup.
    with mock.patch.dict(os.environ, {"LANIUS_SUPERVISOR_PID": "nonsense"}):
        with mock.patch("os.getppid", return_value=7):
            assert _supervisor_pid() == 7


def test_pid_alive_detects_a_dead_process() -> None:
    from app.main import _pid_alive

    assert _pid_alive(os.getpid()) is True
    # PID 1 is treated as "no supervisor" and never triggers a shutdown.
    assert _pid_alive(1) is True

    import subprocess
    import sys

    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    # Reap, then a definitely-unused PID must read as dead.
    assert _pid_alive(999_999) is False


def test_watchdog_uses_an_explicit_supervisor_pid(tmp_path) -> None:
    """Regression: PyInstaller's bootloader stays as the direct parent, so
    getppid() never changed and the engine outlived a SIGKILLed shell."""
    import subprocess
    import sys
    import time as _time

    engine_dir = str(Path(__file__).resolve().parents[1])
    pid_file = tmp_path / "child.pid"

    # A supervisor that is NOT the child's direct parent: the launcher spawns
    # a middleman, mirroring the bootloader arrangement.
    child_code = (
        "import os, sys, time\n"
        f"sys.path.insert(0, {engine_dir!r})\n"
        "from app.main import watch_parent\n"
        "watch_parent(int(os.environ['SUPERVISOR']))\n"
        "time.sleep(30)\n"
    )
    launcher_code = (
        "import os, subprocess, sys, time\n"
        "env = dict(os.environ, SUPERVISOR=str(os.getpid()),\n"
        "           LANIUS_PARENT_POLL_SECONDS='0.1')\n"
        f"child = subprocess.Popen([sys.executable, '-c', {child_code!r}], env=env)\n"
        f"open({str(pid_file)!r}, 'w').write(str(child.pid))\n"
        "time.sleep(1)\n"
        "os._exit(0)\n"
    )
    subprocess.run([sys.executable, "-c", launcher_code], timeout=30, check=False)
    child_pid = int(pid_file.read_text())

    if _await_exit(child_pid):
        return
    _force_kill(child_pid)
    raise AssertionError("watchdog ignored the explicit supervisor pid")


# --- cross-platform helpers -----------------------------------------------


def test_watchdog_prepares_the_stop_before_exiting(monkeypatch) -> None:
    """The watchdog's exit waits only for the save, not a full shutdown."""
    from types import SimpleNamespace

    from app import main as main_module

    timeouts: list[float] = []
    app = SimpleNamespace(state=SimpleNamespace(prepare_stop_from_thread=timeouts.append))
    monkeypatch.setattr(main_module, "_app", app)
    main_module._prepare_exit()
    assert timeouts == [main_module.PREPARE_STOP_TIMEOUT_SECONDS]


def test_watchdog_exit_survives_a_failing_or_missing_save(monkeypatch) -> None:
    from types import SimpleNamespace

    from app import main as main_module

    def stuck(_timeout: float) -> None:
        raise TimeoutError("store is busy")

    monkeypatch.setattr(
        main_module, "_app", SimpleNamespace(state=SimpleNamespace(prepare_stop_from_thread=stuck))
    )
    main_module._prepare_exit()  # must not raise

    # Before the API starts, or after it stopped, there is nothing to save.
    monkeypatch.setattr(main_module, "_app", None)
    main_module._prepare_exit()
    monkeypatch.setattr(
        main_module, "_app", SimpleNamespace(state=SimpleNamespace(prepare_stop_from_thread=None))
    )
    main_module._prepare_exit()


def test_pid_alive_uses_the_windows_probe(monkeypatch) -> None:
    """On Windows os.kill(pid, 0) is unreliable, so a different path is taken."""
    from app import main as main_module

    called: list[int] = []
    monkeypatch.setattr(main_module.os, "name", "nt")
    monkeypatch.setattr(
        main_module, "_pid_alive_windows", lambda pid: called.append(pid) or True
    )
    assert main_module._pid_alive(4321) is True
    assert called == [4321]


def test_pid_alive_still_short_circuits_on_windows(monkeypatch) -> None:
    from app import main as main_module

    monkeypatch.setattr(main_module.os, "name", "nt")
    monkeypatch.setattr(
        main_module,
        "_pid_alive_windows",
        lambda _pid: pytest.fail("should not probe pid 1"),
    )
    assert main_module._pid_alive(1) is True


def test_windows_probe_reports_a_running_process(monkeypatch) -> None:
    """The Win32 branch never runs on CI's POSIX hosts, so drive it with a
    stand-in kernel32 to prove the logic and the declared signatures."""
    import ctypes

    from app import main as main_module

    closed: list[int] = []

    class FakeKernel32:
        def __init__(self) -> None:
            self.OpenProcess = _Fn(lambda _access, _inherit, pid: 0x1234 if pid == 42 else 0)
            self.GetExitCodeProcess = _Fn(self._exit_code)
            self.CloseHandle = _Fn(lambda handle: closed.append(handle) or 1)

        @staticmethod
        def _exit_code(_handle, out) -> int:
            out._obj.value = 259  # STILL_ACTIVE
            return 1

    monkeypatch.setattr(main_module, "_kernel32", FakeKernel32)

    assert main_module._pid_alive_windows(42) is True
    assert closed == [0x1234], "the handle must be released"

    # OpenProcess returning NULL means the pid is gone.
    assert main_module._pid_alive_windows(99) is False

    del ctypes


class _Fn:
    """Mimics a ctypes foreign function, which carries restype/argtypes."""

    def __init__(self, impl) -> None:
        self._impl = impl
        self.restype = None
        self.argtypes = None

    def __call__(self, *args):
        return self._impl(*args)


def test_windows_probe_treats_an_exited_process_as_dead(monkeypatch) -> None:
    """A pid whose handle still opens but has an exit code is not alive.
    This is the case os.kill(pid, 0) gets wrong on Windows."""
    from app import main as main_module

    class FakeKernel32:
        def __init__(self) -> None:
            self.OpenProcess = _Fn(lambda *_: 0x1234)
            self.GetExitCodeProcess = _Fn(self._exit_code)
            self.CloseHandle = _Fn(lambda _handle: 1)

        @staticmethod
        def _exit_code(_handle, out) -> int:
            out._obj.value = 0  # exited normally
            return 1

    monkeypatch.setattr(main_module, "_kernel32", FakeKernel32)
    assert main_module._pid_alive_windows(42) is False


def test_windows_probe_declares_pointer_sized_handles(monkeypatch) -> None:
    """ctypes defaults return values to c_int, which truncates a 64-bit
    HANDLE and makes CloseHandle close the wrong thing."""
    import ctypes

    from app import main as main_module

    fake = type(
        "K",
        (),
        {
            "OpenProcess": _Fn(lambda *_: 0),
            "GetExitCodeProcess": _Fn(lambda *_: 1),
            "CloseHandle": _Fn(lambda *_: 1),
        },
    )
    instance = fake()
    monkeypatch.setattr(main_module, "_kernel32", lambda: instance)

    main_module._pid_alive_windows(1)

    assert instance.OpenProcess.restype is ctypes.c_void_p
    assert instance.CloseHandle.argtypes == [ctypes.c_void_p]


# --- mode status -------------------------------------------------------------


@pytest.mark.asyncio
async def test_mode_status_reports_the_regular_proxy(tmp_path) -> None:
    port = free_port()
    eng = engine(tmp_path, port)
    await eng.start()
    try:
        modes = eng.mode_status()
        # The port is named on the mode so the list stays switchable.
        assert [m["spec"] for m in modes] == [f"regular@127.0.0.1:{port}"]
        assert modes[0]["running"] is True
        assert modes[0]["listening"] is True, "a regular proxy binds an address"
        assert modes[0]["error"] is None
    finally:
        await eng.stop()


def test_mode_status_is_empty_before_start(tmp_path) -> None:
    """The API reads this during startup, so it must not blow up."""
    assert engine(tmp_path, free_port()).mode_status() == []


@pytest.mark.asyncio
async def test_failed_modes_are_logged_and_published(tmp_path, caplog) -> None:
    """mitmproxy keeps running when one mode fails, and we removed its
    errorcheck addon, so a failure would otherwise be invisible."""
    port = free_port()
    eng = engine(tmp_path, port)
    await eng.start()
    try:
        published: list[tuple[str, object]] = []
        eng.broker.publish = lambda topic, data: published.append((topic, data))

        eng.mode_status = lambda: [  # type: ignore[method-assign]
            {"spec": "regular", "running": True, "listening": True, "error": None},
            {
                "spec": "local:curl",
                "running": False,
                "listening": False,
                "error": "boom",
            },
        ]
        with caplog.at_level("ERROR"):
            eng._report_mode_failures()

        assert "local:curl" in caplog.text
        assert "boom" in caplog.text
        # The local mode also raises the approval warning, which is a
        # separate signal; this test is about the failure being reported.
        failures = [d for t, d in published if t == "engine.mode_failed"]
        assert [f["spec"] for f in failures] == ["local:curl"]  # type: ignore[index]
    finally:
        await eng.stop()


def test_mode_status_cannot_detect_a_hung_mode(tmp_path) -> None:
    """Documents a real limitation rather than asserting a feature.

    mitmproxy marks a mode as running once its task is spawned. Local
    capture on macOS then blocks forever waiting for the user to approve
    the system extension, so it reports running with no error, and it
    never binds an address even when healthy. Nothing in mode_status can
    distinguish that from success; detecting it needs the platform's own
    extension state.
    """
    eng = engine(tmp_path, free_port())
    eng.master = _FakeMaster(
        [("local:curl", True, (), None)],
    )
    (mode,) = eng.mode_status()
    assert mode["running"] is True
    assert mode["error"] is None
    assert mode["listening"] is False  # also true of a healthy local mode


class _FakeSpec:
    def __init__(self, spec: str) -> None:
        self.full_spec = spec


class _FakeInstance:
    def __init__(self, running: bool, addrs: tuple, error: object) -> None:
        self.is_running = running
        self.listen_addrs = addrs
        self.last_exception = error


class _FakeServers:
    def __init__(self, rows: list) -> None:
        self._instances = {
            _FakeSpec(spec): _FakeInstance(running, addrs, error)
            for spec, running, addrs, error in rows
        }


class _FakeMaster:
    """Stands in for DumpMaster so mode combinations can be exercised
    without starting a real proxy for each one."""

    def __init__(self, rows: list) -> None:
        self._servers = _FakeServers(rows)
        self.addons = self

    def get(self, name: str):
        if name != "proxyserver":
            return None
        return self

    @property
    def servers(self):
        return self._servers


def test_mode_status_surfaces_a_bind_failure(tmp_path) -> None:
    """The case the API change does cover: a mode that failed to listen."""
    eng = engine(tmp_path, free_port())
    eng.master = _FakeMaster(
        [
            ("regular", True, (("127.0.0.1", 8080),), None),
            ("reverse:http://x@9", False, (), OSError("address already in use")),
        ]
    )
    regular, reverse = eng.mode_status()
    assert regular["running"] is True and regular["listening"] is True
    assert reverse["running"] is False
    assert "address already in use" in str(reverse["error"])


# --- local capture readiness -------------------------------------------------


def test_local_capture_state_reads_the_extension_state(monkeypatch) -> None:
    """On macOS the redirector only works once approved, and mitmproxy
    cannot tell us, so the state is read from the OS."""
    from app import proxy as proxy_module

    def fake_run(*_args, **_kwargs):
        class R:
            stdout = (
                "--- com.apple.system_extension.network_extension\n"
                "\t*\tS8XHQB96PW\torg.mitmproxy.macos-redirector.network-extension"
                " (2.0/1)\tnetwork-extension\t[activated waiting for user]\n"
            )

        return R()

    monkeypatch.setattr(proxy_module.sys, "platform", "darwin")
    monkeypatch.setattr(proxy_module.subprocess, "run", fake_run)
    proxy_module.reset_local_capture_cache()

    state = proxy_module.local_capture_state()
    assert state["supported"] is True
    assert state["approved"] is False
    assert state["detail"] == "activated waiting for user"


def test_local_capture_state_reports_an_approved_extension(monkeypatch) -> None:
    from app import proxy as proxy_module

    def fake_run(*_args, **_kwargs):
        class R:
            stdout = (
                "\t*\t*\tS8XHQB96PW\torg.mitmproxy.macos-redirector"
                ".network-extension (2.0/1)\tnet\t[activated enabled]\n"
            )

        return R()

    monkeypatch.setattr(proxy_module.sys, "platform", "darwin")
    monkeypatch.setattr(proxy_module.subprocess, "run", fake_run)
    proxy_module.reset_local_capture_cache()
    assert proxy_module.local_capture_state()["approved"] is True


def test_local_capture_state_when_the_extension_is_absent(monkeypatch) -> None:
    from app import proxy as proxy_module

    def fake_run(*_args, **_kwargs):
        class R:
            stdout = "0 extension(s)\n"

        return R()

    monkeypatch.setattr(proxy_module.sys, "platform", "darwin")
    monkeypatch.setattr(proxy_module.subprocess, "run", fake_run)
    proxy_module.reset_local_capture_cache()
    state = proxy_module.local_capture_state()
    assert state["approved"] is False
    assert state["detail"] == "not installed"


def test_local_capture_state_survives_a_missing_tool(monkeypatch) -> None:
    """systemextensionsctl is standard, but the engine must not fall over
    if the call fails."""
    from app import proxy as proxy_module

    def boom(*_args, **_kwargs):
        raise OSError("no such tool")

    monkeypatch.setattr(proxy_module.sys, "platform", "darwin")
    monkeypatch.setattr(proxy_module.subprocess, "run", boom)
    proxy_module.reset_local_capture_cache()
    state = proxy_module.local_capture_state()
    assert state["approved"] is False
    assert "no such tool" in str(state["detail"])


def test_local_capture_needs_no_approval_off_macos(monkeypatch) -> None:
    """Windows elevates per run and Linux uses sudo, so there is no
    persistent approval state to read."""
    from app import proxy as proxy_module

    monkeypatch.setattr(proxy_module.sys, "platform", "win32")
    monkeypatch.setattr(
        proxy_module, "_local_redirector_unavailable_reason", lambda: None
    )
    proxy_module.reset_local_capture_cache()
    assert proxy_module.local_capture_state() == {
        "supported": True,
        "approved": True,
        "detail": None,
    }


def test_local_capture_reports_native_platform_requirements(monkeypatch) -> None:
    """Missing elevation or kernel support must not be reported as ready."""
    from app import proxy as proxy_module

    monkeypatch.setattr(proxy_module.sys, "platform", "linux")
    monkeypatch.setattr(
        proxy_module,
        "_local_redirector_unavailable_reason",
        lambda: "Linux local capture requires root and kernel 6.8 or newer",
    )
    proxy_module.reset_local_capture_cache()

    assert proxy_module.local_capture_state() == {
        "supported": False,
        "approved": False,
        "detail": "Linux local capture requires root and kernel 6.8 or newer",
    }


@pytest.mark.asyncio
async def test_local_capture_waits_for_the_native_filter(tmp_path, monkeypatch) -> None:
    """Do not return success during the window where the first request can
    still escape the asynchronously updated OS redirector."""
    from app import proxy as proxy_module

    eng = engine(tmp_path, free_port())
    eng.master = mock.Mock()  # type: ignore[assignment]
    eng.mode_status = lambda: []  # type: ignore[method-assign]
    eng._local_mode_applied = mock.AsyncMock(return_value=True)  # type: ignore[method-assign]
    settle = mock.AsyncMock()
    monkeypatch.setattr(proxy_module.asyncio, "sleep", settle)
    monkeypatch.setattr(
        proxy_module,
        "local_capture_state",
        lambda **_kwargs: {
            "supported": True,
            "approved": True,
            "detail": None,
        },
    )

    try:
        result = await eng.set_local_capture("curl")
    finally:
        eng.store.close()

    assert result["restart_required"] is False
    settle.assert_awaited_once_with(proxy_module.LOCAL_CAPTURE_SETTLE_SECONDS)


@pytest.mark.asyncio
async def test_blocked_local_capture_is_warned_about(tmp_path, caplog) -> None:
    """The case mode_status cannot see: local mode claims to be running
    while the extension waits for approval."""
    eng = engine(tmp_path, free_port())
    await eng.start()
    try:
        published: list[tuple[str, object]] = []
        eng.broker.publish = lambda topic, data: published.append((topic, data))
        eng.mode_status = lambda: [  # type: ignore[method-assign]
            {"spec": "local:curl", "running": True, "listening": False, "error": None}
        ]
        import app.proxy as proxy_module

        original = proxy_module.local_capture_state
        proxy_module.local_capture_state = lambda: {  # type: ignore[assignment]
            "supported": True,
            "approved": False,
            "detail": "activated waiting for user",
        }
        try:
            with caplog.at_level("WARNING"):
                eng._report_mode_failures()
        finally:
            proxy_module.local_capture_state = original  # type: ignore[assignment]

        assert "not active yet" in caplog.text
        assert "activated waiting for user" in caplog.text
        assert [t for t, _ in published] == ["engine.local_capture_blocked"]
    finally:
        await eng.stop()


@pytest.mark.asyncio
async def test_no_local_capture_warning_without_a_local_mode(tmp_path, caplog) -> None:
    """A regular proxy must not produce an approval warning."""
    eng = engine(tmp_path, free_port())
    await eng.start()
    try:
        with caplog.at_level("WARNING"):
            eng._report_mode_failures()
        assert "not active yet" not in caplog.text
    finally:
        await eng.stop()


# --- capture setting survives a restart --------------------------------------


def _reopen(tmp_path, port: int) -> ProxyEngine:
    """A fresh engine over the same database, as a restart would be."""
    settings = Settings(
        proxy_port=port,
        api_port=free_port(),
        data_dir=tmp_path,
        db_path=tmp_path / "p.sqlite",
        confdir=tmp_path / "mitm",
    )
    return ProxyEngine(settings, FlowStore(settings.db_path), EventBroker())


@pytest.mark.asyncio
@pytest.mark.parametrize("disconnect", [False, True])
async def test_http_download_is_in_history_before_the_body_finishes(tmp_path, disconnect) -> None:
    finish = asyncio.Event()
    chunk = b"x" * (512 * 1024)
    body_size = len(chunk) * 2

    async def origin(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await reader.readuntil(b"\r\n\r\n")
            writer.write(
                f"HTTP/1.1 200 OK\r\nContent-Length: {body_size}\r\n"
                "Connection: close\r\n\r\n".encode()
            )
            writer.write(chunk)
            await writer.drain()
            await finish.wait()
            if not disconnect:
                writer.write(chunk)
                await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(origin, "127.0.0.1", 0)
    origin_port = server.sockets[0].getsockname()[1]
    port = free_port()
    proxy = engine(tmp_path, port)
    events = proxy.broker.subscribe()
    client = None

    async def flow_event(event_type):
        async with asyncio.timeout(5):
            while True:
                event = await events.get()
                if event["type"] == event_type:
                    return event["data"]

    try:
        await proxy.start()
        reader, client = await asyncio.open_connection("127.0.0.1", port)
        client.write(
            f"GET http://127.0.0.1:{origin_port}/slow.bin HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{origin_port}\r\nConnection: close\r\n\r\n".encode()
        )
        await client.drain()

        receiving = await flow_event("flow.response_headers")
        rows = proxy.store.page_summaries(status_classes=[2])["items"]
        assert [row["id"] for row in rows] == [receiving["id"]]
        assert rows[0]["status_code"] == 200
        assert rows[0]["completed_at"] is None
        assert rows[0]["response_size"] == 0

        finish.set()
        if disconnect:
            ended = await flow_event("flow.error")
            assert ended["error"]
        else:
            await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
            assert len(await asyncio.wait_for(reader.readexactly(body_size), 5)) == body_size
            ended = await flow_event("flow.response")
            assert ended["completed_at"] is not None
            assert ended["duration_ms"] is not None
            assert ended["response_size"] == body_size
        assert ended["id"] == receiving["id"]
        assert ended["request_number"] == receiving["request_number"]
        assert proxy.store.count() == 1
    finally:
        finish.set()
        if client is not None:
            client.close()
            with suppress(ConnectionResetError):
                await client.wait_closed()
        server.close()
        await server.wait_closed()
        await proxy.stop()
        proxy.store.close()


@pytest.mark.asyncio
async def test_upstream_forwards_http_and_is_saved(tmp_path) -> None:
    seen: list[bytes] = []

    async def other_proxy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        request = await reader.readuntil(b"\r\n\r\n")
        seen.append(request)
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Length: 16\r\n"
            b"Connection: close\r\n\r\nthrough-upstream"
        )
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    other = await asyncio.start_server(other_proxy, "127.0.0.1", 0)
    upstream_port = other.sockets[0].getsockname()[1]
    port = free_port()
    proxy = engine(tmp_path, port)
    await proxy.start()
    try:
        state = await proxy.set_upstream(f"http://127.0.0.1:{upstream_port}")
        assert state == {
            "enabled": True,
            "hops": [f"http://127.0.0.1:{upstream_port}"],
            "url": f"http://127.0.0.1:{upstream_port}",
            "authentication": [None],
        }
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(
            b"GET http://example.invalid/through HTTP/1.1\r\n"
            b"Host: example.invalid\r\nConnection: close\r\n\r\n"
        )
        await writer.drain()
        response = await asyncio.wait_for(reader.read(), timeout=5)
        writer.close()
        await writer.wait_closed()
        assert b"through-upstream" in response
        assert seen and seen[0].startswith(b"GET http://example.invalid/through ")

        revived = _reopen(tmp_path, port)
        assert revived.upstream_state() == state
        assert revived._modes()[0] == (
            f"upstream:http://127.0.0.1:{upstream_port}@127.0.0.1:{port}"
        )
        revived.store.close()

        with pytest.raises(ValueError, match="back to the listener"):
            await proxy.set_upstream(f"http://127.0.0.1:{port}")
        assert proxy.upstream_state() == state

        assert await proxy.set_upstream(None) == {
            "enabled": False,
            "hops": [],
            "url": None,
            "authentication": [],
        }
        assert proxy._modes()[0] == f"regular@127.0.0.1:{port}"
    finally:
        await proxy.stop()
        proxy.store.close()
        other.close()
        await other.wait_closed()


@pytest.mark.asyncio
async def test_upstream_authentication_is_redacted_saved_and_reused(tmp_path) -> None:
    port = free_port()
    proxy = engine(tmp_path, port)
    url = "http://proxy.example:8080"
    try:
        state = await proxy.set_upstream(
            [url],
            [{"username": "alice", "password": "secret"}],
        )
        assert state == {
            "enabled": True,
            "hops": [url],
            "url": url,
            "authentication": [{"username": "alice", "password_set": True}],
        }
        assert "secret" not in repr(state)
        assert proxy._needs_upstream_bridge()

        assert await proxy.set_upstream([url], [{"username": "alice"}]) == state
        with pytest.raises(ValueError, match="password is required"):
            await proxy.set_upstream([url], [{"username": "bob"}])

        revived = _reopen(tmp_path, port)
        try:
            assert revived.upstream_state() == state
            assert revived.upstream_credentials[0].password == "secret"
            assert revived._needs_upstream_bridge()
        finally:
            revived.store.close()

        second_url = "socks5://second.example:1080"
        await proxy.set_upstream(
            [url, second_url],
            [
                {"username": "alice", "password": "secret"},
                {"username": "bob", "password": "other-secret"},
            ],
        )
        reordered = await proxy.set_upstream(
            [second_url, url],
            [{"username": "bob"}, {"username": "alice"}],
        )
        assert reordered["authentication"] == [
            {"username": "bob", "password_set": True},
            {"username": "alice", "password_set": True},
        ]
        assert [credential.password for credential in proxy.upstream_credentials] == [
            "other-secret",
            "secret",
        ]

        cleared = await proxy.set_upstream(["http://other.example:8080"])
        assert cleared["authentication"] == [None]
        assert proxy.store.get_setting(proxy.UPSTREAM_AUTH_SETTING) is None
    finally:
        proxy.store.close()


@pytest.fixture
def available_local_capture(monkeypatch) -> None:
    """Persistence tests do not depend on the runner's native privileges."""
    from app import proxy as proxy_module

    monkeypatch.setattr(
        proxy_module,
        "local_capture_state",
        lambda **_kwargs: {
            "supported": True,
            "approved": True,
            "detail": None,
        },
    )


@pytest.mark.asyncio
async def test_stopped_local_capture_does_not_wait_for_a_native_filter(
    tmp_path, monkeypatch, available_local_capture
) -> None:
    """No OS filter is updated until the proxy is running."""
    from app import proxy as proxy_module

    eng = engine(tmp_path, free_port())
    settle = mock.AsyncMock()
    monkeypatch.setattr(proxy_module.asyncio, "sleep", settle)
    try:
        await eng.set_local_capture("curl")
    finally:
        eng.store.close()

    settle.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_filter_is_restored_after_a_restart(
    tmp_path, available_local_capture
) -> None:
    port = free_port()
    eng = engine(tmp_path, port)
    await eng.set_local_capture("curl")

    restarted = _reopen(tmp_path, port)
    assert restarted.local_capture_spec() == "curl"
    assert restarted._modes() == [f"regular@127.0.0.1:{port}", "local:curl"]


@pytest.mark.asyncio
async def test_capture_everything_is_restored_as_everything(
    tmp_path, available_local_capture
) -> None:
    """The empty spec must not come back as None, which would silently
    switch the feature off."""
    port = free_port()
    eng = engine(tmp_path, port)
    await eng.set_local_capture("")

    restarted = _reopen(tmp_path, port)
    assert restarted.local_capture_spec() == ""
    assert restarted._modes() == [f"regular@127.0.0.1:{port}", "local"]


@pytest.mark.asyncio
async def test_switching_off_is_restored_as_off(
    tmp_path, available_local_capture
) -> None:
    port = free_port()
    eng = engine(tmp_path, port)
    await eng.set_local_capture("curl")
    await eng.set_local_capture(None)

    restarted = _reopen(tmp_path, port)
    assert restarted.local_capture_spec() is None
    assert restarted._modes() == [f"regular@127.0.0.1:{port}"]


@pytest.mark.asyncio
async def test_an_invalid_spec_is_not_stored(tmp_path) -> None:
    """A spec mitmproxy rejects must not be persisted, or the engine would
    fail to start on every subsequent launch.

    Note that process names are free-form, so almost anything parses;
    an empty list entry is one of the few things that does not.
    """
    eng = engine(tmp_path, free_port())
    with pytest.raises(ValueError):
        await eng.set_local_capture(",,,")
    assert eng.local_capture_spec() is None, "a rejected spec must not persist"


async def test_listener_moves_to_a_new_port(tmp_path) -> None:
    """Changing the port is the way out when another tool holds the old one."""
    first, second = free_port(), free_port()
    proxy = engine(tmp_path, first)
    await proxy.start()
    try:
        assert proxy.listener_state()["port"] == first

        state = await proxy.set_listener("127.0.0.1", second)
        assert state["port"] == second
        assert state["running"] is True

        # The proxy really is on the new port, and off the old one.
        with socket.socket() as probe:
            probe.settimeout(2)
            assert probe.connect_ex(("127.0.0.1", second)) == 0
        with socket.socket() as probe:
            probe.settimeout(2)
            assert probe.connect_ex(("127.0.0.1", first)) != 0
    finally:
        await proxy.stop()


async def test_a_rejected_port_leaves_the_proxy_where_it_was(tmp_path) -> None:
    """A typo must not cost the user their running proxy."""
    port = free_port()
    proxy = engine(tmp_path, port)
    await proxy.start()
    try:
        with pytest.raises(ProxyStartError):
            await proxy.set_listener("127.0.0.1", 70000)  # out of range
        assert proxy.running
        assert proxy.settings.proxy_port == port

        # Same when the address itself cannot be bound.
        with pytest.raises(ProxyStartError):
            await proxy.set_listener("203.0.113.1", free_port())
        assert proxy.running
        assert proxy.settings.proxy_port == port
    finally:
        await proxy.stop()


async def test_a_busy_port_is_refused_and_the_old_one_kept(tmp_path) -> None:
    port, taken = free_port(), free_port()
    blocker = socket.socket()
    # No SO_REUSEADDR: on Windows it would let the engine bind this port
    # too, and the test would pass while the feature was broken.
    blocker.bind(("127.0.0.1", taken))
    blocker.listen(1)
    proxy = engine(tmp_path, port)
    await proxy.start()
    try:
        with pytest.raises(ProxyStartError):
            await proxy.set_listener("127.0.0.1", taken)
        assert proxy.running
        assert proxy.settings.proxy_port == port
    finally:
        await proxy.stop()
        blocker.close()


async def test_the_listener_choice_survives_a_restart(tmp_path) -> None:
    """A port chosen in the UI must still be there next launch, otherwise
    the app returns to the port that was blocked."""
    first, second = free_port(), free_port()
    proxy = engine(tmp_path, first)
    await proxy.start()
    try:
        await proxy.set_listener("127.0.0.1", second)
    finally:
        await proxy.stop()

    # A fresh engine over the same database, as a relaunch would build.
    settings = Settings(
        proxy_port=first,  # the default, which the saved choice must beat
        api_port=free_port(),
        data_dir=tmp_path,
        db_path=tmp_path / "p.sqlite",
        confdir=tmp_path / "mitm",
    )
    revived = ProxyEngine(settings, FlowStore(settings.db_path), EventBroker())
    assert revived.settings.proxy_port == second


def test_legacy_listener_settings_are_migrated_to_a_collection(tmp_path) -> None:
    port = free_port()
    settings = Settings(
        proxy_port=free_port(),
        api_port=free_port(),
        data_dir=tmp_path,
        db_path=tmp_path / "p.sqlite",
        confdir=tmp_path / "mitm",
    )
    store = FlowStore(settings.db_path)
    store.set_setting(ProxyEngine.LISTEN_HOST_SETTING, "127.0.0.1")
    store.set_setting(ProxyEngine.LISTEN_PORT_SETTING, str(port))

    proxy = ProxyEngine(settings, store, EventBroker())
    assert [(listener.host, listener.port) for listener in proxy.listeners] == [
        ("127.0.0.1", port)
    ]
    saved = json.loads(store.get_setting(ProxyEngine.LISTENERS_SETTING) or "{}")
    assert saved["version"] == 1
    assert saved["listeners"][0]["port"] == port
    store.close()


async def test_multiple_listeners_accept_connections(tmp_path) -> None:
    first, second = free_port(), free_port()
    proxy = engine(tmp_path, first)
    await proxy.start()
    try:
        state = await proxy.add_listener("127.0.0.1", second)
        assert len(state["listeners"]) == 2
        assert state["primary_id"] == "default"
        assert all(listener["running"] for listener in state["listeners"])

        for port in (first, second):
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.close()
            await writer.wait_closed()
    finally:
        await proxy.stop()


async def test_rejected_add_keeps_all_existing_listeners(tmp_path) -> None:
    first, second, taken = free_port(), free_port(), free_port()
    proxy = engine(tmp_path, first)
    await proxy.start()
    await proxy.add_listener("127.0.0.1", second)
    blocker = socket.socket()
    blocker.bind(("127.0.0.1", taken))
    blocker.listen(1)
    try:
        with pytest.raises(ProxyStartError):
            await proxy.add_listener("127.0.0.1", taken)
        state = proxy.listeners_state()
        assert [listener["port"] for listener in state["listeners"]] == [first, second]
        assert all(listener["running"] for listener in state["listeners"])
    finally:
        blocker.close()
        await proxy.stop()


async def test_listener_collection_and_primary_survive_restart(tmp_path) -> None:
    first, second = free_port(), free_port()
    proxy = engine(tmp_path, first)
    await proxy.start()
    state = await proxy.add_listener("127.0.0.1", second)
    second_id = state["listeners"][1]["id"]
    await proxy.set_primary_listener(second_id)
    await proxy.stop()
    proxy.store.close()

    settings = Settings(
        proxy_port=free_port(),
        api_port=free_port(),
        data_dir=tmp_path,
        db_path=tmp_path / "p.sqlite",
        confdir=tmp_path / "mitm",
    )
    revived = ProxyEngine(settings, FlowStore(settings.db_path), EventBroker())
    assert [listener.port for listener in revived.listeners] == [first, second]
    assert revived.primary_listener_id == second_id
    assert revived.settings.proxy_port == second
    revived.store.close()


async def test_one_busy_saved_listener_does_not_stop_the_others(tmp_path) -> None:
    first, second = free_port(), free_port()
    proxy = engine(tmp_path, first)
    await proxy.start()
    await proxy.add_listener("127.0.0.1", second)
    await proxy.stop()
    proxy.store.close()

    blocker = socket.socket()
    blocker.bind(("127.0.0.1", second))
    blocker.listen(1)
    settings = Settings(
        proxy_port=free_port(),
        api_port=free_port(),
        data_dir=tmp_path,
        db_path=tmp_path / "p.sqlite",
        confdir=tmp_path / "mitm",
    )
    revived = ProxyEngine(settings, FlowStore(settings.db_path), EventBroker())
    try:
        await revived.start()
        by_port = {
            listener["port"]: listener
            for listener in revived.listeners_state()["listeners"]
        }
        assert by_port[first]["running"] is True
        assert by_port[second]["running"] is False
        assert by_port[second]["error"]
    finally:
        blocker.close()
        await revived.stop()
        revived.store.close()


def test_binding_beyond_loopback_is_reported_as_exposed(tmp_path) -> None:
    """The UI warns on this, so the engine has to be honest about it."""
    proxy = engine(tmp_path, free_port())
    assert proxy.listener_state()["exposed"] is False

    proxy.listeners[0] = ProxyListenerConfig(
        proxy.listeners[0].id,
        "0.0.0.0",  # noqa: S104 - the case under test
        proxy.listeners[0].port,
    )
    assert proxy.listener_state()["exposed"] is True

    addresses = [entry["host"] for entry in proxy.listener_state()["addresses"]]
    assert "127.0.0.1" in addresses
    assert "0.0.0.0" in addresses  # noqa: S104


def test_listener_addresses_use_interfaces_without_dns(tmp_path) -> None:
    proxy = engine(tmp_path, free_port())
    interfaces = {
        "en0": [
            mock.Mock(family=socket.AF_INET, address="192.0.2.10"),
            mock.Mock(family=socket.AF_INET6, address="2001:db8::10"),
        ],
        "en1": [mock.Mock(family=socket.AF_INET, address="192.0.2.10")],
    }
    with (
        mock.patch("app.proxy.psutil.net_if_addrs", return_value=interfaces),
        mock.patch("app.proxy.socket.getaddrinfo", side_effect=AssertionError("DNS lookup")),
    ):
        addresses = [entry["host"] for entry in proxy.listener_state()["addresses"]]
    assert addresses == ["127.0.0.1", "0.0.0.0", "192.0.2.10"]  # noqa: S104


async def test_stop_releases_the_listening_port(tmp_path) -> None:
    """Master.shutdown() does not close the servers, so a stopped proxy used
    to keep accepting connections on its old port."""
    port = free_port()
    proxy = engine(tmp_path, port)
    await proxy.start()
    await proxy.stop()

    with socket.socket() as probe:
        probe.settimeout(2)
        assert probe.connect_ex(("127.0.0.1", port)) != 0, (
            "the port is still accepting after stop()"
        )

    # And the port can be taken by someone else, which is the practical test.
    with socket.socket() as rebind:
        rebind.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        rebind.bind(("127.0.0.1", port))


async def test_replay_works_with_local_capture_configured(tmp_path) -> None:
    """Replay reported 'proxy engine is not running' forever whenever a
    local-capture mode was set.

    mitmproxy only runs the `running` hook once the whole addon chain has
    started, and with that mode present it never fired. The port was open
    and traffic flowed, so nothing looked wrong until Replay or Fuzzer
    was used.
    """
    proxy = engine(tmp_path, free_port())
    proxy.store.set_setting(ProxyEngine.CAPTURE_SETTING, "")
    await proxy.start()
    try:
        assert proxy.replay.options is not None, (
            "Replay never received its options, so it refuses to send"
        )
        # And it survives the listener moving.
        await proxy.set_listener("127.0.0.1", free_port())
        assert proxy.replay.options is not None
    finally:
        await proxy.stop()


def test_local_capture_state_is_cached_but_refreshable(monkeypatch) -> None:
    """Reading this spawns a process, and it is read on every status poll.

    Caching it is worth doing, but a stale answer would mean a user who
    has just approved the extension is told it is still not approved.
    """
    from app import proxy as proxy_module

    calls = {"n": 0}
    answer = {"text": "[activated waiting for user]"}

    def fake_run(*_args, **_kwargs):
        calls["n"] += 1

        class R:
            stdout = (
                "\t*\t*\tS8XHQB96PW\torg.mitmproxy.macos-redirector"
                f".network-extension (2.0/1)\tnet\t{answer['text']}\n"
            )

        return R()

    monkeypatch.setattr(proxy_module.sys, "platform", "darwin")
    monkeypatch.setattr(proxy_module.subprocess, "run", fake_run)
    proxy_module.reset_local_capture_cache()

    first = proxy_module.local_capture_state()
    assert calls["n"] == 1
    # Repeated reads do not spawn anything.
    for _ in range(5):
        assert proxy_module.local_capture_state() == first
    assert calls["n"] == 1

    # The user approves it. Asking again with refresh must see that.
    answer["text"] = "[activated enabled]"
    assert proxy_module.local_capture_state()["approved"] is False
    refreshed = proxy_module.local_capture_state(refresh=True)
    assert refreshed["approved"] is True
    assert calls["n"] == 2

    proxy_module.reset_local_capture_cache()
