"""Fuzzer tests: fuzz runs execute against a real local HTTP server."""

from __future__ import annotations

import asyncio
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fastapi.testclient import TestClient

from app.addons.fuzzer import (
    FuzzerAddon,
    FuzzerError,
    apply_payloads,
    count_requests,
    find_positions,
    generate_payload_tuples,
    parse_request_template,
    strip_markers,
)
from app.api.server import create_app
from app.config import Settings
from app.db.store import FlowRecord, FlowStore

OPEN, CLOSE = "{{", "}}"


class Target(BaseHTTPRequestHandler):
    """A tiny app with one 'valid' credential, so a run can find it."""

    protocol_version = "HTTP/1.1"
    hits: list[str] = []

    def do_GET(self) -> None:  # noqa: N802
        Target.hits.append(self.path)
        if self.path == "/login?user=admin&pw=letmein":
            body, status = b"welcome admin", 200
        elif self.path.startswith("/login"):
            body, status = b"denied", 403
        else:
            body, status = b"not found", 404
        self.send_response(status)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture(scope="module")
def target():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Target)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture()
def client(tmp_path):
    settings = Settings(
        proxy_port=free_port(),
        api_port=free_port(),
        data_dir=tmp_path,
        db_path=tmp_path / "i.sqlite",
        confdir=tmp_path / "mitm",
    )
    with TestClient(create_app(settings), base_url="http://127.0.0.1") as c:
        yield c


# --- positions ------------------------------------------------------------


def test_find_positions() -> None:
    positions = find_positions(f"GET /a?x={OPEN}1{CLOSE}&y={OPEN}2{CLOSE} HTTP/1.1")
    assert [p.value for p in positions] == ["1", "2"]


def test_find_positions_none() -> None:
    assert find_positions("GET / HTTP/1.1") == []


def test_unbalanced_marker_raises() -> None:
    with pytest.raises(FuzzerError):
        find_positions(f"GET /a?x={OPEN}1 HTTP/1.1")
    with pytest.raises(FuzzerError):
        find_positions(f"GET /a?x={OPEN}1{OPEN}2{CLOSE}{CLOSE} HTTP/1.1")


def test_a_close_outside_a_marker_is_text() -> None:
    """Nested JSON ends in a close marker; it must not void a marked query."""
    template = (
        f"POST /a?q={OPEN}x{CLOSE} HTTP/1.1\n"
        'Cookie: prefs={"a":{"b":1}}\n\n'
        '{"user":{"id":1}}'
    )
    assert [p.value for p in find_positions(template)] == ["x"]
    assert strip_markers(template).endswith('{"user":{"id":1}}')
    assert apply_payloads(template, ["y"]).startswith("POST /a?q=y ")
    # A marker closing a JSON value leaves the object's own braces alone.
    assert strip_markers(f'{{"a":{{"b":{OPEN}1{CLOSE}}}}}') == '{"a":{"b":1}}'


def test_strip_markers_restores_base_request() -> None:
    template = f"GET /a?x={OPEN}base{CLOSE} HTTP/1.1"
    assert strip_markers(template) == "GET /a?x=base HTTP/1.1"


def test_apply_payloads_substitutes_each_position() -> None:
    template = f"GET /a?x={OPEN}1{CLOSE}&y={OPEN}2{CLOSE} HTTP/1.1"
    assert apply_payloads(template, ["A", "B"]) == "GET /a?x=A&y=B HTTP/1.1"


def test_apply_payloads_none_keeps_base_value() -> None:
    template = f"GET /a?x={OPEN}base{CLOSE}&y={OPEN}other{CLOSE} HTTP/1.1"
    assert apply_payloads(template, ["A", None]) == "GET /a?x=A&y=other HTTP/1.1"


def test_apply_payloads_rejects_wrong_count() -> None:
    with pytest.raises(FuzzerError):
        apply_payloads(f"GET /{OPEN}a{CLOSE} HTTP/1.1", ["x", "y"])


# --- run types ---------------------------------------------------------


def test_single_position_walks_one_position_at_a_time() -> None:
    tuples = list(generate_payload_tuples("single_position", 2, [["a", "b"]]))
    assert len(tuples) == 4
    assert tuples[0][0] == ["a", None]
    assert tuples[2][0] == [None, "a"]
    assert count_requests("single_position", 2, [["a", "b"]]) == 4


