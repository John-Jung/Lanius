"""An optional second listener that exposes only MCP beyond loopback.

The main API stays on loopback (codex.md §10): it carries the whole
management surface, including plugin installation. When a user wants an
agent on another machine (for example over a VPN such as Tailscale), this
listener serves the already-running MCP app on an address they choose, and
nothing else:

* only paths under ``/mcp`` are routed; every ``/api`` route is absent;
* a bearer token is mandatory, whatever the loopback MCP setting says;
* requests carrying an ``Origin`` header are refused, because a remote agent
  is not a browser and a browser page must not be able to drive it;
* the MCP app's own DNS-rebinding guard keeps allowing loopback hosts only.
  After authentication this wrapper presents the request to it as a
  loopback one, so that guard does not have to be widened for everyone.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import logging
import os
import secrets
import socket
from collections.abc import Callable, Iterator
from typing import Any

logger = logging.getLogger(__name__)

# Project setting holding {"host": ..., "port": ...} while remote access is on.
# A local decision about this machine's network: never exported or imported.
MCP_REMOTE_SETTING = "mcp_remote_listener"

Scope = dict[str, Any]


class RemoteListenerError(RuntimeError):
    """The remote MCP listener could not bind the requested address."""


def is_wildcard(host: str) -> bool:
    return host in {"0.0.0.0", "::"}  # noqa: S104 - deliberate, warned about in the UI


def is_loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"


class RemoteMcpApp:
    """ASGI wrapper that authenticates and then hands over to the MCP app."""

    def __init__(
        self,
        mcp_app: Any,
        *,
        token: Callable[[], str | None],
        enabled: Callable[[], bool],
        loopback_authority: Callable[[], str],
    ) -> None:
        from starlette.applications import Starlette
        from starlette.routing import Mount

        # Same mount point as the main app, so the advertised URL is the
        # familiar /mcp/mcp on both listeners.
        self._inner = Starlette(routes=[Mount("/mcp", app=mcp_app)])
        self._token = token
        self._enabled = enabled
        self._loopback_authority = loopback_authority

    async def __call__(self, scope: Scope, receive: Any, send: Any) -> None:
        from starlette.responses import JSONResponse

        if scope["type"] == "lifespan":
            # The MCP session manager already runs under the main app.
            message = await receive()
            while message["type"] != "lifespan.shutdown":
                if message["type"] == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
                message = await receive()
            await send({"type": "lifespan.shutdown.complete"})
            return
        if scope["type"] != "http":
            return  # no websockets here; the connection is simply closed

        path = scope.get("path", "")
        headers: list[tuple[bytes, bytes]] = list(scope.get("headers") or [])
        names = [name.lower() for name, _ in headers]

        def refuse(status: int, detail: str, **extra: str) -> JSONResponse:
            return JSONResponse({"detail": detail}, status_code=status, headers=extra or None)

        response: JSONResponse | None = None
        if path != "/mcp" and not path.startswith("/mcp/"):
            response = refuse(404, "Not Found")
        elif b"origin" in names:
            response = refuse(403, "browser requests are not accepted on the remote MCP listener")
        elif not self._enabled():
            response = refuse(403, "MCP is turned off in Settings")
        else:
            expected = self._token()
            given = next((value for name, value in headers if name.lower() == b"authorization"), b"")
            if not expected:
                # Remote access is never open, even if loopback MCP is.
                response = refuse(503, "remote MCP needs a token; enable authentication in Settings")
            elif not (
                given.startswith(b"Bearer ")
                and secrets.compare_digest(given.removeprefix(b"Bearer "), expected.encode())
            ):
                response = refuse(
                    401, "MCP authentication required", **{"WWW-Authenticate": "Bearer"},
                )
        if response is not None:
            await response(scope, receive, send)
            return

        # Authenticated. Present it to the MCP transport as a loopback call so
        # its DNS-rebinding protection keeps its narrow allow-list.
        rewritten = [(name, value) for name, value in headers if name.lower() != b"host"]
        rewritten.append((b"host", self._loopback_authority().encode()))
        await self._inner({**scope, "headers": rewritten}, receive, send)


def _bind(host: str, port: int) -> socket.socket:
    """Bind first, so a bad address is an error here and not a dead task."""
    try:
        infos = socket.getaddrinfo(
            host, port, type=socket.SOCK_STREAM, flags=socket.AI_PASSIVE | socket.AI_NUMERICHOST,
        )
    except socket.gaierror as exc:
        raise RemoteListenerError(f"{host} is not an IP address of this machine") from exc
    family, kind, proto, _, address = infos[0]
    sock = socket.socket(family, kind, proto)
    try:
        if os.name != "nt":
            # On Windows SO_REUSEADDR lets a second process steal the port.
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if family == socket.AF_INET6:
            sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0 if host == "::" else 1)
        sock.bind(address)
    except OSError as exc:
        sock.close()
        raise RemoteListenerError(f"cannot listen on {host}:{port}: {exc.strerror or exc}") from exc
    sock.setblocking(False)
    return sock


class RemoteMcpListener:
    """Owns the optional remote socket and the uvicorn server behind it."""

    def __init__(self, app: RemoteMcpApp, *, log_level: str = "warning") -> None:
        self._app = app
        self._log_level = log_level
        self._server: Any = None
        self._task: asyncio.Task[None] | None = None
        self.host: str | None = None
        self.port: int | None = None
        self.error: str | None = None

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def start(self, host: str, port: int) -> None:
        """Listen on ``host:port``; on failure the previous address is kept."""
        if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
            raise RemoteListenerError("port must be between 1 and 65535")
        previous: tuple[str, int] | None = None
        if self.running and self.host is not None and self.port is not None:
            previous = (self.host, self.port)
        if previous == (host, port):
            return
        # Release the old socket first: moving 127.0.0.1:N to 0.0.0.0:N
        # would otherwise collide with ourselves.
        await self.stop(forget=False)
        try:
            sock = _bind(host, port)
        except RemoteListenerError as exc:
            if previous is not None:
                with contextlib.suppress(RemoteListenerError):
                    await self._serve(_bind(*previous), *previous)
            raise exc
        await self._serve(sock, host, port)

    async def _serve(self, sock: socket.socket, host: str, port: int) -> None:
        import uvicorn

        class _Server(uvicorn.Server):
            # The main uvicorn owns SIGINT/SIGTERM; do not take them over.
            @contextlib.contextmanager
            def capture_signals(self) -> Iterator[None]:
                yield

        config = uvicorn.Config(
            self._app, log_level=self._log_level, lifespan="off", access_log=False,
        )
        server = _Server(config)
        self._server = server
        self._task = asyncio.create_task(server.serve(sockets=[sock]), name="mcp-remote")
        self.host, self.port, self.error = host, port, None
        # Surface an immediate failure rather than reporting "running".
        for _ in range(50):
            if server.started or self._task.done():
                break
            await asyncio.sleep(0.02)
        if self._task.done():
            self.error = "remote MCP listener stopped unexpectedly"
            raise RemoteListenerError(self.error)
        logger.warning("remote MCP listening on %s:%s", host, port)

    async def stop(self, *, forget: bool = True) -> None:
        server, task = self._server, self._task
        self._server = self._task = None
        if server is not None and task is not None:
            server.should_exit = True
            with contextlib.suppress(Exception):
                await asyncio.wait_for(task, timeout=5)
        if forget:
            self.host = self.port = None
            self.error = None

    def urls(self, addresses: list[dict[str, str]]) -> list[str]:
        if not self.running or self.host is None:
            return []
        hosts = (
            [entry["host"] for entry in addresses
             if not is_wildcard(entry["host"]) and not is_loopback(entry["host"])]
            if is_wildcard(self.host) else [self.host]
        )
        return [
            f"http://{f'[{host}]' if ':' in host else host}:{self.port}/mcp/mcp" for host in hosts
        ]
