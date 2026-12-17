from __future__ import annotations

import hashlib
import sqlite3
from contextlib import closing

import pytest

from app.db.database_import import prepare_database
from app.db.schema import SCHEMA_VERSION
from app.db.store import FlowRecord, FlowStore
from app.lockdown import PROJECT_SETTING
from app.tls_trust import TRUSTED_CA_SETTING
from tests.legacy_project import create_legacy_schema


def make_backup(path):
    store = FlowStore(path)
    store.upsert(FlowRecord(
        id="raw", method="GET", host="imported.test", scheme="https", port=443,
        path="/raw", request_body=b"\xff\x00request", response_body=b"\xfe\x00response",
        started_at=1, status_code=200,
    ))
    store.set_workspace("decoder", [{"id": "d", "input": "saved payload"}])
    store.payload_sets.save(name="saved list", payloads=["one", "two"])
    store.patch_annotation("raw", {"bookmarked": True, "annotation_color": "blue"})
    store.append_websocket_message({
        "id": "ws", "connection_id": "c", "host": "imported.test", "path": "/ws",
        "from_client": True, "is_text": False, "timestamp": 1,
        "injected": False, "dropped": False, "paused": True,
    }, b"\xff\x01frame")
    return store


def test_restore_keeps_raw_bodies_websockets_tabs_marks_and_payload_store_handles(tmp_path):
    path = tmp_path / "backup.sqlite"
    source = make_backup(path)
    css = b".box { display: grid; }\n" * 80
    source.upsert_many([
        FlowRecord(id=asset, method="GET", status_code=200, path=f"/{asset}.css", response_body=css)
        for asset in ("asset-1", "asset-2")
    ])
    source.close()
    before = hashlib.sha256(path.read_bytes()).digest()
    prepared = prepare_database(path)
    current = FlowStore(tmp_path / "current.sqlite")
    current.upsert(FlowRecord(id="old"))
    payloads = current.payload_sets
    try:
        current.restore_database(prepared.path)
        assert current.get("old") is None
        assert current.get_body_bytes("raw", "request") == b"\xff\x00request"
        assert current.get_body_bytes("raw", "response") == b"\xfe\x00response"
        assert current.get_body_bytes("asset-1", "response") == css
        assert current.get_body_bytes("asset-2", "response") == css
        assert {row["id"] for row in current.page_summaries(search="display: grid")["items"]} == {"asset-1", "asset-2"}
        assert current.get_websocket_message_bytes("ws") == b"\xff\x01frame"
        message = current.page_websocket_messages()["items"][0]
        assert message["paused"] is False and message["dropped"] is True
        assert current.get_workspace("decoder") == [{"id": "d", "input": "saved payload"}]
        assert current.get_annotation("raw")["annotation_color"] == "blue"
        assert payloads.list()[0].name == "saved list"
        assert current.page_summaries()["items"][0]["id"] == "raw"
        # New writes still use the registered SQLite functions and triggers.
        current.upsert(FlowRecord(id="new", started_at=2, method="POST"))
        assert current.page_summaries()["items"][0]["id"] == "new"
        assert hashlib.sha256(path.read_bytes()).digest() == before
    finally:
        current.close()
        prepared.cleanup()


@pytest.mark.parametrize("version", [11, 12])
def test_older_backup_is_upgraded_on_a_copy(tmp_path, version):
    path = tmp_path / "v11.sqlite"
    with closing(sqlite3.connect(path)) as source, source:
        create_legacy_schema(source, version)
        source.execute("INSERT INTO flows(id, path) VALUES ('raw', '/raw')")
    prepared = prepare_database(path)
    try:
        # sqlite3's context manager ends a transaction but does not close
        # the connection. Windows requires that handle closed before cleanup.
        with closing(sqlite3.connect(prepared.path)) as conn:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
            assert conn.execute("SELECT id FROM flow_history").fetchone()[0] == "raw"
        with closing(sqlite3.connect(path)) as conn:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == version
    finally:
        prepared.cleanup()


def test_sqlite_backup_carries_search_index_mode_and_original_bodies(tmp_path):
    path = tmp_path / "metadata-search.sqlite"
    with closing(FlowStore(path)) as source:
        source.upsert(FlowRecord(id="stored", response_body=b"only in this body"))
        source.set_search_index_bodies(False)
    prepared = prepare_database(path)
    try:
        with closing(FlowStore(tmp_path / "restored.sqlite")) as target:
            target.restore_database(prepared.path)
            assert not target.search_index_bodies()
            assert target.page_summaries(search="only in this body")["items"] == []
            assert target.page_summaries(search="only in this body", search_bodies=True)["items"][0]["id"] == "stored"
    finally:
        prepared.cleanup()


