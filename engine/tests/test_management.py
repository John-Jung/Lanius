"""Regression tests for the proxy/management socket boundary."""

import asyncio

import httpx

from app.addons.replay import build_flow
from .test_proxy import engine, free_port


async def test_proxy_cannot_forward_or_tunnel_to_management(tmp_path, monkeypatch):
    accepted = []

    async def management(reader, writer):
        accepted.append(True)
        await reader.readuntil(b"\r\n\r\n")
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Length: 7\r\nConnection: close\r\n\r\nprivate"
        )
        await writer.drain()
        writer.close()

    loop = asyncio.get_running_loop()
    resolve = loop.getaddrinfo

    async def resolve_alias(host, *args, **kwargs):
        return await resolve(
            "127.0.0.1" if host == "alias.test" else host, *args, **kwargs
        )

    monkeypatch.setattr(loop, "getaddrinfo", resolve_alias)
    proxy = engine(tmp_path, free_port())
    port = proxy.settings.api_port
    async with await asyncio.start_server(management, "127.0.0.1", port):
        await proxy.start()
        try:
            base = f"http://127.0.0.1:{port}"
            async with httpx.AsyncClient(trust_env=False) as direct:
                assert (await direct.get(base + "/mcp/mcp")).text == "private"
            for host in (
                "127.0.0.1",
                "localhost.",
                "127.1",
                "[::ffff:127.0.0.1]",
                "alias.test",
            ):
                authority = f"{host}:{port}"
                reader, writer = await asyncio.open_connection(
                    "127.0.0.1", proxy.settings.proxy_port
                )
                writer.write(
                    (
                        f"POST http://{authority}/mcp/mcp HTTP/1.1\r\nHost: {authority}\r\n"
                        "Content-Length: 0\r\nConnection: close\r\n\r\n"
                    ).encode()
                )
                await writer.drain()
                response = await asyncio.wait_for(reader.read(), 3)
                assert not response or response.startswith(b"HTTP/1.1 502"), (
                    host,
                    response[:200],
                )
                writer.close()
                await writer.wait_closed()
            reader, writer = await asyncio.open_connection(
                "127.0.0.1", proxy.settings.proxy_port
            )
            writer.write(
                f"CONNECT alias.test:{port} HTTP/1.1\r\nHost: alias.test:{port}\r\n\r\n".encode()
            )
            await writer.drain()
            assert b" 200 " not in await asyncio.wait_for(reader.readline(), 3)
            writer.close()
            await writer.wait_closed()
            assert accepted == [True]  # only the direct local client reached the socket
        finally:
            await proxy.stop()
            proxy.store.close()


async def test_dns_rebinding_cannot_send_management_bytes(tmp_path, monkeypatch):
    proxy = engine(tmp_path, free_port())
    port = proxy.settings.api_port
    received = []
    closed = asyncio.Event()

    async def management(reader, writer):
        received.append(await reader.read(4096))
        writer.close()
        closed.set()

    loop = asyncio.get_running_loop()
    resolve = loop.getaddrinfo
    calls = []

    async def rebind(host, *args, **kwargs):
        if host == "rebind.test":
            calls.append(host)
            host = "192.0.2.10" if len(calls) % 2 else "127.0.0.1"
        return await resolve(host, *args, **kwargs)

    monkeypatch.setattr(loop, "getaddrinfo", rebind)
    async with await asyncio.start_server(management, "127.0.0.1", port):
        await proxy.start()
        try:
            url = f"http://rebind.test:{port}/mcp/mcp"
            async with httpx.AsyncClient(
                proxy=f"http://127.0.0.1:{proxy.settings.proxy_port}", trust_env=False
            ) as client:
                assert (await client.get(url)).status_code == 502
            await asyncio.wait_for(closed.wait(), 3)
            closed.clear()
            record = await proxy.replay.send(build_flow(url=url))
            assert record.error or record.status_code == 502
            await asyncio.wait_for(closed.wait(), 3)
            assert len(calls) == 4
            assert received == [b"", b""]
        finally:
            await proxy.stop()
            proxy.store.close()


async def test_configured_upstream_cannot_relay_a_management_tunnel(tmp_path):
    requests = []

    async def upstream(reader, writer):
        requests.append(await reader.readuntil(b"\r\n\r\n"))
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
        )
        await writer.drain()
        writer.close()

    proxy = engine(tmp_path, free_port())
    port = proxy.settings.api_port
    async with await asyncio.start_server(upstream, "127.0.0.1", 0) as server:
        await proxy.set_upstream(
            f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        )
        await proxy.start()
        try:
            for host in ("127.0.0.1", "alias.test"):
                reader, writer = await asyncio.open_connection(
                    "127.0.0.1", proxy.settings.proxy_port
                )
                writer.write(
                    f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n\r\n".encode()
                )
                await writer.drain()
                assert await asyncio.wait_for(reader.read(), 3) == b""
                writer.close()
                await writer.wait_closed()
            assert not requests
            # A remote HTTP service can still use the same port number.
            async with httpx.AsyncClient(
                proxy=f"http://127.0.0.1:{proxy.settings.proxy_port}", trust_env=False
            ) as client:
                response = await client.get(f"http://target.test:{port}/")
            assert response.status_code == 200
            assert requests[0].startswith(f"GET http://target.test:{port}/ ".encode())
        finally:
            await proxy.stop()
            proxy.store.close()


async def test_proxy_cannot_reach_the_remote_mcp_listener(tmp_path):
    """The optional MCP-only listener is as off-limits as the API port."""
    accepted = []

    async def remote_mcp(reader, writer):
        accepted.append(True)
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
        await writer.drain()
        writer.close()

    proxy = engine(tmp_path, free_port())
    remote_port = free_port()

    async def through_proxy() -> bytes:
        reader, writer = await asyncio.open_connection("127.0.0.1", proxy.settings.proxy_port)
        authority = f"127.0.0.1:{remote_port}"
        writer.write(
            (
                f"POST http://{authority}/mcp/mcp HTTP/1.1\r\nHost: {authority}\r\n"
                "Content-Length: 0\r\nConnection: close\r\n\r\n"
            ).encode()
        )
        await writer.drain()
        response = await asyncio.wait_for(reader.read(), 3)
        writer.close()
        await writer.wait_closed()
        return response

    async with await asyncio.start_server(remote_mcp, "127.0.0.1", remote_port):
        await proxy.start()
        try:
            # Unknown to the guard, it is just another local service.
            assert (await through_proxy()).startswith(b"HTTP/1.1 200")
            proxy.management_guard.extra_listeners = lambda: [("127.0.0.1", remote_port)]
            response = await through_proxy()
            assert not response or response.startswith(b"HTTP/1.1 502"), response[:200]
            assert accepted == [True]
        finally:
            await proxy.stop()
            proxy.store.close()
