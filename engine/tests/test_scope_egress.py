from __future__ import annotations

import asyncio
import socket

import httpx
import pytest
from mitmproxy.connection import Server
from mitmproxy.proxy.server_hooks import ServerConnectionHookData
from mitmproxy.test import tflow, tutils

from app.addons.scope import ScopeManager
from app.addons.scope_egress import (
    BLOCKED_METADATA,
    RAW_BLOCKED_ERROR,
    ScopeEgressEarlyAddon,
    ScopeEgressGuardAddon,
)
from app.db.store import FlowStore
from app.events import EventBroker
from app.lockdown import LockdownPolicy
from app.config import Settings
from app.proxy import ProxyEngine
from app.addons.replay import build_flow


def guarded(tmp_path):
    store = FlowStore(tmp_path / "guard.sqlite")
    scope = ScopeManager(store)
    policy = LockdownPolicy(store)
    policy.set_scope_egress(True)
    policy.set_project(True)
    broker = EventBroker()
    guard = ScopeEgressGuardAddon(scope, policy, broker)
    return store, scope, policy, broker, guard, ScopeEgressEarlyAddon(guard)


def http_flow(host: str, path: str = "/"):
    return tflow.tflow(req=tutils.treq(host=host, path=path.encode()))


@pytest.mark.parametrize("host,path", [
    ("private.test.", "/public"),
    ("127.1", "/public"),
    ("::1%1", "/public"),
    ("::1%", "/public"),
    ("0:0:0:0:0:0:0:1%25lo0", "/public"),
    ("allowed.test", "/public/%2e%2e/private/item"),
    ("allowed.test", "/public/%252e%252e/private/item"),
    ("allowed.test", "/public/..%5cprivate/item"),
])
def test_scope_exclusions_cover_equivalent_request_targets(tmp_path, host, path):
    store, scope, _policy, _broker, guard, _early = guarded(tmp_path)
    try:
        scope.add_rule(kind="exclude", host="private.test")
        scope.add_rule(kind="exclude", host="127.0.0.1")
        scope.add_rule(kind="exclude", host="::1")
        scope.add_rule(kind="exclude", host="allowed.test", path="/private/*")
        assert not guard.allows_http(http_flow(host, path))
        assert guard.allows_http(http_flow("allowed.test", "/public/item"))
    finally:
        store.close()


def test_http_requests_are_killed_outside_scope(tmp_path) -> None:
    store, scope, _policy, broker, addon, early = guarded(tmp_path)
    scope.add_rule(host="allowed.test")
    queue = broker.subscribe()
    flow = http_flow("blocked.test", "/private?token=1")

    early.requestheaders(flow)

    assert flow.error is not None
    assert flow.metadata[BLOCKED_METADATA] is True
    event = queue.get_nowait()
    assert event["type"] == "engine.scope_egress_blocked"
    assert event["data"]["host"] == "blocked.test"
    assert event["data"]["path"] == "/private"
    store.close()


def test_a_manual_content_length_is_refused_even_in_scope(tmp_path) -> None:
    # Bytes past the announced length would reach the authorized server as
    # a second request the guard never checked.
    store, scope, policy, broker, addon, _early = guarded(tmp_path)
    scope.add_rule(host="allowed.test")
    queue = broker.subscribe()
    headers = [["Host", "allowed.test"], ["Content-Length", "1"]]
    manual = build_flow(
        url="http://allowed.test/", method="POST", headers=headers, body="12345",
        auto_content_length=False,
    )
    automatic = build_flow(url="http://allowed.test/", method="POST", headers=headers, body="12345")

    assert addon.allows_http(manual) is False
    assert manual.metadata[BLOCKED_METADATA] is True
    assert queue.get_nowait()["data"]["host"] == "allowed.test"
    assert addon.allows_http(automatic) is True

    policy.set_project(False)
    assert addon.allows_http(manual) is True
    store.close()


def test_http_requests_in_scope_are_left_alive(tmp_path) -> None:
    store, scope, _policy, _broker, addon, early = guarded(tmp_path)
    scope.add_rule(host="allowed.test", path="/api/*")
    flow = http_flow("allowed.test", "/api/users")

    early.requestheaders(flow)

    assert flow.error is None
    assert flow.live is True
    store.close()