def test_shared_payload_uses_one_payload_everywhere() -> None:
    tuples = list(generate_payload_tuples("shared_payload", 3, [["a", "b"]]))
    assert [t[0] for t in tuples] == [["a", "a", "a"], ["b", "b", "b"]]
    assert count_requests("shared_payload", 3, [["a", "b"]]) == 2


def test_lockstep_zips_sets() -> None:
    tuples = list(
        generate_payload_tuples("lockstep", 2, [["u1", "u2"], ["p1", "p2", "p3"]])
    )
    assert [t[0] for t in tuples] == [["u1", "p1"], ["u2", "p2"]]
    assert count_requests("lockstep", 2, [["u1", "u2"], ["p1", "p2", "p3"]]) == 2


def test_cartesian_is_a_cartesian_product() -> None:
    tuples = list(
        generate_payload_tuples("cartesian", 2, [["u1", "u2"], ["p1", "p2"]])
    )
    assert len(tuples) == 4
    assert ["u2", "p1"] in [t[0] for t in tuples]
    assert count_requests("cartesian", 2, [["u1", "u2"], ["p1", "p2"]]) == 4


def test_counts_reject_missing_positions_or_payloads() -> None:
    with pytest.raises(FuzzerError):
        count_requests("single_position", 0, [["a"]])
    with pytest.raises(FuzzerError):
        count_requests("single_position", 1, [])


def test_multi_position_modes_need_enough_sets() -> None:
    with pytest.raises(FuzzerError):
        count_requests("lockstep", 2, [["a"]])
    with pytest.raises(FuzzerError):
        count_requests("cartesian", 2, [["a"]])


# --- request parsing ------------------------------------------------------


def test_parse_request_template() -> None:
    payload = parse_request_template(
        "http://h:1", "POST /login HTTP/1.1\nHost: h\nX: 1\n\nuser=a"
    )
    assert payload["url"] == "http://h:1/login"
    assert payload["method"] == "POST"
    assert payload["headers"] == [["Host", "h"], ["X", "1"]]
    assert payload["body"] == "user=a"


def test_parse_request_template_rejects_garbage() -> None:
    with pytest.raises(FuzzerError):
        parse_request_template("http://h", "")
    with pytest.raises(FuzzerError):
        parse_request_template("http://h", "GET\n\n")


def test_parse_request_template_can_take_the_destination_from_host() -> None:
    payload = parse_request_template(
        "https://old.test", "GET /next?q=1 HTTP/1.1\nHost: new.test:8443\n\n", True,
    )
    assert payload["url"] == "https://new.test:8443/next?q=1"
    absolute = parse_request_template(
        "http://old.test", "GET http://ignored.test/path HTTP/1.1\nHost: [::1]:8080\n\n", True,
    )
    assert absolute["url"] == "http://[::1]:8080/path"


@pytest.mark.parametrize("headers", [
    "", "Host: one\nHost: two", "Host: user@site", "Host: a/b", "Host: a b",
    "Host: a:99999", "Host: a:port",
])
def test_host_destination_rejects_ambiguous_hosts(headers) -> None:
    with pytest.raises(FuzzerError):
        parse_request_template("https://old.test", f"GET / HTTP/1.1\n{headers}\n\n", True)


# --- API + real runs ---------------------------------------------------


def test_positions_endpoint(client) -> None:
    data = client.post(
        "/api/fuzzer/positions",
        json={"template": f"GET /a?x={OPEN}1{CLOSE} HTTP/1.1"},
    ).json()
    assert data["count"] == 1
    assert data["preview"] == "GET /a?x=1 HTTP/1.1"


def test_positions_endpoint_rejects_unbalanced(client) -> None:
    res = client.post(
        "/api/fuzzer/positions", json={"template": f"GET /{OPEN}x HTTP/1.1"}
    )
    assert res.status_code == 400


def test_plan_endpoint_counts_requests(client) -> None:
    data = client.post(
        "/api/fuzzer/plan",
        json={
            "url": "http://h",
            "template": f"GET /?u={OPEN}a{CLOSE}&p={OPEN}b{CLOSE} HTTP/1.1",
            "mode": "cartesian",
            "payload_sets": [["1", "2"], ["x", "y", "z"]],
        },
    ).json()
    assert data["total"] == 6


def test_plan_rejects_unknown_mode(client) -> None:
    res = client.post(
        "/api/fuzzer/plan",
        json={
            "url": "http://h",
            "template": f"GET /{OPEN}a{CLOSE} HTTP/1.1",
            "mode": "howitzer",
            "payload_sets": [["1"]],
        },
    )
    assert res.status_code == 400


