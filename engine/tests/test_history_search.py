"""History optimizations must preserve exact matching, order and pagination."""

from __future__ import annotations

import gzip
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.db import store as store_module
from app.db.store import FlowRecord, FlowStore, HistoryQueryCancelled, RequestSnapshot


SORTS = {
    "request_number": "COALESCE(request_number, flows.rowid)",
    "started_at": "started_at", "method": "method", "host": "host",
    "url": "path || COALESCE('?' || query, '')", "status_code": "status_code",
    "modified": "modified", "response_size": "response_size", "duration_ms": "duration_ms",
}


@pytest.fixture(scope="module", params=[":memory:", "file"])
def history(request, tmp_path_factory):
    path = ":memory:" if request.param == ":memory:" else tmp_path_factory.mktemp("history") / "history.sqlite"
    store = FlowStore(path)
    store.upsert_many([
        FlowRecord(
            id=str(i), scheme="https", port=443, host=f"host{i % 3}.test",
            path=f"/items/{i}", query=f"n={i % 7}" if i % 2 else None,
            method="GET" if i % 2 else "POST", status_code=200 if i % 5 else 404,
            started_at=float(i // 3) if i % 19 else None,
            modified=bool(i % 2), response_size=i % 10,
            duration_ms=float(i % 8) if i % 4 else None,
            response_body=("COMMON xx [*] Straße" + (" oldest" if i == 0 else "")).encode(),
        )
        for i in range(1430)
    ])
    yield store
    store.close()


@pytest.mark.parametrize("sort_by", SORTS)
@pytest.mark.parametrize("descending", [True, False])
@pytest.mark.parametrize("scoped", [True, False])
@pytest.mark.parametrize("term", ["COMMON", "oldest", "xx", "zz", "[*]", "SS"])
def test_search_matches_literal_scan_in_every_order(history, sort_by, descending, scoped, term):
    # Independent full scan: no trigram query or bounded probe, including ties,
    # NULL timestamps, case folding, literal metacharacters and old matches.
    direction = "DESC" if descending else "ASC"
    scope = " AND host = 'host1.test'" if scoped else ""
    with history._read_lock:
        expected = [row[0] for row in history._read_conn.execute(
            "SELECT flows.id FROM flow_history AS flows"
            " JOIN flow_search AS text ON text.rowid = flows.rowid"
            f" WHERE instr(text.text, ?) > 0{scope}"
            f" ORDER BY {SORTS[sort_by]} {direction}, flows.rowid {direction}",
            (term.casefold(),),
        )]
    kwargs = dict(search=term, sort_by=sort_by, sort_desc=descending,
                  scope_predicate=(lambda _scheme, host, _port, _path: host == "host1.test") if scoped else None)
    first = history.page_summaries(limit=7, **kwargs)
    assert [row["id"] for row in first["items"]] == expected[:7]
    assert first["has_more"] == (len(expected) > 7)
    if sort_by == "started_at" and descending and first["next_cursor"]:
        second = history.page_summaries(limit=7, cursor=first["next_cursor"], anchor=first["anchor"], **kwargs)
    else:
        second = history.page_summaries(limit=7, offset=7, anchor=first["anchor"], **kwargs)
        if sort_by != "started_at" or not descending:
            assert first["next_cursor"] is None
    assert [row["id"] for row in second["items"]] == expected[7:14]
    assert second["has_more"] == (len(expected) > 14)
    # An offset beyond the probe budget exercises the full-index fallback.
    deep = history.page_summaries(limit=7, offset=1001, **kwargs)
    assert [row["id"] for row in deep["items"]] == expected[1001:1008]
    assert deep["has_more"] == (len(expected) > 1008)


def test_scope_function_is_replaced_and_removed_between_queries(history):
    first = history.page_summaries(search="common", limit=7, scope_predicate=lambda *_: False)
    second = history.page_summaries(search="common", limit=7, scope_predicate=lambda *_: True)
    third = history.page_summaries(search="common", limit=7)
    assert first["items"] == []
    assert second == third


def test_rare_search_does_not_check_scope_for_unrelated_history(history):
    visited = []

    def in_scope(_scheme, host, _port, path):
        visited.append(path)
        return True

    page = history.page_summaries(search="oldest", scope_predicate=in_scope)
    assert [row["id"] for row in page["items"]] == ["0"]
    assert visited == ["/items/0"]


def test_search_probe_respects_filters_and_annotations(tmp_path):
    store = FlowStore(tmp_path / "filtered.sqlite")
    try:
        store.upsert_many([
            FlowRecord(id=str(i), started_at=float(i), method="GET" if i % 2 else "POST",
                       path="/test.json", status_code=200, response_body=b"common")
            for i in range(420)
        ])
        for i in range(0, 420, 3):
            store.patch_annotation(str(i), {"bookmarked": True, "annotation_color": "blue"})
        expected = [str(i) for i in reversed(range(420)) if i % 2 and i % 3 == 0]
        page = store.page_summaries(search="common", methods=["GET"], status_classes=[2],
                                    extensions=["json"], bookmarked_only=True, annotation_color="blue", limit=7)
        assert [row["id"] for row in page["items"]] == expected[:7]
        assert page["has_more"]
        assert all(row["bookmarked"] and row["annotation_color"] == "blue" for row in page["items"])
    finally:
        store.close()


def test_metadata_index_preserves_header_search_and_can_scan_stored_bodies(tmp_path):
    path = tmp_path / "metadata.sqlite"
    store = FlowStore(path)
    compressed = gzip.compress("Body-only STRAẞE [*]".encode(), mtime=0)
    try:
        for flow_id, host, timestamp in (("first", "keep.test", 1), ("second", "keep.test", 2), ("out", "other.test", 3)):
            store.upsert(FlowRecord(
                id=flow_id, scheme="https", method="POST", host=host, port=443, path="/test",
                started_at=timestamp, status_code=200, response_body=compressed,
                response_headers=[("Content-Type", "text/plain"), ("Content-Encoding", "gzip"),
                                  ("X-Capture", "indexed-response-header")],
                request_body=b"request-body-marker",
                request_original=RequestSnapshot(
                    method="POST", scheme="https", host=host, port=443, path="/older", http_version="HTTP/1.1",
                    headers=[("X-Original", "indexed-original-header")], body=b"original-body-marker",
                ),
            ))
        assert store.search_index_bodies()
        assert len(store.page_summaries(search="body-only")["items"]) == 3

        assert store.set_search_index_bodies(False)
        assert not store.set_search_index_bodies(False)
        for term in ("body-only", "request-body-marker", "original-body-marker"):
            assert store.page_summaries(search=term)["items"] == []
            assert len(store.page_summaries(search=term, search_bodies=True)["items"]) == 3
        for term in ("https://keep.test/test", "indexed-response-header", "indexed-original-header"):
            assert store.page_summaries(search=term)["items"]
        assert store.get_body_bytes("first", "response") == compressed
        scoped = dict(search="strasse [*]", search_bodies=True, methods=["POST"], limit=1,
                      scope_predicate=lambda _scheme, host, _port, _path: host == "keep.test")
        page = store.page_summaries(**scoped)
        assert [row["id"] for row in page["items"]] == ["second"]
        assert page["has_more"]
        following = store.page_summaries(**scoped, anchor=page["anchor"], cursor=page["next_cursor"])
        assert [row["id"] for row in following["items"]] == ["first"]
        assert not following["has_more"]
    finally:
        store.close()

    store = FlowStore(path)
    try:
        assert not store.search_index_bodies()
        store.clear()
        record = FlowRecord(id="new", path="/known", response_body=b"new body marker")
        store.upsert(record)
        assert store.page_summaries(search="known")["items"][0]["id"] == "new"
        assert store.page_summaries(search="new body marker")["items"] == []
        record.response_body = b"updated body marker"
        store.upsert(record)
        assert store.page_summaries(search="updated body marker")["items"] == []
        assert store.page_summaries(search="updated body marker", search_bodies=True)["items"][0]["id"] == "new"
        assert store.set_search_index_bodies(True)
        assert store.page_summaries(search="updated body marker")["items"][0]["id"] == "new"
    finally:
        store.close()


def test_failed_index_rebuild_rolls_back_the_setting_index_and_triggers(tmp_path, monkeypatch):
    store = FlowStore(tmp_path / "failed.sqlite")
    try:
        store.upsert(FlowRecord(id="original", response_body=b"indexed unique word"))
        monkeypatch.setattr(store_module, "search_expression", lambda *_args, **_kwargs: "missing_function()")
        with pytest.raises(sqlite3.OperationalError, match="missing_function"):
            store.set_search_index_bodies(False)
        assert store.search_index_bodies()
        assert store.page_summaries(search="indexed unique word")["items"][0]["id"] == "original"
        store.upsert(FlowRecord(id="next", response_body=b"using the restored triggers"))
        assert store.page_summaries(search="restored triggers")["items"][0]["id"] == "next"
    finally:
        store.close()


def test_blocked_history_search_does_not_block_details_settings_or_capture(tmp_path):
    store = FlowStore(tmp_path / "concurrent.sqlite")
    store.upsert(FlowRecord(id="first", response_body=b"body"))
    store.set_setting("test", "value")
    entered, release = threading.Event(), threading.Event()

    def pause(*_args):
        entered.set()
        assert release.wait(timeout=5)
        return True

    def other_work():
        assert store.get_preview("first", body_limit=4)[0].response_body == b"body"
        assert store.get_setting("test") == "value"
        assert store.count() == 1
        store.upsert(FlowRecord(id="second"))

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            searching = pool.submit(store.page_summaries, scope_predicate=pause)
            try:
                assert entered.wait(timeout=2)
                pool.submit(other_work).result(timeout=2)
            finally:
                release.set()
            searching.result(timeout=2)
        assert store.count() == 2
    finally:
        release.set()
        store.close()


def test_history_reader_sees_external_writes_clear_and_restore(tmp_path):
    path = tmp_path / "live.sqlite"
    store = FlowStore(path)
    peer = FlowStore(path)
    source = FlowStore(tmp_path / "source.sqlite")
    try:
        assert store.page_summaries(search="needle")["items"] == []
        peer.upsert(FlowRecord(id="external", response_body=b"needle"))
        assert store.page_summaries(search="needle")["items"][0]["id"] == "external"
        peer.patch_annotation("external", {"bookmarked": True, "annotation_color": "blue"})
        assert store.page_summaries(search="needle", bookmarked_only=True)["items"][0]["bookmarked"]
        peer.clear()
        assert store.page_summaries(search="needle")["items"] == []
        source.upsert(FlowRecord(id="restored", response_body=b"needle"))
        store.restore_database(source.path)
        assert store.page_summaries(search="needle")["items"][0]["id"] == "restored"
    finally:
        source.close()
        peer.close()
        store.close()


def test_cancelled_search_leaves_queue_without_waiting_for_active_reader(tmp_path):
    store = FlowStore(tmp_path / "cancel-queued.sqlite")
    store.upsert(FlowRecord(id="first"))
    entered, release, cancelled = threading.Event(), threading.Event(), threading.Event()

    def pause(*_args):
        entered.set()
        assert release.wait(timeout=5)
        return True

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            active = pool.submit(store.page_summaries, scope_predicate=pause)
            try:
                assert entered.wait(timeout=2)
                queued = pool.submit(store.page_summaries, cancel_event=cancelled)
                cancelled.set()
                with pytest.raises(HistoryQueryCancelled):
                    queued.result(timeout=1)
            finally:
                release.set()
            assert active.result(timeout=2)["items"][0]["id"] == "first"
        assert store.page_summaries()["items"][0]["id"] == "first"
    finally:
        release.set()
        store.close()


def test_cancellation_interrupts_sql_and_cleans_up_reader(history):
    cancelled = threading.Event()
    visited = 0

    def cancel_during_scan(*_args):
        nonlocal visited
        visited += 1
        cancelled.set()
        return False

    with pytest.raises(HistoryQueryCancelled):
        history.page_summaries(scope_predicate=cancel_during_scan, cancel_event=cancelled)
    assert 0 < visited < 1430
    assert len(history.page_summaries(limit=7)["items"]) == 7


def test_already_cancelled_search_does_not_execute_sql(history):
    cancelled = threading.Event()
    cancelled.set()
    with pytest.raises(HistoryQueryCancelled):
        history.page_summaries(search="common", cancel_event=cancelled)
    assert history.page_summaries(search="common", limit=7)["has_more"]


@pytest.mark.parametrize("term,expected", [("oldest", ["0"]), ("absent-needle", [])])
def test_rare_search_skips_body_probe_in_default_order(history, term, expected):
    statements = []
    history._history_conn.set_trace_callback(statements.append)
    try:
        page = history.page_summaries(search=term, limit=7)
    finally:
        history._history_conn.set_trace_callback(None)
    assert [item["id"] for item in page["items"]] == expected
    assert any("flow_search MATCH" in sql for sql in statements)
    assert not any("WITH recent" in sql for sql in statements)


def test_short_search_stops_reading_text_when_page_is_full(tmp_path):
    store = FlowStore(tmp_path / "short-search.sqlite")
    try:
        store.upsert_many([
            FlowRecord(id=str(i), started_at=float(i), response_body=b"qq" if i % 3 == 0 else b"body")
            for i in range(2000)
        ])
        visited = 0

        def counted_instr(text, needle):
            nonlocal visited
            visited += 1
            return text.find(needle) + 1

        store._history_conn.create_function("instr", 2, counted_instr)
        page = store.page_summaries(search="qq", limit=7)
        assert [item["id"] for item in page["items"]] == [str(i) for i in range(1998, 1977, -3)]
        assert page["has_more"]
        # Eight hits (including has_more) are within the newest 24 rows.
        assert 0 < visited <= 24
    finally:
        store.close()


def test_hash_search_matches_request_number(tmp_path):
    store = FlowStore(tmp_path / "numbers.sqlite")
    try:
        store.upsert_many([
            FlowRecord(id=str(i), started_at=float(i), path=f"/n/{i}", response_body=b"#12")
            for i in range(30)
        ])
        number = store.page_summaries(limit=50)["items"][3]["request_number"]
        for term in (f"#{number}", f" # {number} "):
            page = store.page_summaries(search=term, limit=50)
            assert [row["request_number"] for row in page["items"]] == [number]
            assert [r.request_number for r in store.list(search=term)] == [number]
        # Other filters still apply, and an unknown number matches nothing.
        assert store.page_summaries(search=f"#{number}", methods=["POST"])["items"] == []
        assert store.page_summaries(search="#99999")["items"] == []
        # Every body contains "#12", but that term is a number search.
        assert len(store.page_summaries(search="#12", sort_by="host", limit=50)["items"]) == 1
        assert len(store.page_summaries(search="#12 ", limit=50)["items"]) == 1
        assert len(store.page_summaries(search="#1", limit=50)["items"]) == 1
        # Anything else stays a text search.
        assert len(store.page_summaries(search="12", limit=50)["items"]) > 1
    finally:
        store.close()
