from __future__ import annotations

import os
import time
import threading

import sqlite3
import pytest

from app.db import schema
from app.db.schema import SCHEMA_VERSION, _MIGRATIONS, migrate
from app.db.endpoint_index import register_functions as register_endpoint_functions
from app.db.store import FlowRecord, FlowStore, RequestSnapshot
from tests.legacy_project import create_legacy_schema


def make_record(flow_id: str, **kwargs) -> FlowRecord:
    base = dict(
        id=flow_id,
        method="GET",
        host="example.com",
        port=443,
        scheme="https",
        path="/api/items",
        query="page=1",
        request_headers=[("Host", "example.com"), ("Authorization", "Bearer x")],
        request_body=b"",
        started_at=time.time(),
        status_code=200,
        response_headers=[("Content-Type", "application/json")],
        response_body=b'{"ok":true}',
        response_size=11,
    )
    base.update(kwargs)
    return FlowRecord(**base)


def test_migrate_sets_user_version(tmp_path) -> None:
    store = FlowStore(tmp_path / "t.sqlite")
    version = store._conn.execute("PRAGMA user_version").fetchone()[0]
    assert version == SCHEMA_VERSION
    store.close()


@pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits")
def test_store_repairs_private_directory_and_database_permissions(tmp_path) -> None:
    project = tmp_path / "project"
    project.mkdir(mode=0o777)
    project.chmod(0o777)
    path = project / "capture.sqlite"
    path.write_bytes(b"")
    path.chmod(0o666)

    store = FlowStore(path)
    try:
        assert project.stat().st_mode & 0o777 == 0o700
        assert path.stat().st_mode & 0o777 == 0o600
    finally:
        store.close()


def test_migrate_is_idempotent(tmp_path) -> None:
    path = tmp_path / "m.sqlite"
    conn = sqlite3.connect(path)
    assert migrate(conn) == SCHEMA_VERSION
    assert migrate(conn) == SCHEMA_VERSION
    conn.close()


def test_upsert_many_commits_a_batch_and_preserves_input_order() -> None:
    store = FlowStore()
    try:
        numbers = store.upsert_many([
            make_record("first"),
            make_record("second"),
            make_record("first", status_code=201),
        ])

        assert numbers == [1, 2, 1]
        assert store.count() == 2
        assert store.get("first").status_code == 201
        assert store.get("second").request_number == 2
    finally:
        store.close()


def test_upsert_many_rolls_back_the_entire_batch_on_failure() -> None:
    store = FlowStore()
    try:
        with pytest.raises(ValueError, match="request_number"):
            store.upsert_many([
                make_record("would-have-been-first"),
                make_record("invalid", request_number=True),
            ])

        assert store.count() == 0
        assert store.upsert(make_record("after-rollback")) == 1
    finally:
        store.close()


def test_history_backfills_old_projects_and_never_reads_body_pages(tmp_path) -> None:
    path = tmp_path / "v11.sqlite"
    original = sqlite3.connect(path)
    create_legacy_schema(original, 11)
    with original:
        original.execute("INSERT INTO flows(id, path, response_body) VALUES ('large', '/api/items', ?)",
                         (b"x" * (10 * 1024 * 1024),))
    original.close()

    store = FlowStore(path)
    def body_access_forbidden(operation, table, _column, _database, _trigger):
        return sqlite3.SQLITE_DENY if operation == sqlite3.SQLITE_READ and table == "flows" else sqlite3.SQLITE_OK

    store._history_conn.set_authorizer(body_access_forbidden)
    try:
        assert store.page_summaries()["items"][0]["id"] == "large"
        assert store.page_summaries(search="api/items")["items"][0]["id"] == "large"
        assert store.page_summaries(sort_by="response_size")["items"][0]["id"] == "large"
        assert store.page_summaries(scope_predicate=lambda *_: True)["items"][0]["id"] == "large"
    finally:
        store._history_conn.set_authorizer(None)
        store.close()