@pytest.mark.parametrize("body", [
    {"url": "ftp://h", "template": f"GET /{OPEN}a{CLOSE} HTTP/1.1\nHost: h\n\n"},
    {"url": "http://", "template": f"GET /{OPEN}a{CLOSE} HTTP/1.1\nHost: h\n\n"},
    {"url": "http://h", "template": f"GET /{OPEN}a{CLOSE} HTTP/1.1\n\n", "use_host_header": True},
    {"url": "http://h", "template": f"GET /{OPEN}a{CLOSE} HTTP/1.1\nHost: a\nHost: b\n\n",
     "use_host_header": True},
    {"url": "h", "template": f"GET /{OPEN}a{CLOSE} HTTP/1.1\nHost: h\n\n", "use_host_header": True},
    {"url": "http://h:99999", "template": f"GET /{OPEN}a{CLOSE} HTTP/1.1\nHost: h\n\n"},
    {"url": "http://h:port", "template": f"GET /{OPEN}a{CLOSE} HTTP/1.1\nHost: h\n\n"},
    # A Host written without a marker goes out as is, so it is checked now.
    {"url": "http://h", "template": f"GET /{OPEN}a{CLOSE} HTTP/1.1\nHost: a b\n\n", "use_host_header": True},
    {"url": "http://h", "template": f"GET /{OPEN}a{CLOSE} HTTP/1.1\nHost: a:99999\n\n", "use_host_header": True},
    {"url": "http://h", "template": f"GET /{OPEN}a{CLOSE} HTTP/1.1\nHost:\n\n", "use_host_header": True},
])
def test_unfixable_destination_is_rejected_before_any_request(client, body) -> None:
    # Otherwise every request of the run fails the same way, each one
    # written and published as a result.
    for endpoint in ("/api/fuzzer/plan", "/api/fuzzer/runs"):
        res = client.post(endpoint, json={**body, "payload_sets": [["1"]]})
        assert res.status_code == 400, endpoint
    assert client.get("/api/fuzzer/runs").json()["items"] == []


@pytest.mark.parametrize("body", [
    # A Host whose value is only ever a payload is still one Host header.
    {"url": "https://h", "template": f"GET / HTTP/1.1\nHost: {OPEN}{CLOSE}\n\n", "use_host_header": True},
    # Only the scheme matters once the Host header picks the server.
    {"url": "https://", "template": f"GET / HTTP/1.1\nHost: {OPEN}a{CLOSE}\n\n", "use_host_header": True},
    # An absolute-form request line does not need a host in the URL.
    {"url": "http://", "template": f"GET http://h/{OPEN}a{CLOSE} HTTP/1.1\n\n"},
    # A payload decides whether this Host is valid, so only a request can tell.
    {"url": "https://h", "template": f"GET / HTTP/1.1\nHost: a:{OPEN}99999{CLOSE}\n\n", "use_host_header": True},
])
def test_payload_dependent_destinations_are_planned(client, body) -> None:
    res = client.post("/api/fuzzer/plan", json={**body, "payload_sets": [["1"]]})
    assert res.status_code == 200, res.text
    assert res.json()["total"] == 1