@pytest.mark.parametrize("phase", ["requestheaders", "http_connect"])
def test_a_spoofed_host_does_not_authorize_an_out_of_scope_destination(tmp_path, phase) -> None:
    store, scope, _policy, broker, addon, early = guarded(tmp_path)
    scope.add_rule(host="allowed.test")
    flow = build_flow(url="https://blocked.test/", headers=[["Host", "allowed.test"]])
    flow.live = True
    queue = broker.subscribe()
    try:
        getattr(early, phase)(flow)
        assert flow.error is not None
        assert flow.metadata[BLOCKED_METADATA] is True
        assert queue.get_nowait()["data"]["host"] == "blocked.test"
        connection = Server(address=("blocked.test", 443))
        early.server_connect(ServerConnectionHookData(connection, flow.client_conn))
        assert connection.error == RAW_BLOCKED_ERROR
    finally:
        store.close()


def test_an_out_of_scope_host_header_is_not_sent_to_an_allowed_destination(tmp_path) -> None:
    store, scope, _policy, _broker, _addon, early = guarded(tmp_path)
    scope.add_rule(host="allowed.test")
    flow = build_flow(url="https://allowed.test/", headers=[["Host", "blocked.test"]])
    flow.live = True
    try:
        early.requestheaders(flow)
        assert flow.error is not None
    finally:
        store.close()


def test_connect_uses_origin_match_until_path_is_visible(tmp_path) -> None:
    store, scope, _policy, _broker, _addon, early = guarded(tmp_path)
    scope.add_rule(host="allowed.test", path="/api/*")
    allowed = http_flow("allowed.test")
    blocked = http_flow("blocked.test")

    early.http_connect(allowed)
    early.http_connect(blocked)

    assert allowed.error is None
    assert blocked.error is not None
    store.close()


def test_raw_tcp_and_udp_are_always_blocked(tmp_path) -> None:
    store, scope, _policy, _broker, _addon, early = guarded(tmp_path)
    scope.add_rule(host="*")
    tcp_flow = tflow.ttcpflow()
    udp_flow = tflow.tudpflow()

    early.tcp_start(tcp_flow)
    early.udp_start(udp_flow)

    assert tcp_flow.server_conn.error == RAW_BLOCKED_ERROR
    assert udp_flow.server_conn.error == RAW_BLOCKED_ERROR
    store.close()


def test_parsed_dns_is_blocked_before_the_builtin_resolver(tmp_path) -> None:
    store, _scope, _policy, _broker, _addon, early = guarded(tmp_path)
    flow = tflow.tdnsflow()

    early.dns_request(flow)

    assert flow.error is not None
    assert flow.metadata[BLOCKED_METADATA] is True
    store.close()


def test_unknown_server_connection_is_refused_before_socket_open(tmp_path) -> None:
    store, scope, _policy, _broker, _addon, early = guarded(tmp_path)
    scope.add_rule(host="allowed.test")
    allowed_flow = http_flow("allowed.test")
    early.requestheaders(allowed_flow)
    port = allowed_flow.request.port
    allowed = Server(address=("allowed.test", port))
    blocked = Server(address=("blocked.test", port))

    early.server_connect(ServerConnectionHookData(allowed, allowed_flow.client_conn))
    early.server_connect(ServerConnectionHookData(blocked, allowed_flow.client_conn))

    assert allowed.error is None
    assert blocked.error == RAW_BLOCKED_ERROR
    store.close()