def test_v18_import_reindexes_signed_rowids_across_batches(tmp_path, monkeypatch):
    from app.db import schema

    path = tmp_path / "signed-rowids.sqlite"
    rowids = [-(2**63), -1, 0, 2**63 - 1]
    with closing(sqlite3.connect(path)) as source, source:
        create_legacy_schema(source, 18)
        source.executemany(
            "INSERT INTO flows(rowid, id, scheme, host, path) VALUES (?, ?, 'https', 'old.test', '/path')",
            [(rowid, str(rowid)) for rowid in rowids],
        )
        source.execute("UPDATE flow_search SET text = 'old.test' || char(10) || '/path'")

    monkeypatch.setattr(schema, "_STORAGE_BACKFILL_BATCH_SIZE", 1)
    prepared = prepare_database(path)
    try:
        with closing(sqlite3.connect(prepared.path)) as conn:
            hits = conn.execute(
                "SELECT rowid FROM flow_search WHERE text GLOB '*https://old.test/path*' ORDER BY rowid"
            )
            assert [rowid for (rowid,) in hits] == rowids
    finally:
        prepared.cleanup()


@pytest.mark.parametrize("version", [0, SCHEMA_VERSION + 1])
def test_rejects_unrelated_or_future_databases(tmp_path, version):
    path = tmp_path / "other.sqlite"
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("CREATE TABLE unrelated(value TEXT)")
        conn.execute(f"PRAGMA user_version={version}")
    with pytest.raises(ValueError, match="not a supported Lanius"):
        prepare_database(path)


def test_rejects_modified_core_triggers_before_restoration(tmp_path):
    path = tmp_path / "modified.sqlite"
    source = make_backup(path)
    with source._conn:
        source._conn.execute("CREATE TRIGGER unexpected AFTER INSERT ON settings BEGIN DELETE FROM flows; END")
    source.close()
    with pytest.raises(ValueError, match="unsupported SQLite schema object"):
        prepare_database(path)


def test_rejects_legacy_backup_with_colliding_fuzzer_table(tmp_path):
    path = tmp_path / "colliding.sqlite"
    with closing(sqlite3.connect(path)) as source, source:
        create_legacy_schema(source, 13)
        source.execute("CREATE TABLE fuzzer_runs (id TEXT PRIMARY KEY, started_at REAL)")

    with pytest.raises(ValueError, match="not a recognized Lanius SQLite schema: fuzzer_runs"):
        prepare_database(path)


@pytest.mark.parametrize("trusted_ca", [None, "current approved CA"])
def test_restore_preserves_current_trust_and_enabled_lockdown(tmp_path, trusted_ca):
    path = tmp_path / "backup.sqlite"
    source = make_backup(path)
    source.set_setting(TRUSTED_CA_SETTING, "unapproved imported CA")
    source.set_setting(PROJECT_SETTING, "0")
    source.close()
    prepared = prepare_database(path)
    current = FlowStore(tmp_path / "current.sqlite")
    current.set_setting(PROJECT_SETTING, "1")
    if trusted_ca is not None:
        current.set_setting(TRUSTED_CA_SETTING, trusted_ca)
    try:
        current.restore_database(prepared.path, preserve_settings=(TRUSTED_CA_SETTING,), keep_enabled=(PROJECT_SETTING,))
        assert current.get_setting(TRUSTED_CA_SETTING) == trusted_ca
        assert current.get_setting(PROJECT_SETTING) == "1"
    finally:
        current.close()
        prepared.cleanup()


@pytest.mark.parametrize("mutation", [
    "CREATE UNIQUE INDEX extra ON flows(host)",
    "UPDATE flows SET response_body=NULL, response_body_id=999 WHERE id='raw'",
    "UPDATE scope_rules SET match_type='regex', host='['",
    """INSERT INTO fuzzer_runs
       (id,mode,url,template,total,status,started_at,payload_sets,concurrency,delay)
       VALUES ('invalid','sniper','/', '',0,'completed',1,'[]',0,0)""",
])
def test_rejects_a_backup_that_would_break_capture_or_startup(tmp_path, mutation):
    path = tmp_path / "invalid.sqlite"
    source = make_backup(path)
    with source._conn:
        source._conn.execute(mutation)
    source.close()
    with pytest.raises(ValueError):
        prepare_database(path)
