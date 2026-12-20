"""Keep proxy clients away from the engine's management listener."""

from __future__ import annotations

import asyncio
import socket
from collections.abc import Callable
from weakref import WeakValueDictionary

from mitmproxy import http
from mitmproxy.proxy.mode_specs import UpstreamMode
from mitmproxy.proxy.server import ConnectionHandler
from mitmproxy.proxy.server_hooks import ServerConnectionHookData

from ..config import Settings
from ..management import management_host, numeric_host

BLOCKED = "Proxy access to the Lanius management listener is blocked"


class ManagementGuardAddon:
    def __init__(
        self, settings: Settings, handler_for: Callable[[str], ConnectionHandler | None]
    ) -> None:
        self.settings = settings
        self.handler_for = handler_for
        # Retain the handler selected for this dial across proxy restarts.
        self._dialing: WeakValueDictionary[str, ConnectionHandler] = (
            WeakValueDictionary()
        )
        # Other Lanius-owned listeners, such as the remote MCP listener, as
        # (bind host, port) pairs. Read on every check so they can move.
        self.extra_listeners: Callable[[], list[tuple[str, int]]] = list

    def _listeners(self) -> list[tuple[str, int]]:
        return [(self.settings.api_host, self.settings.api_port), *self.extra_listeners()]

    def _ports(self) -> set[int]:
        return {port for _, port in self._listeners()}

    def _is_management(self, host: str, port: int) -> bool:
        return any(
            port == listen_port and management_host(host, bind_host)
            for bind_host, listen_port in self._listeners()
        )

    def allows_http(self, flow: http.HTTPFlow) -> bool:
        request = flow.request
        return not any(
            self._is_management(host, request.port)
            for host in (request.host, request.pretty_host)
        )

    def http_connect(self, flow: http.HTTPFlow) -> None:
        # A delegated CONNECT can carry opaque TCP. Only the upstream proxy
        # knows which socket a hostname ultimately names. On the management
        # port require a concrete non-management IP for this kind of tunnel.
        request = flow.request
        delegated_name = (
            request.port in self._ports()
            and isinstance(flow.client_conn.proxy_mode, UpstreamMode)
            and numeric_host(request.host) is None
        )
        if flow.killable and (delegated_name or not self.allows_http(flow)):
            flow.kill()

    def requestheaders(self, flow: http.HTTPFlow) -> None:
        # In upstream mode the physical socket is the next proxy. Also check
        # the requested destination and Host, including edits on reused sockets.
        if not self.allows_http(flow) and flow.killable:
            flow.kill()

    def request(self, flow: http.HTTPFlow) -> None:
        self.requestheaders(flow)

    async def server_connect(self, data: ServerConnectionHookData) -> None:
        server = data.server
        if server.error or not server.address or server.transport_protocol != "tcp":
            return
        host, port = server.address
        if port not in self._ports():
            return
        handler = self.handler_for(data.client.id)
        if handler is None or self._is_management(host, port):
            server.error = BLOCKED
            return
        try:
            if numeric_host(host) is None:
                answers = await asyncio.get_running_loop().getaddrinfo(
                    host, port, type=socket.SOCK_STREAM
                )
                if not answers or any(
                    self._is_management(str(addr[0]), port)
                    for _, _, _, _, addr in answers
                ):
                    server.error = BLOCKED
                    return
            self._dialing[server.id] = handler
        except (OSError, RuntimeError, UnicodeError, ValueError) as exc:
            server.error = (
                f"Cannot verify destination on the Lanius management port: {exc}"
            )

    def server_connected(self, data: ServerConnectionHookData) -> None:
        # mitmproxy may get a different DNS answer at dial time. The connected
        # hook runs before OpenConnectionCompleted and before any bytes are sent.
        # Leave address selection, connection pooling and TLS identity intact.
        server = data.server
        handler = self._dialing.pop(server.id, None)
        if handler is None:
            return
        port = server.address[1] if server.address else 0
        if server.peername and not self._is_management(server.peername[0], port):
            return
        writer = handler.transports[server].writer
        assert writer is not None
        server.error = BLOCKED
        writer.close()

    def server_connect_error(self, data: ServerConnectionHookData) -> None:
        self._dialing.pop(data.server.id, None)
