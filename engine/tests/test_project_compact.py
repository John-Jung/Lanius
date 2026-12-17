"""Project cleanup must reclaim disk space without mixing or erasing other work."""

from __future__ import annotations

import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from random import Random
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.api.server import create_app
from app.config import Settings
from app.db.store import FlowRecord
from app.db import store as store_module


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture()
def client(tmp_path):
    settings = Settings(
        proxy_port=free_port(),
        api_port=free_port(),
        data_dir=tmp_path,
        db_path=tmp_path / "project.sqlite",
        confdir=tmp_path / "mitm",
    )
    with TestClient(create_app(settings), base_url="http://127.0.0.1") as api:
        yield api


def seed(client: TestClient, flow_id: str, host: str, port: int = 443) -> None:
    client.app.state.store.upsert(
        FlowRecord(
            id=flow_id,
            scheme="https",
            host=host,
            port=port,
            path="/large",
            method="GET",
            started_at=time.time(),
            response_body=b"x" * (512 * 1024),
            response_size=512 * 1024,
        )
    )


def site(preview: dict, host: str, port: int = 443) -> dict:
    return next(
        row for row in preview["sites"] if row["host"] == host and row["port"] == port
    )


def test_preview_marks_scope_and_exact_sites(client: TestClient) -> None:
    seed(client, "a", "keep.test")
    seed(client, "b", "noise.test")
    seed(client, "c", "keep.test", 8443)
    client.post("/api/scope/rules", json={"kind": "include", "host": "keep.test"})

    preview = client.get("/api/project/compact").json()
    assert preview["total_flows"] == 3
    assert len(preview["sites"]) == 3
    assert site(preview, "keep.test")["in_scope"] is True
    assert site(preview, "noise.test")["in_scope"] is False
    assert site(preview, "noise.test")["content_bytes"] >= 512 * 1024


def test_selected_target_is_deleted_and_other_project_state_stays(client: TestClient) -> None:
    seed(client, "keep", "same.test")
    seed(client, "remove", "same.test", 8443)
    client.post("/api/scope/rules", json={"kind": "include", "host": "same.test"})
    client.put("/api/workspace/replay", json={"value": [{"name": "saved tab"}]})
    scope_before = client.get("/api/scope").json()["rules"]
    before = client.get("/api/project/compact").json()

    result = client.post(
        "/api/project/compact", json={"sites": [site(before, "same.test", 8443)]}
    ).json()

    assert result["deleted"] == 1
    assert result["reclaim_error"] is None
    assert result["after_bytes"] < result["before_bytes"]
    assert client.get("/api/flows/remove").status_code == 404
    assert client.get("/api/flows/keep").status_code == 200
    assert client.get("/api/scope").json()["rules"] == scope_before
    assert client.get("/api/workspace/replay").json()["value"] == [
        {"name": "saved tab"}
    ]


def test_changed_preview_refuses_deletion(client: TestClient) -> None:
    seed(client, "first", "noise.test")
    preview = client.get("/api/project/compact").json()
    seed(client, "second", "noise.test")

    result = client.post(
        "/api/project/compact", json={"sites": [site(preview, "noise.test")]}
    )
    assert result.status_code == 409
    assert client.get("/api/status").json()["flows"] == 2


def test_compact_only_keeps_remaining_requests(client: TestClient) -> None:
    seed(client, "keep", "keep.test")
    seed(client, "old", "old.test")
    client.app.state.store.delete_by_prefix(host="old.test")
    before = client.get("/api/project/compact").json()
    result = client.post("/api/project/compact", json={"sites": []}).json()

    assert result["deleted"] == 0
    assert result["after_bytes"] <= result["before_bytes"]
    assert client.get("/api/flows/keep").status_code == 200
    assert before["total_flows"] == 1


