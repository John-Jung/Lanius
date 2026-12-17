"""Lockdown Mode: Lanius-owned outbound traffic is refused, not just hidden.

Each test drives the real API, so a guard that only exists in the UI or
only on one of several paths fails here.
"""

from __future__ import annotations

import asyncio
import socket
import textwrap
from unittest import mock

import httpx
import pytest
from fastapi.testclient import TestClient

from app import updates, wordlists
from app.api.server import create_app
from app.config import Settings
from app.lockdown import LockdownBlocked

PLUGIN = textwrap.dedent(
    '''
    class Plugin:
        def request(self, flow):
            pass

    addons = [Plugin()]
    '''
)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def make_app(tmp_path):
    plugin_dir = tmp_path / "plugins"
    plugin_dir.mkdir(exist_ok=True)
    (plugin_dir / "stamp.py").write_text(PLUGIN)
    return create_app(
        Settings(
            proxy_port=free_port(),
            api_port=free_port(),
            data_dir=tmp_path,
            db_path=tmp_path / "api.sqlite",
            confdir=tmp_path / "mitm",
            plugins_dir=plugin_dir,
        )
    )


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.delenv("LANIUS_LOCKDOWN", raising=False)
    monkeypatch.delenv("LANIUS_LOCKDOWN_GLOBAL", raising=False)
    with TestClient(make_app(tmp_path), base_url="http://127.0.0.1") as c:
        yield c


def lock(client) -> None:
    assert client.put("/api/lockdown/project", json={"enabled": True}).json()["effective"]


def test_off_by_default(client) -> None:
    assert client.get("/api/lockdown").json() == {
        "global_enabled": False,
        "project_enabled": False,
        "effective": False,
        "scope_egress_enabled": False,
        "scope_egress_effective": False,
    }


def test_project_change_notifies_live_clients(client) -> None:
    queue = client.app.state.engine.broker.subscribe()
    try:
        result = client.put("/api/lockdown/project", json={"enabled": True}).json()
        events = []
        while not queue.empty():
            events.append(queue.get_nowait())
        event = next(item for item in events if item["type"] == "lockdown.changed")
        assert event == {"type": "lockdown.changed", "data": result}
    finally:
        client.app.state.engine.broker.unsubscribe(queue)


def test_scope_egress_is_project_owned_and_only_effective_with_lockdown(client) -> None:
    status = client.put(
        "/api/lockdown/scope-egress", json={"enabled": True}
    ).json()
    assert status["scope_egress_enabled"] is True
    assert status["scope_egress_effective"] is False

    status = client.put("/api/lockdown/project", json={"enabled": True}).json()
    assert status["scope_egress_effective"] is True
    assert client.app.state.engine.master.options.connection_strategy == "lazy"

    status = client.put("/api/lockdown/project", json={"enabled": False}).json()
    assert status["scope_egress_enabled"] is True
    assert status["scope_egress_effective"] is False
    assert client.app.state.engine.master.options.connection_strategy == "eager"


def test_manual_content_length_is_refused_while_the_scope_guard_is_active(client) -> None:
    replay = {
        "url": "http://127.0.0.1:9/", "method": "POST", "body": "12345",
        "headers": [["Host", "127.0.0.1"], ["Content-Length", "3"]], "auto_content_length": False,
    }
    fuzz = {
        "url": "http://127.0.0.1:9", "template": "GET /{{a}} HTTP/1.1\nHost: h\n\n",
        "payload_sets": [["1"]], "auto_content_length": False,
    }
    client.put("/api/lockdown/scope-egress", json={"enabled": True})
    client.put("/api/lockdown/project", json={"enabled": True})
    for endpoint, body in (("/api/replay/send", replay), ("/api/fuzzer/runs", fuzz)):
        res = client.post(endpoint, json=body)
        assert res.status_code == 423, endpoint
        assert res.json() == {"detail": "LOCKDOWN_MODE_BLOCKED"}
    assert client.get("/api/fuzzer/runs").json()["items"] == []

    # The guard, not Lockdown alone, is what the option conflicts with.
    client.put("/api/lockdown/scope-egress", json={"enabled": False})
    assert client.post("/api/replay/send", json={**replay, "timeout": 1}).status_code != 423