def test_request_number_migration_never_rewrites_captured_rows(tmp_path) -> None:
    # Rewriting every row would also rewrite its bodies and fire the search
    # triggers; on a multi-gigabyte project that outlasts desktop startup.
    path = tmp_path / "v15.sqlite"
    original = sqlite3.connect(path)
    create_legacy_schema(original, 15)
    with original:
        original.execute("INSERT INTO flows(rowid, id, started_at) VALUES (1, 'a', 1), (3, 'c', 3)")
    original.close()

    conn = sqlite3.connect(path)
    def no_flow_rewrites(operation, table, *_):
        return sqlite3.SQLITE_DENY if operation == sqlite3.SQLITE_UPDATE and table == "flows" else sqlite3.SQLITE_OK
    conn.set_authorizer(no_flow_rewrites)
    assert migrate(conn) == SCHEMA_VERSION
    conn.close()

    store = FlowStore(path)
    assert store.get("a").request_number == 1
    assert store.get("c").request_number == 3
    assert [item["request_number"] for item in store.page_summaries()["items"]] == [3, 1]
    # A late update to an old row keeps its number; new rows continue above.
    store.upsert(make_record("a", started_at=1, status_code=500))
    assert store.get("a").request_number == 1
    assert store.upsert(make_record("d", started_at=4)) == 4
    assert [item["request_number"] for item in store.page_summaries()["items"]] == [4, 3, 1]
    store.close()


def test_history_summary_follows_capture_updates_replacements_and_deletion() -> None:
    store = FlowStore()
    store.upsert(make_record("a", started_at=1, status_code=None, local_source_ip="192.0.2.1"))
    store.upsert(make_record("a", started_at=1, status_code=201))
    page = store.page_summaries()["items"]
    assert [(item["id"], item["status_code"], item["local_source_ip"]) for item in page] == [("a", 201, "192.0.2.1")]
    with store._conn:
        store._conn.execute("UPDATE flows SET rowid=100, method='POST' WHERE id='a'")
    assert store.page_summaries(method="POST")["anchor"] == 100
    assert store._conn.execute("SELECT COUNT(*) FROM flow_history").fetchone()[0] == 1
    store.delete(["a"])
    assert store.page_summaries()["items"] == []
    store.upsert(make_record("b"))
    store.clear()
    assert store.page_summaries()["items"] == []
    store.close()


def test_request_numbers_are_stable_and_never_reused() -> None:
    store = FlowStore()
    first = make_record("a", started_at=1)
    second = make_record("b", started_at=2)
    store.upsert(first)
    store.upsert(second)
    store.upsert(make_record("a", started_at=1, status_code=201))

    assert first.request_number == 1
    assert second.request_number == 2
    assert store.get("a").request_number == 1
    assert [item["request_number"] for item in store.page_summaries()["items"]] == [2, 1]

    store.delete(["b"])
    third = make_record("c", started_at=3)
    store.upsert(third)
    assert third.request_number == 3
    store.clear()
    fourth = make_record("d", started_at=4)
    store.upsert(fourth)
    assert fourth.request_number == 4
    store.close()