def test_guard_is_inert_without_effective_lockdown(tmp_path) -> None:
    store = FlowStore(tmp_path / "off.sqlite")
    scope = ScopeManager(store)
    scope.add_rule(host="allowed.test")
    policy = LockdownPolicy(store)
    policy.set_scope_egress(True)
    addon = ScopeEgressGuardAddon(scope, policy)
    early = ScopeEgressEarlyAddon(addon)
    flow = http_flow("blocked.test")
    tcp_flow = tflow.ttcpflow()

    early.requestheaders(flow)
    early.tcp_start(tcp_flow)

    assert flow.error is None
    assert tcp_flow.server_conn.error is None
    store.close()


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.mark.parametrize("transport", ["proxy", "replay"])
async def test_host_override_cannot_open_an_out_of_scope_socket(tmp_path, transport) -> None:
    accepted = []

    async def target(reader, writer):
        accepted.append(True)
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(target, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    store = FlowStore(tmp_path / "spoof.sqlite")
    ScopeManager(store).add_rule(host="allowed.test", port=port)
    policy = LockdownPolicy(store)
    policy.set_scope_egress(True)
    policy.set_project(True)
    engine = ProxyEngine(Settings(
        proxy_port=free_port(), api_port=free_port(), data_dir=tmp_path,
        db_path=tmp_path / "spoof.sqlite", confdir=tmp_path / "mitm",
    ), store, EventBroker(), policy)
    await engine.start()
    try:
        url = f"http://127.0.0.1:{port}/allowed"
        if transport == "replay":
            record = await engine.replay.send(build_flow(url=url, headers=[["Host", "allowed.test"]]))
            assert record.error
        else:
            async with httpx.AsyncClient(
                proxy=f"http://127.0.0.1:{engine.settings.proxy_port}", trust_env=False,
            ) as client:
                with pytest.raises(httpx.HTTPError):
                    await client.get(url, headers={"Host": "allowed.test"})
        assert accepted == []
    finally:
        await engine.stop()
        server.close()
        await server.wait_closed()
        store.close()


@pytest.mark.asyncio
async def test_path_is_checked_before_any_upstream_connection(tmp_path) -> None:
    seen: list[bytes] = []
    accepted: list[bool] = []

    async def target(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        accepted.append(True)
        request = await reader.readuntil(b"\r\n\r\n")
        seen.append(request)
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n"
            b"Connection: close\r\n\r\nok"
        )
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(target, "127.0.0.1", 0)
    target_port = int(server.sockets[0].getsockname()[1])
    store = FlowStore(tmp_path / "live.sqlite")
    scope = ScopeManager(store)
    scope.add_rule(host="127.0.0.1", port=target_port, path="/allowed")
    scope.add_rule(host="127.0.0.1", port=target_port, path="/allowed/*")
    policy = LockdownPolicy(store)
    policy.set_scope_egress(True)
    policy.set_project(True)
    proxy_port = free_port()
    engine = ProxyEngine(
        Settings(
            proxy_port=proxy_port,
            api_port=free_port(),
            data_dir=tmp_path,
            db_path=tmp_path / "live.sqlite",
            confdir=tmp_path / "mitm",
        ),
        store,
        EventBroker(),
        policy,
    )

    async def request(path: str) -> bytes:
        reader, writer = await asyncio.open_connection("127.0.0.1", proxy_port)
        writer.write(
            f"GET http://127.0.0.1:{target_port}{path} HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{target_port}\r\nConnection: close\r\n\r\n".encode()
        )
        await writer.drain()
        response = await asyncio.wait_for(reader.read(), timeout=3)
        writer.close()
        await writer.wait_closed()
        return response

    await engine.start()
    try:
        assert engine.master is not None
        assert engine.master.options.connection_strategy == "lazy"
        assert engine.master.addons.chain[0] is engine.scope_egress_early

        await request("/blocked")
        await request("/allowed/%2e%2e/blocked")
        await asyncio.sleep(0)
        assert seen == []
        assert accepted == []

        async with httpx.AsyncClient(
            proxy=f"http://127.0.0.1:{proxy_port}",
            verify=False,
            timeout=3,
            trust_env=False,
        ) as client:
            with pytest.raises(httpx.HTTPError):
                await client.get(f"https://127.0.0.1:{target_port}/blocked")
        assert accepted == []

        replayed = await engine.replay.send(
            build_flow(url=f"http://127.0.0.1:{target_port}/blocked")
        )
        assert replayed.error
        assert seen == []

        response = await request("/allowed")
        assert b"200 OK" in response
        assert len(seen) == 1
        assert len(accepted) == 1
        assert seen[0].startswith(b"GET /allowed ")
    finally:
        await engine.stop()
        store.close()
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_upstream_proxy_is_used_only_after_scope_approval(tmp_path) -> None:
    seen: list[bytes] = []

    async def upstream(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        seen.append(await reader.readuntil(b"\r\n\r\n"))
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n"
            b"Connection: close\r\n\r\nok"
        )
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(upstream, "127.0.0.1", 0)
    upstream_port = int(server.sockets[0].getsockname()[1])
    store = FlowStore(tmp_path / "upstream.sqlite")
    scope = ScopeManager(store)
    scope.add_rule(host="example.invalid", path="/allowed")
    policy = LockdownPolicy(store)
    policy.set_scope_egress(True)
    policy.set_project(True)
    proxy_port = free_port()
    engine = ProxyEngine(
        Settings(
            proxy_port=proxy_port,
            api_port=free_port(),
            data_dir=tmp_path,
            db_path=tmp_path / "upstream.sqlite",
            confdir=tmp_path / "mitm-upstream",
        ),
        store,
        EventBroker(),
        policy,
    )
    engine.upstream_hops = [f"http://127.0.0.1:{upstream_port}"]

    async def request(path: str) -> bytes:
        reader, writer = await asyncio.open_connection("127.0.0.1", proxy_port)
        writer.write((
            f"GET http://example.invalid{path} HTTP/1.1\r\n"
            "Host: example.invalid\r\nConnection: close\r\n\r\n"
        ).encode())
        await writer.drain()
        response = await asyncio.wait_for(reader.read(), timeout=3)
        writer.close()
        await writer.wait_closed()
        return response

    await engine.start()
    try:
        await request("/blocked")
        assert seen == []
        assert b"200 OK" in await request("/allowed")
        assert len(seen) == 1
    finally:
        await engine.stop()
        store.close()
        server.close()
        await server.wait_closed()


async def test_mcp_exclusion_closes_an_existing_websocket(tmp_path):
    from websockets.asyncio.server import serve

    from app.mcp import build_server
    from .test_mcp import call

    closed = asyncio.Event()

    async def observe(socket):
        await socket.wait_closed()
        closed.set()

    settings = Settings(proxy_port=free_port(), data_dir=tmp_path, confdir=tmp_path / "mitm")
    store = FlowStore(settings.db_path)
    policy = LockdownPolicy(store)
    policy.set_scope_egress(True)
    policy.set_project(True)
    engine = ProxyEngine(settings, store, EventBroker(), policy)
    async with serve(observe, "127.0.0.1", 0) as target:
        port = target.sockets[0].getsockname()[1]
        await engine.start()
        try:
            origin = f"http://127.0.0.1:{port}"
            reader, writer = await asyncio.open_connection("127.0.0.1", settings.proxy_port)
            try:
                writer.write((
                    f"GET {origin}/ws HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
                    "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                    "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\n\r\n"
                ).encode())
                await writer.drain()
                response = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
                assert response.startswith(b"HTTP/1.1 101")
                rule = await call(build_server(store, engine), "add_scope_rule", url=origin, kind="exclude")
                assert rule["kind"] == "exclude"
                await asyncio.wait_for(closed.wait(), 3)
                assert not engine.scope.contains("http", "127.0.0.1", port, "/ws")
            finally:
                writer.close()
                await writer.wait_closed()
        finally:
            await engine.stop()
            store.close()


async def test_zoned_ipv6_exclusion_blocks_proxy_and_replay_before_connect(tmp_path):
    accepted = []

    async def target(reader, writer):
        accepted.append(True)
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
        await writer.drain()
        writer.close()

    try:
        server = await asyncio.start_server(target, "::1", 0)
    except OSError:
        pytest.skip("IPv6 loopback unavailable")
    port = server.sockets[0].getsockname()[1]
    store, scope, policy, broker, _, _ = guarded(tmp_path)
    scope.add_rule(kind="exclude", host="::1")
    settings = Settings(proxy_port=free_port(), api_port=free_port(), data_dir=tmp_path,
                        db_path=tmp_path / "guard.sqlite", confdir=tmp_path / "mitm")
    engine = ProxyEngine(settings, store, broker, policy)
    async with server:
        await engine.start()
        try:
            url = f"http://[::1%1]:{port}/"
            reader, writer = await asyncio.open_connection("127.0.0.1", settings.proxy_port)
            writer.write(f"GET {url} HTTP/1.1\r\nHost: [::1%1]:{port}\r\nConnection: close\r\n\r\n".encode())
            await writer.drain()
            assert await asyncio.wait_for(reader.read(), 3) == b""
            writer.close()
            await writer.wait_closed()
            replayed = await engine.replay.send(build_flow(url=url))
            assert replayed.error
            assert accepted == []
        finally:
            await engine.stop()
            store.close()


@pytest.mark.asyncio
async def test_manual_content_length_replay_never_reaches_an_in_scope_server(tmp_path):
    accepted = []

    async def target(reader, writer):
        accepted.append(True)
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(target, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    store, scope, policy, broker, _, _ = guarded(tmp_path)
    scope.add_rule(host="127.0.0.1")
    settings = Settings(proxy_port=free_port(), api_port=free_port(), data_dir=tmp_path,
                        db_path=tmp_path / "guard.sqlite", confdir=tmp_path / "mitm")
    engine = ProxyEngine(settings, store, broker, policy)
    async with server:
        await engine.start()
        try:
            headers = [["Host", f"127.0.0.1:{port}"], ["Content-Length", "1"]]
            manual = build_flow(
                url=f"http://127.0.0.1:{port}/", method="POST", headers=headers, body="12345",
                auto_content_length=False,
            )
            replayed = await engine.replay.send(manual)
            assert replayed.error
            assert accepted == []
            # The same request with automatic framing is in scope and goes out.
            automatic = build_flow(url=f"http://127.0.0.1:{port}/", method="POST", headers=headers, body="12345")
            assert (await engine.replay.send(automatic)).status_code == 200
            assert accepted == [True]
        finally:
            await engine.stop()
            store.close()