def test_global_env_forces_it_on(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("LANIUS_LOCKDOWN_GLOBAL", "1")
    with TestClient(make_app(tmp_path), base_url="http://127.0.0.1") as c:
        status = c.get("/api/lockdown").json()
        assert status["global_enabled"] and status["effective"]
        # The project switch cannot loosen the global one.
        assert c.put("/api/lockdown/project", json={"enabled": False}).json()["effective"]


def test_update_check_is_refused_before_any_request(client) -> None:
    lock(client)
    with mock.patch.object(updates, "_fetch_releases") as fetch:
        res = client.get("/api/updates", params={"refresh": "true"})
    assert res.status_code == 423
    assert res.json() == {"detail": "LOCKDOWN_MODE_BLOCKED"}
    fetch.assert_not_called()


def test_wordlist_download_is_refused(client) -> None:
    lock(client)
    with mock.patch.object(wordlists, "_fetch") as fetch:
        res = client.post("/api/wordlists/import", json={"list_id": "web-common"})
    assert res.status_code == 423
    fetch.assert_not_called()


def test_enabling_lockdown_cancels_an_update_check_in_flight(tmp_path) -> None:
    app = make_app(tmp_path)
    started = asyncio.Event()

    async def slow(policy=None):
        started.set()
        await asyncio.sleep(10)
        return []

    async def run() -> tuple[httpx.Response, httpx.Response]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as c:
            with mock.patch.object(updates, "_fetch_releases", slow):
                pending = asyncio.create_task(
                    c.get("/api/updates", params={"refresh": "true"})
                )
                await started.wait()
                await c.put("/api/lockdown/project", json={"enabled": True})
                blocked = await asyncio.wait_for(pending, 3)
            # The cancelled request must not leave the app wedged.
            after = await c.get("/api/lockdown")
            return blocked, after

    blocked, after = asyncio.run(run())
    assert blocked.status_code == 423
    assert after.status_code == 200


def test_plugins_are_suspended_and_restored(client) -> None:
    assert client.post("/api/plugins/stamp/enable").json()["loaded"] is True
    lock(client)
    plugin = next(p for p in client.get("/api/plugins").json()["items"] if p["name"] == "stamp")
    assert plugin["enabled"] is True and plugin["loaded"] is False

    assert client.post("/api/plugins/stamp/enable").status_code == 423
    assert client.post("/api/plugins/stamp/reload").status_code == 423

    client.put("/api/lockdown/project", json={"enabled": False})
    plugin = next(p for p in client.get("/api/plugins").json()["items"] if p["name"] == "stamp")
    assert plugin["loaded"] is True


@pytest.mark.parametrize(
    ("path", "payload", "method"),
    [
        ("/api/plugin-actions/missing.action/invoke", {"context": {}}, "invoke_action"),
        (
            "/api/plugin-payload-generators/missing.generator/generate",
            {"options": {}},
            "generate_payloads",
        ),
        (
            "/api/plugin-payload-processors/missing.processor/process",
            {"value": "x", "context": {}},
            "process_payload",
        ),
        (
            "/api/plugin-message-views/missing.view/render",
            {"message": {}},
            "render_message_view",
        ),
        (
            "/api/plugin-message-views/missing.view/apply",
            {"text": "x", "message": {}},
            "apply_message_view",
        ),
    ],
)
def test_plugin_contribution_apis_are_refused_before_dispatch(
    client, path, payload, method
) -> None:
    lock(client)
    registry = client.app.state.engine.plugins.registry
    with mock.patch.object(registry, method) as dispatch:
        response = client.post(path, json=payload)
    assert response.status_code == 423
    assert response.json() == {"detail": "LOCKDOWN_MODE_BLOCKED"}
    dispatch.assert_not_called()


@pytest.mark.parametrize(
    ("path", "method"),
    [
        ("/api/scanner/passive/missing-flow", "scan_passive"),
        ("/api/scanner/active/missing-flow", "start_active"),
    ],
)
def test_plugin_scanner_apis_are_refused_before_dispatch(client, path, method) -> None:
    lock(client)
    scanner = client.app.state.engine.scanner
    with mock.patch.object(scanner, method) as dispatch:
        response = client.post(path, json={})
    assert response.status_code == 423
    assert response.json() == {"detail": "LOCKDOWN_MODE_BLOCKED"}
    dispatch.assert_not_called()


def test_lockdown_keeps_builtin_codecs_and_codegen_available(client) -> None:
    lock(client)
    decoded = client.post(
        "/api/decode",
        json={"value": "aGVsbG8=", "steps": [{"codec": "base64", "direction": "decode"}]},
    )
    assert decoded.status_code == 200
    assert decoded.json()["output"] == "hello"

    rendered = client.post(
        "/api/codegen",
        json={"kind": "curl", "url": "https://example.test/"},
    )
    assert rendered.status_code == 200
    assert "example.test" in rendered.json()["text"]


def test_enabled_plugins_do_not_load_on_a_locked_start(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("LANIUS_LOCKDOWN", raising=False)
    monkeypatch.delenv("LANIUS_LOCKDOWN_GLOBAL", raising=False)
    with TestClient(make_app(tmp_path), base_url="http://127.0.0.1") as c:
        c.post("/api/plugins/stamp/enable")
        lock(c)
    with TestClient(make_app(tmp_path), base_url="http://127.0.0.1") as c:
        plugin = next(p for p in c.get("/api/plugins").json()["items"] if p["name"] == "stamp")
        assert plugin["enabled"] is True and plugin["loaded"] is False


def test_import_applies_a_locked_project(client) -> None:
    lock(client)
    exported = client.get("/api/project/export").json()
    client.put("/api/lockdown/project", json={"enabled": False})
    assert client.post("/api/project/import", json=exported).status_code == 200
    assert client.get("/api/lockdown").json()["effective"] is True


def test_import_cannot_turn_lockdown_off(client) -> None:
    lock(client)
    exported = client.get("/api/project/export").json()
    exported["settings"]["lockdown.project"] = "0"
    assert client.post("/api/project/import", json=exported).status_code == 200
    assert client.get("/api/lockdown").json()["project_enabled"] is True


def test_import_cannot_turn_an_effective_scope_guard_off(client) -> None:
    client.put("/api/lockdown/scope-egress", json={"enabled": True})
    lock(client)
    exported = client.get("/api/project/export").json()
    exported["settings"]["lockdown.scope_egress"] = "0"
    assert client.post("/api/project/import", json=exported).status_code == 200
    status = client.get("/api/lockdown").json()
    assert status["scope_egress_enabled"] is True
    assert status["scope_egress_effective"] is True


def test_catalogue_refresh_is_refused(client) -> None:
    """A plugin catalogue is a download, so it follows the same rule."""
    lock(client)
    res = client.get("/api/plugin-catalogue", params={"refresh": "true"})
    assert res.status_code == 423
    assert res.json() == {"detail": "LOCKDOWN_MODE_BLOCKED"}
    # The cached catalogue is local, so reading it stays allowed.
    local = client.get("/api/plugin-catalogue")
    assert local.status_code == 200
    assert [source["id"] for source in local.json()["sources"]] == ["official"]


def test_catalogue_install_is_refused_before_anything_is_unloaded(client) -> None:
    assert client.post("/api/plugins/stamp/enable").json()["loaded"] is True
    client.put("/api/lockdown/project", json={"enabled": False})
    lock(client)
    res = client.post(
        "/api/plugin-catalogue/install",
        json={"source": "example", "plugin": "stamp", "version": "1.0.0"},
    )
    assert res.status_code == 423
    plugin = next(p for p in client.get("/api/plugins").json()["items"] if p["name"] == "stamp")
    assert plugin["enabled"] is True


def test_catalogue_fetch_is_guarded_at_the_source(tmp_path, monkeypatch) -> None:
    """Even a caller that forgets to check cannot reach the network."""
    monkeypatch.delenv("LANIUS_LOCKDOWN", raising=False)
    monkeypatch.delenv("LANIUS_LOCKDOWN_GLOBAL", raising=False)
    app = make_app(tmp_path)
    catalogue = app.state.engine.plugin_catalogue
    with TestClient(app, base_url="http://127.0.0.1") as c:
        lock(c)
        with pytest.raises(LockdownBlocked):
            catalogue.fetch("https://example.invalid/catalogue.json", 1024)


@pytest.mark.parametrize("unlock_before_redirect", [False, True])
def test_catalogue_redirect_cannot_connect_after_lockdown_transition(client, unlock_before_redirect):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from app.plugin_trust import OFFICIAL_CATALOGUE_SOURCE

    first_request = threading.Event()
    release_redirect = threading.Event()
    followed = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/first":
                first_request.set()
                release_redirect.wait(timeout=10)
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{destination.server_port}/next")
            else:
                followed.set()
                self.send_response(200)
            self.end_headers()

        def log_message(self, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), Handler) as origin, HTTPServer(("127.0.0.1", 0), Handler) as destination:
        servers = (origin, destination)
        workers = [threading.Thread(target=server.serve_forever, daemon=True) for server in servers]
        for worker in workers:
            worker.start()
        try:
            source = {**OFFICIAL_CATALOGUE_SOURCE, "url": f"http://127.0.0.1:{origin.server_port}/first"}
            assert client.put("/api/plugin-catalogue/sources", json={"sources": [source]}).is_success
            with ThreadPoolExecutor(max_workers=1) as pool:
                refresh = pool.submit(client.get, "/api/plugin-catalogue?refresh=true")
                try:
                    assert first_request.wait(timeout=5)
                    lock(client)
                    if unlock_before_redirect:
                        assert client.put("/api/lockdown/project", json={"enabled": False}).is_success
                finally:
                    release_redirect.set()
                response = refresh.result(timeout=5)
            assert response.status_code == 423
            assert response.json()["detail"] == "LOCKDOWN_MODE_BLOCKED"
            assert not followed.is_set()
        finally:
            for server in servers:
                server.shutdown()
            for worker in workers:
                worker.join(timeout=5)


def test_lockdown_during_catalogue_install_preserves_enabled_plugin(client, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    preparing = threading.Event()
    downloaded = threading.Event()
    install_release = mock.Mock()

    def prepare_install(*args):
        preparing.set()
        assert downloaded.wait(timeout=5)
        return install_release

    engine = client.app.state.engine
    monkeypatch.setattr(engine.plugin_catalogue, "prepare_install", prepare_install)
    assert client.post("/api/plugins/stamp/enable").json()["loaded"]
    with ThreadPoolExecutor(max_workers=1) as pool:
        request = pool.submit(client.post, "/api/plugin-catalogue/install",
                              json={"source": "example", "plugin": "stamp"})
        try:
            assert preparing.wait(timeout=5)
            assert engine.plugins.get("stamp").loaded
            lock(client)
        finally:
            downloaded.set()
        assert request.result(timeout=5).status_code == 423
    install_release.assert_not_called()
    assert engine.plugins.get("stamp").enabled
    assert client.put("/api/lockdown/project", json={"enabled": False}).is_success
    assert engine.plugins.get("stamp").loaded