def test_single_large_target_reports_each_delete_batch(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    for flow_id in ("first", "second", "third"):
        seed(client, flow_id, "noise.test")
    monkeypatch.setattr(store_module, "COMPACT_DELETE_BATCH_SIZE", 2)
    reported: list[tuple[int, int]] = []

    deleted = client.app.state.store.delete_sites(
        [("https", "noise.test", 443, 3)],
        lambda processed, total: reported.append((processed, total)),
    )

    assert deleted == 3
    assert reported == [(2, 3), (3, 3)]
    assert client.app.state.store.compact_overview()["total_flows"] == 0


def test_progress_is_visible_during_compaction_and_rejects_overlap(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed(client, "remove", "noise.test")
    preview = client.get("/api/project/compact").json()
    operation_id = str(uuid4())
    entered = threading.Event()
    release = threading.Event()
    store = client.app.state.store
    original_reclaim = store.reclaim_space

    def slow_reclaim(on_phase):
        on_phase("vacuuming")
        entered.set()
        assert release.wait(timeout=10)
        original_reclaim(on_phase)

    monkeypatch.setattr(store, "reclaim_space", slow_reclaim)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(
                client.post,
                "/api/project/compact",
                json={"operation_id": operation_id, "sites": [site(preview, "noise.test")]},
            )
            assert entered.wait(timeout=10)
            progress = client.get(f"/api/project/compact/progress/{operation_id}")
            assert progress.status_code == 200
            assert progress.json()["phase"] == "vacuuming"
            assert progress.json()["processed_flows"] == 1
            assert progress.json()["total_flows"] == 1
            assert progress.json()["active"] is True
            assert 0 < progress.json()["percent"] < 100
            running = client.get("/api/project/compact/progress").json()
            assert running["operation_id"] == operation_id
            assert client.post("/api/project/compact", json={"sites": []}).status_code == 409
            release.set()
            assert future.result(timeout=10).status_code == 200
    finally:
        release.set()

    finished = client.get(f"/api/project/compact/progress/{operation_id}").json()
    assert finished["phase"] == "done"
    assert finished["percent"] == 100
    assert client.get("/api/project/compact/progress").json() == {"active": False}
    assert client.get(f"/api/project/compact/progress/{uuid4()}").status_code == 404


def test_settings_stay_readable_while_a_cleanup_holds_the_writer(client: TestClient) -> None:
    """The event loop reads settings; a VACUUM must not freeze the whole API."""
    store = client.app.state.store
    store.set_setting("probe", "value")
    held = threading.Event()
    release = threading.Event()

    def hold_writer() -> None:
        with store._lock:
            held.set()
            release.wait(timeout=10)

    with ThreadPoolExecutor(max_workers=2) as pool:
        holder = pool.submit(hold_writer)
        assert held.wait(timeout=10)
        try:
            reader = pool.submit(store.get_setting, "probe")
            assert reader.result(timeout=2) == "value"
        finally:
            release.set()
        holder.result(timeout=10)


def test_writer_still_reads_its_own_uncommitted_setting(client: TestClient) -> None:
    store = client.app.state.store
    with store._lock:
        store._conn.execute(
            "INSERT OR REPLACE INTO settings (key, value) VALUES ('pending', 'mine')"
        )
        assert store.get_setting("pending") == "mine"
        store._conn.rollback()
    assert store.get_setting("pending") is None


RESPONSE_CLEANUP = "/api/project/compact/responses"


def response_record(
    flow_id: str, timestamp: float, body: bytes, mime: str = "text/plain", *, path: str = "/item",
) -> FlowRecord:
    return FlowRecord(
        id=flow_id, scheme="https", method="GET", host="keep.test", port=443, path=path,
        started_at=timestamp, completed_at=timestamp + 0.5,
        status_code=200, request_headers=[("x-note", "retained-request-header")],
        request_body=b"retained-request-body", request_size=21,
        response_headers=[("content-type", mime), ("x-note", "retained-response-header")],
        response_mime=mime, response_body=body, response_size=len(body),
    )


def preview_responses(client: TestClient, filters: dict) -> dict:
    result = client.post(f"{RESPONSE_CLEANUP}/preview", json=filters)
    assert result.status_code == 200, result.text
    return result.json()


def remove_responses(client: TestClient, filters: dict, preview: dict, *, reclaim: bool = False):
    return client.post(RESPONSE_CLEANUP, json={
        "filters": filters, "token": preview["token"], "flows": preview["flows"], "reclaim": reclaim,
    })


def test_response_cleanup_keeps_history_headers_and_bookmarks(client: TestClient) -> None:
    store = client.app.state.store
    body = b"deleted-response-marker " + Random(42).randbytes(512 * 1024).hex().encode()
    record = response_record("trim", 100, body)
    store.upsert_many([
        record,
        response_record("bookmark", 110, b"bookmarked body"),
        response_record("outside", 200, b"outside body"),
        response_record("small", 120, b"small"),
    ])
    store.patch_annotation("bookmark", {"bookmarked": True})
    assert [row["id"] for row in store.page_summaries(search="deleted-response-marker")["items"]] == ["trim"]

    filters = {"start_at": 100, "end_before": 200, "min_bytes": 10}
    preview = preview_responses(client, filters)
    assert (preview["flows"], preview["reclaimable_body_bytes"]) == (1, len(body))
    result = remove_responses(client, filters, preview, reclaim=True)
    assert result.status_code == 200, result.text
    assert result.json()["removed"] == 1
    assert result.json()["reclaim_error"] is None
    assert result.json()["reclaimed_bytes"] > 0

    detail = client.get("/api/flows/trim").json()
    assert detail["response_body_removed"] is True
    assert detail["response_body_omitted"] is True
    assert detail["response_body_captured_size"] == 0
    assert detail["response_size"] == len(body)
    assert detail["status_code"] == 200
    assert ["x-note", "retained-response-header"] in detail["response_headers"]
    assert store.get_body_bytes("trim", "request") == b"retained-request-body"
    assert store.get_body_bytes("trim", "response") is None
    assert client.get("/api/flows/trim/body/response").status_code == 404
    assert client.get("/api/flows/trim/response-preview").json()["reason"] == "body_removed"
    assert store.page_summaries(search="deleted-response-marker")["items"] == []
    assert len(store.page_summaries(search="retained-response-header")["items"]) == 4
    for kept in ("bookmark", "outside", "small"):
        assert store.get_body_bytes(kept, "response")
    assert remove_responses(client, filters, preview).status_code == 409

    # A queued capture upsert must not put a deleted payload back on disk.
    store.upsert(record)
    assert store.get_body_bytes("trim", "response") is None
    assert store.get("trim").response_body_removed


def test_image_cleanup_counts_shared_bodies_only_when_all_references_are_selected(client: TestClient) -> None:
    store = client.app.state.store
    shared = Random(21).randbytes(2048)
    inline = b"tiny image"
    store.upsert_many([
        response_record("image", 1, shared, "image/png"),
        response_record("fallback", 3, shared, "application/octet-stream", path="/asset.jpg"),
        response_record("json", 1, b"json body", "application/json", path="/api.png"),
        response_record("small", 1, inline, "IMAGE/WEBP; a=b"),
    ])
    filters = {"content": "png-jpg-webp", "end_before": 2}
    preview = preview_responses(client, filters)
    assert (preview["flows"], preview["body_bytes"], preview["reclaimable_body_bytes"]) == (
        2, len(shared) + len(inline), len(inline),
    )
    result = remove_responses(client, filters, preview)
    assert result.status_code == 200, result.text
    assert result.json()["reclaimed_bytes"] == 0
    assert store.get_body_bytes("fallback", "response") == shared
    assert store.get_body_bytes("json", "response") == b"json body"

    filters = {"content": "png-jpg-webp"}
    preview = preview_responses(client, filters)
    assert (preview["flows"], preview["reclaimable_body_bytes"]) == (1, len(shared))
    assert remove_responses(client, filters, preview).status_code == 200
    with store._read_lock:
        assert store._read_conn.execute("SELECT COUNT(*) FROM flow_response_bodies").fetchone()[0] == 0


def test_response_cleanup_revalidates_selection_and_preflights_disk_space(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = client.app.state.store
    store.upsert(response_record("original", 100, b"same size"))
    filters = {"start_at": 100, "end_before": 200}
    assert client.post(f"{RESPONSE_CLEANUP}/preview", json={"start_at": 100, "end_before": 100}).status_code == 422
    stale = preview_responses(client, filters)
    store.upsert(response_record("original", 1, b"same size"))
    store.upsert(response_record("different", 100, b"same size"))
    monkeypatch.setattr(store_module.shutil, "disk_usage", lambda _: SimpleNamespace(free=1))
    assert remove_responses(client, filters, stale).status_code == 409
    preview = preview_responses(client, filters)
    assert preview["vacuum_available_bytes"] == 1
    assert remove_responses(client, filters, preview, reclaim=True).status_code == 507
    assert store.get_body_bytes("different", "response") == b"same size"
    assert remove_responses(client, filters, preview).status_code == 200
    assert store.get_body_bytes("different", "response") is None


def test_search_index_mode_is_available_through_history_and_json_exports(client: TestClient) -> None:
    store = client.app.state.store
    store.upsert(response_record("original", 100, b"only in saved body"))
    operation_id = str(uuid4())
    changed = client.patch("/api/project/search-index", json={
        "index_bodies": False, "operation_id": operation_id,
    })
    assert changed.status_code == 200, changed.text
    assert changed.json() == {"index_bodies": False, "changed": True}
    assert client.get(f"/api/project/compact/progress/{operation_id}").json()["phase"] == "done"
    assert client.get("/api/project/compact").json()["search_index_bodies"] is False
    assert client.get("/api/status").json()["search_index_bodies"] is False
    params = {"search": "only in saved body"}
    assert client.get("/api/flows", params=params).json()["items"] == []
    assert client.get("/api/flows", params={**params, "search_bodies": "true"}).json()["items"][0]["id"] == "original"

    exported = client.get("/api/project/export").json()
    assert exported["search_index_bodies"] is False
    assert exported["flows"][0]["response_body"] == "only in saved body"
    assert client.patch("/api/project/search-index", json={"index_bodies": True}).status_code == 200
    assert client.get("/api/flows", params=params).json()["items"][0]["id"] == "original"
    store.import_project(exported)
    assert not store.search_index_bodies()
    assert store.page_summaries(search=params["search"])["items"] == []
    assert store.get_body_bytes("original", "response") == b"only in saved body"