def wait_for(client, run_id: str, timeout: float = 20.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        data = client.get(f"/api/fuzzer/runs/{run_id}").json()
        if data["status"] in ("completed", "failed", "stopped"):
            return data
        time.sleep(0.05)
    raise AssertionError(f"run {run_id} did not finish: {data}")


def test_single_position_run_finds_the_valid_password(client, target) -> None:
    Target.hits.clear()
    template = f"GET /login?user=admin&pw={OPEN}guess{CLOSE} HTTP/1.1\nHost: t\n\n"
    started = client.post(
        "/api/fuzzer/runs",
        json={
            "url": target,
            "template": template,
            "mode": "single_position",
            "payload_sets": [["wrong1", "letmein", "wrong2"]],
        },
    ).json()

    done = wait_for(client, started["id"])
    assert done["status"] == "completed"
    assert done["completed"] == 3

    by_payload = {r["payloads"][0]: r for r in done["results"]}
    assert by_payload["letmein"]["status_code"] == 200
    assert by_payload["wrong1"]["status_code"] == 403
    assert by_payload["letmein"]["length"] == len(b"welcome admin")
    # every payload really hit the server
    assert len(Target.hits) >= 3


@pytest.mark.parametrize("restrict_capture", [False, True])
def test_concurrent_run_recovers_stale_request_numbers(client, target, restrict_capture) -> None:
    client.patch("/api/scope", json={"restrict_capture": restrict_capture})
    store = client.app.state.store
    store.upsert(FlowRecord(id="collision", request_number=2801))
    store.upsert(FlowRecord(id="latest", request_number=3164))
    with store._lock, store._conn:
        store._conn.execute("UPDATE flow_request_sequence SET next_value = 2801")

    payloads = [f"guess-{index}" for index in range(31)] + ["letmein"]
    started = client.post("/api/fuzzer/runs", json={
        "url": target,
        "template": f"GET /login?user=admin&pw={OPEN}guess{CLOSE} HTTP/1.1\nHost: t\n\n",
        "payload_sets": [payloads],
        "concurrency": 8,
    })
    assert started.status_code == 200
    done = wait_for(client, started.json()["id"])
    assert done["status"] == "completed"
    assert done["completed"] == len(payloads)
    assert len(done["results"]) == len(payloads)
    assert all(result["error"] is None for result in done["results"])
    assert [result["status_code"] for result in done["results"]] == [403] * 31 + [200]

    flow_ids = [result["flow_id"] for result in done["results"]]
    assert len(set(flow_ids)) == len(payloads)
    records = [store.get(flow_id) for flow_id in flow_ids]
    assert all(record is not None and record.source == "fuzzer" for record in records)
    assert sorted(record.request_number for record in records) == list(range(3165, 3197))
    assert store.get("collision").request_number == 2801
    assert store.get("latest").request_number == 3164
    assert client.portal is not None
    client.portal.call(client.app.state.engine.capture.flush)
    assert client.app.state.engine.capture.writer_status()["write_failures"] == 0


def test_cartesian_run_sends_every_combination(client, target) -> None:
    template = (
        f"GET /login?user={OPEN}u{CLOSE}&pw={OPEN}p{CLOSE} HTTP/1.1\nHost: t\n\n"
    )
    started = client.post(
        "/api/fuzzer/runs",
        json={
            "url": target,
            "template": template,
            "mode": "cartesian",
            "payload_sets": [["admin", "guest"], ["letmein", "nope"]],
        },
    ).json()
    done = wait_for(client, started["id"])
    assert done["completed"] == 4
    hits = {tuple(r["payloads"]): r["status_code"] for r in done["results"]}
    assert hits[("admin", "letmein")] == 200
    assert hits[("guest", "letmein")] == 403


def test_results_are_ordered_by_index(client, target) -> None:
    template = f"GET /login?user=admin&pw={OPEN}x{CLOSE} HTTP/1.1\nHost: t\n\n"
    started = client.post(
        "/api/fuzzer/runs",
        json={
            "url": target,
            "template": template,
            "payload_sets": [[f"p{i}" for i in range(10)]],
        },
    ).json()
    done = wait_for(client, started["id"])
    assert [r["index"] for r in done["results"]] == list(range(10))


def test_result_events_count_results_in_publish_order(client, target) -> None:
    """A subscriber that saw fewer results than ``completed`` missed some."""
    broker = client.app.state.broker
    seen: list[tuple[int, int]] = []
    original = broker.publish

    def record(event_type, data):
        if event_type == "fuzzer.result":
            seen.append((data["result"]["index"], data["completed"]))
        return original(event_type, data)

    broker.publish = record
    template = f"GET /login?pw={OPEN}x{CLOSE} HTTP/1.1\nHost: t\n\n"
    started = client.post(
        "/api/fuzzer/runs",
        json={"url": target, "template": template, "payload_sets": [[f"p{i}" for i in range(12)]], "concurrency": 4},
    ).json()
    wait_for(client, started["id"])
    assert [completed for _index, completed in seen] == list(range(1, 13))
    assert sorted(index for index, _completed in seen) == list(range(12))


def test_run_is_listed_and_retrievable(client, target) -> None:
    started = client.post(
        "/api/fuzzer/runs",
        json={
            "url": target,
            "template": f"GET /login?pw={OPEN}a{CLOSE} HTTP/1.1\nHost: t\n\n",
            "payload_sets": [["a"]],
        },
    ).json()
    wait_for(client, started["id"])
    listed = client.get("/api/fuzzer/runs").json()["items"]
    assert started["id"] in [a["id"] for a in listed]


def test_run_history_survives_engine_restart(tmp_path, target) -> None:
    settings = Settings(
        proxy_port=free_port(), api_port=free_port(), data_dir=tmp_path,
        db_path=tmp_path / "runs.sqlite", confdir=tmp_path / "mitm",
    )
    template = f"GET /login?pw={OPEN}base{CLOSE} HTTP/1.1\nHost: t\n\n"
    with TestClient(create_app(settings), base_url="http://127.0.0.1") as first:
        started = first.post("/api/fuzzer/runs", json={
            "url": target, "template": template,
            "payload_sets": [["wrong", "letmein"]],
        }).json()
        done = wait_for(first, started["id"])
        assert done["completed"] == 2
    with TestClient(create_app(settings), base_url="http://127.0.0.1") as reopened:
        restored = reopened.get(f"/api/fuzzer/runs/{started['id']}").json()
        assert restored["status"] == "completed"
        assert restored["template"] == template
        assert restored["payload_sets"] == [["wrong", "letmein"]]
        assert [item["payloads"][0] for item in restored["results"]] == ["wrong", "letmein"]
        assert started["id"] in [item["id"] for item in reopened.get("/api/fuzzer/runs").json()["items"]]
        assert reopened.app.state.engine.fuzzer.runs[started["id"]].results == []


def test_host_header_run_sends_to_the_substituted_host(tmp_path, target) -> None:
    settings = Settings(
        proxy_port=free_port(), api_port=free_port(), data_dir=tmp_path,
        db_path=tmp_path / "host.sqlite", confdir=tmp_path / "mitm",
    )
    authority = target.removeprefix("http://")
    template = f"GET /login?pw=x HTTP/1.1\nHost: {OPEN}nowhere.invalid{CLOSE}\n\n"
    with TestClient(create_app(settings), base_url="http://127.0.0.1") as first:
        started = first.post("/api/fuzzer/runs", json={
            "url": "http://nowhere.invalid", "template": template,
            "payload_sets": [[authority]], "use_host_header": True,
            "auto_content_length": False,
        }).json()
        assert started["use_host_header"] is True
        done = wait_for(first, started["id"])
        assert [item["status_code"] for item in done["results"]] == [403]
    with TestClient(create_app(settings), base_url="http://127.0.0.1") as reopened:
        restored = reopened.get(f"/api/fuzzer/runs/{started['id']}").json()
        assert restored["use_host_header"] is True
        assert restored["auto_content_length"] is False


@pytest.mark.asyncio
async def test_stop_during_final_save_remains_stopped(tmp_path):
    class Store:
        def __init__(self):
            self.status = ""
            self.final_save_started = threading.Event()
            self.release_final_save = threading.Event()

        def interrupt_fuzzer_runs(self):
            pass

        def list_fuzzer_runs(self, *, include_results=True):
            return []

        def save_fuzzer_run(self, run):
            if run["status"] == "completed":
                self.final_save_started.set()
                assert self.release_final_save.wait(5)
            self.status = run["status"]

        def save_fuzzer_result(self, run_id, result):
            pass

    class Replay:
        auto_decompress = False

        async def send(self, flow, *, http_mode=None):
            return type("Record", (), dict(
                status_code=200, response_size=0, duration_ms=1, error=None, id="flow"
            ))()

    store = Store()
    store.get_setting = lambda key: None
    addon = FuzzerAddon(Replay(), store=store)
    run = await addon.start(
        url="http://example.test", template="GET /{{x}} HTTP/1.1\nHost: example.test\n\n",
        payload_sets=[["a"]],
    )
    try:
        assert await asyncio.to_thread(store.final_save_started.wait, 5)
        stopping = asyncio.create_task(addon.stop(run.id))
        await asyncio.sleep(0)
        assert not stopping.done()
    finally:
        store.release_final_save.set()
    await stopping
    assert store.status == "stopped"
    assert run.status == "stopped"


def test_import_waits_for_fuzzer_start(client, target):
    exported = client.get("/api/project/export").json()
    store = client.app.state.store
    original_save = store.save_fuzzer_run
    saving = threading.Event()
    release = threading.Event()

    def delayed_save(run):
        if run["status"] == "pending":
            saving.set()
            assert release.wait(5)
        return original_save(run)

    store.save_fuzzer_run = delayed_save
    body = {
        "url": target,
        "template": "GET /{{x}} HTTP/1.1\nHost: t\n\n",
        "payload_sets": [["a"]],
        "concurrency": 1,
        "delay": 5,
    }
    with ThreadPoolExecutor(max_workers=2) as pool:
        start = pool.submit(client.post, "/api/fuzzer/runs", json=body)
        try:
            assert saving.wait(5)
            importing = pool.submit(client.post, "/api/project/import", json=exported)
            # Import must not replace the project while start is persisting.
            time.sleep(0.1)
            assert not importing.done()
        finally:
            release.set()
        assert start.result(timeout=10).status_code == 200
        assert importing.result(timeout=10).status_code == 200
    assert client.get("/api/fuzzer/runs").json()["items"] == []
    assert store.list_fuzzer_runs() == []


def test_stop_waits_for_project_import(client, target):
    exported = client.get("/api/project/export").json()
    started = client.post("/api/fuzzer/runs", json={
        "url": target,
        "template": "GET /{{x}} HTTP/1.1\nHost: t\n\n",
        "payload_sets": [["a"]],
        "delay": 5,
    }).json()
    store = client.app.state.store
    original_restore = store.restore_database
    importing = threading.Event()
    release = threading.Event()

    def delayed_restore(path, **kwargs):
        importing.set()
        assert release.wait(5)
        return original_restore(path, **kwargs)

    store.restore_database = delayed_restore
    with ThreadPoolExecutor(max_workers=2) as pool:
        import_request = pool.submit(client.post, "/api/project/import", json=exported)
        try:
            assert importing.wait(5)
            stop_request = pool.submit(client.post, f"/api/fuzzer/runs/{started['id']}/stop")
            time.sleep(0.1)
            assert not stop_request.done()
        finally:
            release.set()
        assert import_request.result(timeout=10).status_code == 200
        assert stop_request.result(timeout=10).status_code == 404
    assert store.list_fuzzer_runs() == []


def test_dashboard_lists_active_run(client, target) -> None:
    started = client.post("/api/fuzzer/runs", json={
        "url": target,
        "template": f"GET /login?pw={OPEN}a{CLOSE} HTTP/1.1\nHost: t\n\n",
        "payload_sets": [["a", "b"]],
        "concurrency": 1, "delay": 0.5,
    }).json()
    dashboard = client.get("/api/dashboard").json()
    assert started["id"] in [run["id"] for run in dashboard["fuzzer_runs"]]
    client.post(f"/api/fuzzer/runs/{started['id']}/stop")


def test_unknown_run_404(client) -> None:
    assert client.get("/api/fuzzer/runs/nope").status_code == 404
    assert client.post("/api/fuzzer/runs/nope/stop").status_code == 404


def test_run_reports_connection_errors(client) -> None:
    dead = free_port()
    started = client.post(
        "/api/fuzzer/runs",
        json={
            "url": f"http://127.0.0.1:{dead}",
            "template": f"GET /{OPEN}a{CLOSE} HTTP/1.1\nHost: t\n\n",
            "payload_sets": [["x", "y"]],
        },
    ).json()
    done = wait_for(client, started["id"])
    assert done["status"] == "completed"
    assert all(r["error"] for r in done["results"])


def test_run_without_positions_is_rejected(client, target) -> None:
    res = client.post(
        "/api/fuzzer/runs",
        json={
            "url": target,
            "template": "GET /login HTTP/1.1\nHost: t\n\n",
            "payload_sets": [["a"]],
        },
    )
    assert res.status_code == 400


def test_oversized_run_is_rejected(client) -> None:
    res = client.post(
        "/api/fuzzer/plan",
        json={
            "url": "http://h",
            "template": f"GET /?a={OPEN}1{CLOSE}&b={OPEN}2{CLOSE} HTTP/1.1",
            "mode": "cartesian",
            "payload_sets": [[str(i) for i in range(1000)]] * 2,
        },
    )
    assert res.status_code == 400
    assert "limit" in res.json()["detail"]


def test_run_results_are_recorded_as_flows(client, target) -> None:
    started = client.post(
        "/api/fuzzer/runs",
        json={
            "url": target,
            "template": f"GET /login?pw={OPEN}a{CLOSE} HTTP/1.1\nHost: t\n\n",
            "payload_sets": [["traceable"]],
        },
    ).json()
    done = wait_for(client, started["id"])
    flow_id = done["results"][0]["flow_id"]
    stored = client.get(f"/api/flows/{flow_id}").json()
    assert stored["source"] == "fuzzer"
    assert "traceable" in (stored["query"] or "")