def test_migrate_upgrades_a_v1_database(tmp_path) -> None:
    """An existing v1 project file must gain the v2 tables, not be recreated."""
    path = tmp_path / "old.sqlite"
    conn = sqlite3.connect(path)
    for statement in _MIGRATIONS[1]:
        conn.execute(statement)
    conn.execute("INSERT INTO flows (id) VALUES ('legacy')")
    conn.execute("PRAGMA user_version = 1")
    conn.commit()
    conn.close()

    conn = sqlite3.connect(path)
    assert migrate(conn) == SCHEMA_VERSION
    tables = {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    assert {"scope_rules", "settings"} <= tables
    assert conn.execute("SELECT id FROM flows").fetchone()[0] == "legacy"
    default_rules = conn.execute(
        "SELECT kind, host FROM scope_rules ORDER BY id"
    ).fetchall()
    assert default_rules == [
        ("exclude", "*.googleapis.com"),
        ("exclude", "*.google.com"),
        ("exclude", "*.gvt1.com"),
    ]
    assert conn.execute(
        "SELECT value FROM settings WHERE key='scope.restrict_capture'"
    ).fetchone() == ("1",)
    conn.close()


def test_default_scope_migration_preserves_explicit_capture_opt_out(tmp_path) -> None:
    path = tmp_path / "v16.sqlite"
    conn = sqlite3.connect(path)
    create_legacy_schema(conn, 16)
    conn.execute(
        """INSERT INTO scope_rules
           (kind, host, path, protocol, port, match_type, enabled)
           VALUES ('exclude', '*.google.com', '/*', 'any', NULL, 'glob', 0)"""
    )
    conn.execute(
        "INSERT INTO settings(key, value) VALUES ('scope.restrict_capture', '0')"
    )
    conn.commit()

    assert migrate(conn) == SCHEMA_VERSION
    assert conn.execute(
        "SELECT value FROM settings WHERE key='scope.restrict_capture'"
    ).fetchone() == ("0",)
    assert conn.execute(
        "SELECT host, path, enabled FROM scope_rules ORDER BY id"
    ).fetchall() == [
        ("*.googleapis.com", "*", 1),
        ("*.google.com", "/*", 0),
        ("*.gvt1.com", "*", 1),
    ]
    conn.close()


def test_failed_large_migration_rolls_back_its_schema(tmp_path) -> None:
    conn = sqlite3.connect(tmp_path / "broken.sqlite")
    conn.execute("CREATE TABLE flows (id TEXT PRIMARY KEY)")
    conn.execute("PRAGMA user_version = 5")
    conn.commit()
    with pytest.raises(sqlite3.OperationalError):
        migrate(conn)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 5
    assert conn.execute(
        "SELECT name FROM sqlite_master WHERE name = 'flow_totals'"
    ).fetchone() is None
    conn.close()


def test_endpoint_index_follows_replacement_and_delete() -> None:
    store = FlowStore()
    store.upsert(FlowRecord(
        id="a", scheme="https", host="api.test", port=443,
        method="GET", path="/users/1", query="page=1", status_code=200,
        started_at=1,
    ))
    store.upsert(FlowRecord(
        id="b", scheme="https", host="api.test", port=443,
        method="GET", path="/users/2", query="sort=asc", status_code=404,
        started_at=2,
    ))
    group = store.page_endpoints()["items"][0]
    assert group["count"] == 2
    assert group["statuses"] == [200, 404]
    assert group["query_params"] == ["page", "sort"]
    assert group["last_seen"] == 2

    store.upsert(FlowRecord(
        id="b", scheme="https", host="api.test", port=443,
        method="POST", path="/orders/2", query="new=1", status_code=201,
        started_at=3,
    ))
    groups = {group["template"]: group for group in store.page_endpoints()["items"]}
    assert groups["/users/{id}"]["count"] == 1
    assert groups["/users/{id}"]["statuses"] == [200]
    assert groups["/users/{id}"]["query_params"] == ["page"]
    assert groups["/users/{id}"]["last_seen"] == 1
    assert groups["/orders/{id}"]["count"] == 1
    store.delete(["a"])
    assert [group["template"] for group in store.page_endpoints()["items"]] == ["/orders/{id}"]
    store.close()


def test_endpoint_index_backfills_existing_v6_history(tmp_path) -> None:
    path = tmp_path / "v6.sqlite"
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA recursive_triggers=ON")
    for version in range(1, 7):
        for statement in _MIGRATIONS[version]:
            conn.execute(statement)
    conn.execute("PRAGMA user_version=6")
    conn.executemany(
        "INSERT INTO flows(id, type, scheme, host, port, method, path, query,"
        " status_code, started_at) VALUES (?, 'http', 'https', 'api.test',"
        " 443, 'GET', ?, ?, ?, ?)",
        [("old-1", "/users/1", "page=1", 200, 1),
         ("old-2", "/users/2", "sort=asc", 404, 2)],
    )
    conn.commit()
    conn.close()

    store = FlowStore(path)
    group = store.page_endpoints()["items"][0]
    assert group["template"] == "/users/{id}"
    assert group["count"] == 2
    assert group["statuses"] == [200, 404]
    assert group["query_params"] == ["page", "sort"]
    assert store.page_endpoint_flows(
        "https", "api.test", 443, "GET", "/users/{id}", limit=1,
    )["count"] == 2
    store.close()

def test_upsert_and_get_roundtrip() -> None:
    store = FlowStore()
    store.upsert(make_record("a", local_source_ip="192.0.2.12"))
    got = store.get("a")
    assert got is not None
    assert got.method == "GET"
    assert got.host == "example.com"
    assert got.local_source_ip == "192.0.2.12"
    assert got.response_body == b'{"ok":true}'
    assert ("Authorization", "Bearer x") in got.request_headers
    store.close()


def test_upsert_is_idempotent_on_same_id() -> None:
    store = FlowStore()
    store.upsert(make_record("a"))
    store.upsert(make_record("a", status_code=500))
    assert store.count() == 1
    got = store.get("a")
    assert got is not None and got.status_code == 500
    store.close()


def test_request_modification_snapshots_roundtrip() -> None:
    store = FlowStore()
    original = RequestSnapshot(
        method="POST",
        scheme="https",
        host="example.com",
        port=443,
        path="/before",
        http_version="HTTP/1.1",
        headers=[("X-Stage", "original")],
        body=b"before",
    )
    automatic = RequestSnapshot(
        method="POST",
        scheme="https",
        host="example.com",
        port=443,
        path="/auto",
        http_version="HTTP/1.1",
        headers=[("X-Stage", "auto")],
        body=b"automatic",
    )
    store.upsert(
        make_record(
            "modified",
            method="PUT",
            path="/final",
            request_headers=[("X-Stage", "final")],
            request_body=b"final",
            request_original=original,
            request_auto_modified=automatic,
            auto_modified=True,
            modified=True,
        )
    )

    loaded = store.get("modified")
    assert loaded is not None
    assert loaded.summary()["modified"] is True
    variants = loaded.detail()["request_variants"]
    assert variants["original"]["path"] == "/before"
    assert variants["auto_modified"]["body"] == "automatic"
    assert variants["modified"]["path"] == "/final?page=1"
    store.close()


def test_list_filters_and_ordering() -> None:
    store = FlowStore()
    now = time.time()
    store.upsert(make_record("a", host="a.com", started_at=now - 10, method="GET"))
    store.upsert(make_record("b", host="b.com", started_at=now, method="POST"))
    store.upsert(make_record("c", host="b.com", started_at=now - 5, status_code=404))

    assert [r.id for r in store.list()] == ["b", "c", "a"]
    assert [r.id for r in store.list(host="b.com")] == ["b", "c"]
    assert [r.id for r in store.list(method="post")] == ["b"]
    assert [r.id for r in store.list(status_code=404)] == ["c"]
    assert [r.id for r in store.list(search="items")] == ["b", "c", "a"]
    assert [r.id for r in store.list(limit=1, offset=1)] == ["c"]
    store.close()


def test_full_bodies_and_text_search_survive_restart(tmp_path) -> None:
    import gzip

    path = tmp_path / "full.sqlite"
    body = b"a" * (5 * 1024 * 1024) + b"end-of-body-marker"
    store = FlowStore(path)
    store.upsert(make_record(
        "full", path="/other", request_body=body,
        request_headers=[("Content-Type", "text/plain"), ("X-Find", "header-marker")],
        response_body=gzip.compress("압축본문-needle".encode()),
        response_headers=[("Content-Encoding", "gzip"), ("Content-Type", "text/plain; charset=utf-8")],
        comment="comment-marker",
    ))
    assert store.get_body_bytes("full", "request") == body
    for term in ("end-of-body-marker", "header-marker", "압축본문", "comment-marker"):
        assert [item["id"] for item in store.page_summaries(search=term)["items"]] == ["full"]
    store.close()
    reopened = FlowStore(path)
    assert reopened.get_body_bytes("full", "request") == body
    assert reopened.page_summaries(search="end-of-body-marker")["items"][0]["id"] == "full"
    reopened.close()


def test_v7_upgrade_indexes_all_existing_history(tmp_path) -> None:
    path = tmp_path / "v7.sqlite"
    conn = sqlite3.connect(path)
    register_endpoint_functions(conn)
    conn.execute("PRAGMA recursive_triggers=ON")
    for version in range(1, 8):
        for statement in _MIGRATIONS[version]:
            conn.execute(statement)
    conn.execute(
        "INSERT INTO flows(id,host,path,request_headers,response_body) VALUES(?,?,?,?,?)",
        ("old", "old.example", "/other", '[["X-Old", "header-needle"]]', b"body-needle"),
    )
    conn.execute("PRAGMA user_version=7")
    conn.commit()
    conn.close()
    store = FlowStore(path)
    for term in ("old.example", "header-needle", "body-needle"):
        assert store.page_summaries(search=term)["items"][0]["id"] == "old"
    store.close()


def test_search_index_tracks_updates_deletes_and_literal_metacharacters() -> None:
    store = FlowStore()
    store.upsert(make_record("a", path="/other", request_body=b"alpha %_?*[ marker"))
    store.upsert(make_record("binary", path="/other", request_body=b"\x00hidden-needle"))
    assert store.page_summaries(search="%_?*[")["items"][0]["id"] == "a"
    assert store.page_summaries(search="hidden-needle")["items"][0]["id"] == "binary"
    store.upsert(make_record("a", path="/other", request_body=b"beta marker"))
    assert store.page_summaries(search="alpha")["items"] == []
    assert store.page_summaries(search="BETA")["items"][0]["id"] == "a"
    store.delete(["a"])
    assert store.page_summaries(search="beta")["items"] == []
    store.close()


def test_history_search_matches_host_and_path_as_one_url() -> None:
    store = FlowStore()
    try:
        store.upsert(make_record(
            "naver", scheme="http", host="naver.com", port=80,
            path="/test123", query="a=1",
        ))
        store.upsert(make_record(
            "custom-port", host="api.test", port=8443,
            path="/users", query=None,
        ))
        for term in ("naver.com/test123", "http://naver.com/test123",
                     "naver.com/test123?a=1"):
            assert [item["id"] for item in store.page_summaries(search=term)["items"]] == ["naver"]
        assert [item["id"] for item in store.page_summaries(
            search="https://api.test:8443/users"
        )["items"]] == ["custom-port"]
        assert store.page_summaries(search="other.com/test123")["items"] == []
    finally:
        store.close()


def test_url_search_reindexes_existing_history(tmp_path) -> None:
    path = tmp_path / "old-search.sqlite"
    # Simulate the old index, where host and path were separate lines.
    conn = sqlite3.connect(path)
    create_legacy_schema(conn, 18)
    conn.execute("INSERT INTO flows(id, host, path) VALUES ('old', 'naver.com', '/test123')")
    conn.execute("DELETE FROM flow_search")
    conn.execute("INSERT INTO flow_search(rowid, text) VALUES (1, 'naver.com\n/test123')")
    conn.execute("CREATE TABLE lanius_search_reindex_v19(singleton INTEGER PRIMARY KEY, last_rowid INTEGER)")
    conn.execute("INSERT INTO lanius_search_reindex_v19 VALUES (1, 1)")
    conn.commit()
    conn.close()

    upgraded = FlowStore(path)
    try:
        assert [item["id"] for item in upgraded.page_summaries(
            search="naver.com/test123"
        )["items"]] == ["old"]
    finally:
        upgraded.close()


def test_storage_backfill_resumes_after_a_committed_batch(tmp_path, monkeypatch) -> None:
    path = tmp_path / "interrupted-search.sqlite"
    conn = sqlite3.connect(path)
    create_legacy_schema(conn, 20)
    body = b"/* shared stylesheet marker */\n" * 40
    conn.executemany(
        "INSERT INTO flows(id, method, scheme, host, path, status_code, response_mime, response_body)"
        " VALUES (?, 'GET', 'https', 'resume.test', ?, 200, 'text/css', ?)",
        [(f"old-{number}", f"/item/{number}", body) for number in range(1, 6)],
    )
    conn.commit()

    monkeypatch.setattr(schema, "_STORAGE_BACKFILL_BATCH_SIZE", 2)
    backfill_chunk = schema._backfill_storage_chunk

    def stop_after_first_batch(db):
        backfill_chunk(db)
        raise RuntimeError("simulated process stop")

    monkeypatch.setattr(schema, "_backfill_storage_chunk", stop_after_first_batch)
    with pytest.raises(RuntimeError, match="simulated process stop"):
        schema.migrate(conn)

    # Later migrations wait until the backfill has finished.
    assert conn.execute("PRAGMA user_version").fetchone()[0] == schema._STORAGE_BACKFILL_VERSION
    assert conn.execute(
        "SELECT last_rowid FROM lanius_storage_backfill"
    ).fetchone() == (2,)
    assert schema.migration_status(path)["pending"] is True
    assert "https://resume.test/item/1" in conn.execute(
        "SELECT text FROM flow_search WHERE rowid = 1"
    ).fetchone()[0]
    assert conn.execute(
        "SELECT text FROM flow_search WHERE rowid = 3"
    ).fetchone() is None
    conn.close()

    resumed_batches = []

    def record_resumed_batch(db):
        count = backfill_chunk(db)
        resumed_batches.append(count)
        return count

    monkeypatch.setattr(schema, "_backfill_storage_chunk", record_resumed_batch)
    conn = sqlite3.connect(path)
    assert schema.migrate(conn) == SCHEMA_VERSION
    assert resumed_batches == [2, 1, 0]
    assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert conn.execute(
        "SELECT last_rowid FROM lanius_storage_backfill"
    ).fetchone() is None
    assert conn.execute("SELECT body FROM flow_response_bodies").fetchall() == [(body,)]
    conn.close()
    assert schema.migration_status(path)["pending"] is False

    upgraded = FlowStore(path)
    try:
        for number in range(1, 6):
            assert [item["id"] for item in upgraded.page_summaries(
                search=f"resume.test/item/{number}"
            )["items"]] == [f"old-{number}"]
            assert upgraded.get_body_bytes(f"old-{number}", "response") == body
        assert len(upgraded.page_summaries(search="shared stylesheet marker")["items"]) == 5
    finally:
        upgraded.close()


def test_storage_backfill_checkpoints_and_truncates_wal(tmp_path, monkeypatch) -> None:
    path = tmp_path / "bounded-search-wal.sqlite"
    conn = sqlite3.connect(path)
    create_legacy_schema(conn, 20)
    assert conn.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    conn.execute("PRAGMA wal_autocheckpoint=0")
    conn.executemany("INSERT INTO flows(id, path, response_body) VALUES (?, ?, ?)", [
        (f"flow-{number}", f"/old/{number}", f"search-body-{number} ".encode() * 4_000)
        for number in range(12)
    ])
    conn.commit()
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()

    monkeypatch.setattr(schema, "_STORAGE_BACKFILL_BATCH_SIZE", 2)
    assert schema.migrate(conn) == SCHEMA_VERSION
    wal = path.with_name(path.name + "-wal")
    assert not wal.exists() or wal.stat().st_size == 0
    conn.close()


def test_oversized_body_is_stored_without_unbounded_search_indexing() -> None:
    import gzip

    from app.db.search_index import MAX_INDEX_BODY_BYTES, _body_text

    store = FlowStore()
    body = b"oversized-body-marker" + b"x" * MAX_INDEX_BODY_BYTES
    store.upsert(make_record(
        "large", path="/large-response", response_body=body,
        response_headers=[("Content-Type", "text/html; charset=UTF-8")],
    ))

    assert store.get_body_bytes("large", "response") == body
    assert store.page_summaries(search="oversized-body-marker")["items"] == []
    assert store.page_summaries(search="large-response")["items"][0]["id"] == "large"
    assert _body_text(
        gzip.compress(body), [("Content-Encoding", "gzip")]
    ) == ""
    store.close()


def test_history_anchor_remains_stable_while_new_flows_arrive() -> None:
    store = FlowStore()
    for i in range(4):
        store.upsert(make_record(str(i), started_at=float(i)))
    first = store.page_summaries(limit=2)
    assert [item["id"] for item in first["items"]] == ["3", "2"]
    store.upsert(make_record("new", started_at=100))
    store.upsert(make_record("2", started_at=2, response_body=b"updated"))
    second = store.page_summaries(limit=2, offset=2, anchor=first["anchor"])
    assert [item["id"] for item in second["items"]] == ["1", "0"]
    store.close()


def test_history_cursor_does_not_skip_survivors_after_deletion() -> None:
    store = FlowStore()
    for i in range(4):
        store.upsert(make_record(str(i), started_at=float(i)))
    first = store.page_summaries(limit=2)
    store.delete(["3"])
    second = store.page_summaries(
        limit=2, anchor=first["anchor"], cursor=first["next_cursor"]
    )
    assert [item["id"] for item in second["items"]] == ["1", "0"]
    store.close()


def test_common_full_text_search_pages_without_losing_old_matches() -> None:
    store = FlowStore()
    for i in range(420):
        store.upsert(make_record(
            str(i), path="/other", host="common.example", started_at=float(i),
            request_body=b"common-search" if i != 0 else b"rare-old-marker",
        ))
    first = store.page_summaries(search="common-search", limit=200)
    assert len(first["items"]) == 200 and first["has_more"]
    store.delete(["419"])
    second = store.page_summaries(
        search="common-search", limit=200, anchor=first["anchor"],
        cursor=first["next_cursor"],
    )
    assert len(second["items"]) == 200 and second["has_more"]
    assert second["items"][0]["id"] == "219"
    third = store.page_summaries(
        search="common-search", limit=200, anchor=first["anchor"],
        cursor=second["next_cursor"],
    )
    assert len(third["items"]) == 19 and not third["has_more"]
    assert store.page_summaries(search="rare-old-marker")["items"][0]["id"] == "0"
    store.close()


def test_clear_and_count() -> None:
    store = FlowStore()
    store.upsert(make_record("a"))
    store.upsert(make_record("b"))
    assert store.count() == 2
    store.clear()
    assert store.count() == 0
    store.close()


def test_clear_rebuilds_search_index_without_losing_other_project_data(tmp_path) -> None:
    path = tmp_path / "clear.sqlite"
    store = FlowStore(path)
    store.upsert(make_record(
        "large", request_body=b"body-needle" + b"x" * (1024 * 1024),
    ))
    store.set_setting("keep-me", "yes")

    store.clear()

    assert store.count() == 0
    assert store._conn.execute("SELECT count(*) FROM flow_search").fetchone()[0] == 0
    assert store.get_setting("keep-me") == "yes"
    store.upsert(make_record("after", request_body=b"new-search-marker"))
    assert [item["id"] for item in store.page_summaries(search="new-search-marker")["items"]] == ["after"]
    assert store.page_summaries(search="body-needle")["items"] == []
    store.close()

    reopened = FlowStore(path)
    assert [item["id"] for item in reopened.page_summaries(search="new-search-marker")["items"]] == ["after"]
    reopened.close()


def test_failed_clear_restores_history_and_search(tmp_path) -> None:
    store = FlowStore(tmp_path / "clear-failure.sqlite")
    store.upsert(make_record("keep", request_body=b"still-searchable"))

    def deny_recreate(action: int, _arg1: str | None, _arg2: str | None,
                      _db: str | None, _trigger: str | None) -> int:
        return sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_CREATE_VTABLE else sqlite3.SQLITE_OK

    store._conn.set_authorizer(deny_recreate)
    try:
        with pytest.raises(sqlite3.DatabaseError):
            store.clear()
    finally:
        store._conn.set_authorizer(None)

    assert store.count() == 1
    assert store.page_summaries(search="still-searchable")["items"][0]["id"] == "keep"
    store.close()


def test_summary_excludes_bodies_and_headers() -> None:
    summary = make_record("a").summary()
    assert "request_body" not in summary
    assert "response_headers" not in summary
    assert summary["id"] == "a"


def test_detail_decodes_bodies() -> None:
    detail = make_record("a", response_body=b"\xff\xfeabc").detail()
    assert isinstance(detail["response_body"], str)


def test_persistence_across_reopen(tmp_path) -> None:
    path = tmp_path / "p.sqlite"
    store = FlowStore(path)
    store.upsert(make_record("a"))
    store.close()

    reopened = FlowStore(path)
    assert reopened.count() == 1
    assert reopened.get("a") is not None
    reopened.close()


# --- dashboard aggregates ---------------------------------------------------


def _dashboard_fixture() -> FlowStore:
    """A capture with a mix of statuses, hosts, methods and timings."""
    store = FlowStore()
    now = time.time()
    store.upsert(make_record("a", host="a.com", status_code=200, duration_ms=10.0,
                             request_size=100, response_size=200, started_at=now))
    store.upsert(make_record("b", host="a.com", status_code=404, duration_ms=20.0,
                             request_size=100, response_size=50, started_at=now))
    store.upsert(make_record("c", host="a.com", method="POST", status_code=500,
                             duration_ms=300.0, request_size=10, response_size=10,
                             started_at=now))
    store.upsert(make_record("d", host="b.com", status_code=301, duration_ms=5.0,
                             request_size=1, response_size=1, started_at=now))
    return store


def test_dashboard_counts_by_status_group() -> None:
    data = _dashboard_fixture().dashboard()
    assert data["status_groups"] == {"2xx": 1, "3xx": 1, "4xx": 1, "5xx": 1}
    assert data["flows"] == 4
    assert data["hosts"] == 2


def test_dashboard_sums_traffic_and_averages_duration() -> None:
    data = _dashboard_fixture().dashboard()
    assert data["bytes"] == 100 + 200 + 100 + 50 + 10 + 10 + 1 + 1
    assert data["avg_duration_ms"] == round((10.0 + 20.0 + 300.0 + 5.0) / 4, 2)


def test_dashboard_ranks_hosts_by_volume() -> None:
    data = _dashboard_fixture().dashboard()
    top = data["top_hosts"]
    assert [h["host"] for h in top] == ["a.com", "b.com"]
    assert top[0]["flows"] == 3
    # 404 and 500 are failures; the 200 is not.
    assert top[0]["errors"] == 2
    assert top[1]["errors"] == 0


def test_dashboard_reports_methods_by_frequency() -> None:
    data = _dashboard_fixture().dashboard()
    assert data["methods"] == [{"method": "GET", "count": 3},
                               {"method": "POST", "count": 1}]


def test_dashboard_counts_in_flight_flows_separately() -> None:
    """A request with no response yet must not be counted as a success."""
    store = _dashboard_fixture()
    store.upsert(make_record("e", host="c.com", status_code=None,
                             duration_ms=None))
    data = store.dashboard()
    assert data["pending"] == 1
    assert sum(data["status_groups"].values()) == 4, "pending is not a status"
    assert data["flows"] == 5


def test_dashboard_honours_the_top_limit() -> None:
    store = FlowStore()
    for i in range(12):
        store.upsert(make_record(f"h{i}", host=f"h{i}.com"))
    assert len(store.dashboard(top=3)["top_hosts"]) == 3


def test_dashboard_on_an_empty_capture_is_all_zeroes() -> None:
    """The tab renders before any traffic arrives, so this must not blow up."""
    data = FlowStore().dashboard()
    assert data["flows"] == 0
    assert data["avg_duration_ms"] is None
    assert data["status_groups"] == {}
    assert data["top_hosts"] == []
    assert data["span_seconds"] == 0.0


def test_dashboard_reports_project_disk_usage(tmp_path) -> None:
    store = FlowStore(tmp_path / "project.sqlite")
    try:
        data = store.dashboard()
        assert data["project_bytes"] >= (tmp_path / "project.sqlite").stat().st_size
        assert data["project_bytes"] > 0
    finally:
        store.close()


def test_dashboard_counts_recent_flows_within_the_window() -> None:
    store = FlowStore()
    now = time.time()
    store.upsert(make_record("old", started_at=now - 1000))
    store.upsert(make_record("new", started_at=now))
    data = store.dashboard(recent_window=60.0)
    assert data["recent_flows"] == 1, "the 1000s-old flow is outside the window"
    assert data["span_seconds"] > 900


def test_materialized_counts_follow_replacements_updates_and_deletes(tmp_path) -> None:
    store = FlowStore(tmp_path / "metrics.sqlite")
    store.upsert(make_record("a", host="a.test", path="/one", status_code=None,
                             response_size=0, duration_ms=None))
    assert store.dashboard()["pending"] == 1
    store.upsert(make_record("a", host="b.test", path="/two", status_code=404,
                             response_size=10, duration_ms=20.0))
    assert store.count() == 1
    assert [(s["host"], s["flows"], s["paths"]) for s in store.distinct_sites()] == [
        ("b.test", 1, 1)
    ]
    assert store.dashboard()["status_groups"] == {"4xx": 1}
    assert store.dashboard()["pending"] == 0
    store._conn.execute("UPDATE flows SET status_code = 500 WHERE id = 'a'")
    store._conn.commit()
    assert store.dashboard()["status_groups"] == {"5xx": 1}
    assert store.delete(["a"]) == 1
    assert store.count() == 0
    assert store.distinct_sites() == []
    assert store.dashboard()["status_groups"] == {}
    store.close()


def test_site_pages_are_bounded_and_prefix_counts_are_exact() -> None:
    store = FlowStore()
    for index, path in enumerate(("/api/x", "/api/x", "/api/y", "/api_%/z", "/API/z")):
        store.upsert(make_record(str(index), host="a.test", path=path))
    first = store.page_paths_for_site("https", "a.test", 443, limit=2)
    second = store.page_paths_for_site("https", "a.test", 443, limit=2, offset=2)
    third = store.page_paths_for_site("https", "a.test", 443, limit=2, offset=4)
    assert first["count"] == second["count"] == 5
    assert len(first["items"]) == len(second["items"]) == 2
    assert {row["id"] for row in first["items"] + second["items"] + third["items"]} == {
        "0", "1", "2", "3", "4"
    }
    assert store.page_paths_for_site(
        "https", "a.test", 443, path_prefix="/api"
    )["count"] == 3
    assert store.page_paths_for_site(
        "https", "a.test", 443, path_prefix="/api_%"
    )["count"] == 1
    store.close()


def test_file_reader_does_not_hold_capture_write_lock(tmp_path) -> None:
    store = FlowStore(tmp_path / "separate.sqlite")
    store.upsert(make_record("first"))
    entered = threading.Event()
    release = threading.Event()
    written = threading.Event()

    def pause(value: str) -> str:
        entered.set()
        release.wait(timeout=3)
        return value

    store._read_conn.create_function("pause", 1, pause)

    def read() -> None:
        with store._read_lock:
            store._read_conn.execute("SELECT pause(id) FROM flows LIMIT 1").fetchone()

    def write() -> None:
        store.upsert(make_record("second"))
        written.set()

    reader = threading.Thread(target=read)
    writer = threading.Thread(target=write)
    reader.start()
    assert entered.wait(timeout=2)
    try:
        writer.start()
        assert written.wait(timeout=2), "a read query stalled capture writes"
    finally:
        release.set()
        reader.join(timeout=3)
        writer.join(timeout=3)
        store.close()
