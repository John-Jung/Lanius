"""SQLite schema and migrations for Lanius."""

from __future__ import annotations

import contextlib
import sqlite3
import time
from pathlib import Path
from typing import Any, Iterator

from .. import startup_progress
from .metrics import MIGRATION as METRICS_MIGRATION
from .endpoint_index import MIGRATION as ENDPOINT_MIGRATION, register_functions
from .response_bodies import (
    MIGRATION as RESPONSE_BODY_MIGRATION,
    MIN_SHARED_BODY_BYTES,
    is_static_response,
    share_response_body,
)
from .search_index import (
    CREATE_SEARCH,
    DROP_SEARCH,
    SEARCH_MODE_MIGRATION,
    MIGRATION as SEARCH_MIGRATION,
    REINDEX_RANGE_SQL,
    load_headers,
    register_functions as register_search_functions,
)
from .history_index import (
    MEDIA_MIGRATION,
    MIGRATION as HISTORY_MIGRATION,
    REQUEST_NUMBER_MIGRATION,
)

SCHEMA_VERSION = 24

# The index can span gigabytes. Persist a cursor so a stopped startup resumes
# after its last committed range, with a bounded amount of WAL per range.
_STORAGE_BACKFILL_VERSION = 21
_STORAGE_BACKFILL_BATCH_SIZE = 32
_STORAGE_BACKFILL_STATE = "lanius_storage_backfill"
_MIGRATION_HEARTBEAT_SECONDS = 5.0
_MIGRATION_PROGRESS_OPCODES = 10_000

_MIGRATIONS: dict[int, tuple[str, ...]] = {
    1: (
        """
        CREATE TABLE IF NOT EXISTS flows (
            id                  TEXT PRIMARY KEY,
            type                TEXT NOT NULL DEFAULT 'http',
            client_addr         TEXT,
            server_addr         TEXT,
            scheme              TEXT,
            method              TEXT,
            host                TEXT,
            port                INTEGER,
            path                TEXT,
            query               TEXT,
            http_version        TEXT,
            request_headers     TEXT,
            request_body        BLOB,
            request_size        INTEGER DEFAULT 0,
            started_at          REAL,
            status_code         INTEGER,
            reason              TEXT,
            response_headers    TEXT,
            response_body       BLOB,
            response_size       INTEGER DEFAULT 0,
            response_mime       TEXT,
            completed_at        REAL,
            duration_ms         REAL,
            error               TEXT,
            source              TEXT NOT NULL DEFAULT 'proxy',
            comment             TEXT
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_flows_started_at ON flows(started_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_flows_host ON flows(host)",
        "CREATE INDEX IF NOT EXISTS idx_flows_status ON flows(status_code)",
        """
        CREATE TABLE IF NOT EXISTS events (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            ts          REAL NOT NULL,
            level       TEXT NOT NULL DEFAULT 'info',
            message     TEXT NOT NULL
        )
        """,
    ),
    2: (
        """
        CREATE TABLE IF NOT EXISTS scope_rules (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            kind        TEXT NOT NULL DEFAULT 'include',
            host        TEXT NOT NULL DEFAULT '*',
            path        TEXT NOT NULL DEFAULT '*',
            protocol    TEXT NOT NULL DEFAULT 'any',
            port        INTEGER,
            match_type  TEXT NOT NULL DEFAULT 'glob',
            enabled     INTEGER NOT NULL DEFAULT 1
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS settings (
            key         TEXT PRIMARY KEY,
            value       TEXT NOT NULL
        )
        """,
    ),
    3: (
        # Workspace state: Replay tabs, Decoder tabs, Fuzzer configs.
        # These lived only in the browser, so closing Lanius threw away
        # every request you had been working on.
        """
        CREATE TABLE IF NOT EXISTS workspace (
            key         TEXT PRIMARY KEY,
            value       TEXT NOT NULL,
            updated_at  REAL NOT NULL
        )
        """,
    ),
    4: (
        # Named payload lists for Fuzzer, so a wordlist is pasted once
        # rather than every time a fuzz run is set up.
        """
        CREATE TABLE IF NOT EXISTS payload_sets (
            id          TEXT PRIMARY KEY,
            name        TEXT NOT NULL UNIQUE,
            payloads    TEXT NOT NULL,
            source      TEXT,
            created_at  REAL NOT NULL,
            updated_at  REAL NOT NULL
        )
        """,
        # Listed by name in a picker, so that is what the index is for.
        "CREATE INDEX IF NOT EXISTS idx_payload_sets_name ON payload_sets(name)",
    ),
    5: (
        # The request at three points in its lifecycle: as received, after
        # automatic Match & Replace, and the final request in the normal flow
        # columns. Snapshots are only stored when something changed.
        "ALTER TABLE flows ADD COLUMN request_original TEXT",
        "ALTER TABLE flows ADD COLUMN request_auto_modified TEXT",
        "ALTER TABLE flows ADD COLUMN auto_modified INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE flows ADD COLUMN modified INTEGER NOT NULL DEFAULT 0",
    ),
    6: METRICS_MIGRATION,
    7: ENDPOINT_MIGRATION,
    8: SEARCH_MIGRATION + (
        """CREATE TABLE websocket_messages (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            id TEXT NOT NULL UNIQUE,
            connection_id TEXT NOT NULL,
            host TEXT NOT NULL,
            path TEXT NOT NULL,
            from_client INTEGER NOT NULL,
            is_text INTEGER NOT NULL,
            timestamp REAL NOT NULL,
            content BLOB NOT NULL,
            injected INTEGER NOT NULL,
            dropped INTEGER NOT NULL,
            paused INTEGER NOT NULL
        )""",
        "CREATE INDEX idx_websocket_messages_connection ON websocket_messages(connection_id, seq DESC)",
        "CREATE INDEX idx_websocket_messages_paused ON websocket_messages(paused) WHERE paused = 1",
    ),
    9: (
        """
        CREATE TABLE IF NOT EXISTS issues (
            id              TEXT PRIMARY KEY,
            fingerprint     TEXT NOT NULL UNIQUE,
            plugin_id       TEXT NOT NULL,
            check_id        TEXT NOT NULL,
            scan_mode       TEXT NOT NULL,
            title           TEXT NOT NULL,
            severity        TEXT NOT NULL,
            confidence      TEXT NOT NULL,
            status          TEXT NOT NULL DEFAULT 'open',
            detail          TEXT NOT NULL,
            remediation     TEXT,
            url             TEXT,
            host            TEXT,
            path            TEXT,
            parameter       TEXT,
            flow_id         TEXT,
            evidence        TEXT,
            first_seen      REAL NOT NULL,
            last_seen       REAL NOT NULL,
            occurrences     INTEGER NOT NULL DEFAULT 1
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_issues_status_severity ON issues(status, severity)",
        "CREATE INDEX IF NOT EXISTS idx_issues_host ON issues(host)",
        "CREATE INDEX IF NOT EXISTS idx_issues_last_seen ON issues(last_seen DESC)",
    ),
    10: (
        """CREATE TABLE flow_annotations (
            flow_id TEXT PRIMARY KEY,
            bookmarked INTEGER NOT NULL DEFAULT 0 CHECK (bookmarked IN (0, 1)),
            color TEXT CHECK (color IN ('red', 'orange', 'yellow', 'green', 'blue', 'purple'))
        )""",
        "CREATE INDEX idx_flow_annotations_bookmarked ON flow_annotations(bookmarked) WHERE bookmarked = 1",
        "CREATE INDEX idx_flow_annotations_color ON flow_annotations(color) WHERE color IS NOT NULL",
        """CREATE TRIGGER flow_annotations_cleanup AFTER DELETE ON flows BEGIN
            DELETE FROM flow_annotations WHERE flow_id = old.id;
        END""",
    ),
    11: (
        # Address on the actual upstream socket, before any NAT or VPN
        # translation. Existing captures cannot be reconstructed.
        "ALTER TABLE flows ADD COLUMN local_source_ip TEXT",
    ),
    12: HISTORY_MIGRATION,
    13: MEDIA_MIGRATION,
    14: (
        """CREATE TABLE IF NOT EXISTS fuzzer_runs (
            id TEXT PRIMARY KEY,
            mode TEXT NOT NULL,
            url TEXT NOT NULL,
            template TEXT NOT NULL,
            payload_sets TEXT NOT NULL,
            concurrency INTEGER NOT NULL,
            delay REAL NOT NULL,
            total INTEGER NOT NULL,
            status TEXT NOT NULL,
            started_at REAL NOT NULL,
            finished_at REAL,
            error TEXT
        )""",
        "CREATE INDEX IF NOT EXISTS idx_fuzzer_runs_started ON fuzzer_runs(started_at DESC)",
        """CREATE TABLE IF NOT EXISTS fuzzer_results (
            run_id TEXT NOT NULL REFERENCES fuzzer_runs(id) ON DELETE CASCADE,
            result_index INTEGER NOT NULL,
            payloads TEXT NOT NULL,
            status_code INTEGER,
            length INTEGER NOT NULL,
            duration_ms REAL,
            error TEXT,
            flow_id TEXT,
            PRIMARY KEY (run_id, result_index)
        )""",
    ),
    15: (
        """CREATE TABLE IF NOT EXISTS egress_ip_observations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            family INTEGER NOT NULL CHECK (family IN (4, 6)),
            ip TEXT NOT NULL,
            first_seen_at REAL NOT NULL,
            last_seen_at REAL NOT NULL,
            check_count INTEGER NOT NULL DEFAULT 1 CHECK (check_count >= 1),
            observer_url TEXT NOT NULL
        )""",
        "CREATE INDEX IF NOT EXISTS idx_egress_ip_family_id ON egress_ip_observations(family, id DESC)",
    ),
    16: REQUEST_NUMBER_MIGRATION + (
        """INSERT INTO scope_rules
           (kind, host, path, protocol, port, match_type, enabled)
           SELECT 'exclude', '*.googleapis.com', '*', 'any', NULL, 'glob', 1
           WHERE NOT EXISTS (
               SELECT 1 FROM scope_rules
               WHERE kind='exclude' AND host='*.googleapis.com'
                 AND path='*' AND protocol='any' AND port IS NULL
                 AND match_type='glob'
           )""",
    ),
    17: (
        """INSERT INTO scope_rules
           (kind, host, path, protocol, port, match_type, enabled)
           SELECT 'exclude', '*.google.com', '*', 'any', NULL, 'glob', 1
           WHERE NOT EXISTS (
               SELECT 1 FROM scope_rules
               WHERE kind='exclude' AND host='*.google.com'
                 AND path IN ('*', '/*') AND protocol='any' AND port IS NULL
                 AND match_type='glob'
           )""",
        """INSERT INTO scope_rules
           (kind, host, path, protocol, port, match_type, enabled)
           SELECT 'exclude', '*.gvt1.com', '*', 'any', NULL, 'glob', 1
           WHERE NOT EXISTS (
               SELECT 1 FROM scope_rules
               WHERE kind='exclude' AND host='*.gvt1.com'
                 AND path IN ('*', '/*') AND protocol='any' AND port IS NULL
                 AND match_type='glob'
           )""",
        """INSERT INTO settings (key, value)
           SELECT 'scope.restrict_capture', '1'
           WHERE NOT EXISTS (
               SELECT 1 FROM settings WHERE key='scope.restrict_capture'
           )""",
    ),
    18: (
        "ALTER TABLE flows ADD COLUMN http_mode TEXT",
        "ALTER TABLE flows ADD COLUMN upstream_http_version TEXT",
        "ALTER TABLE flows ADD COLUMN response_http_version TEXT",
        "ALTER TABLE fuzzer_runs ADD COLUMN http_mode TEXT",
    ),
    # v21 rebuilds the same rows, including combined URLs. A v18 project can
    # skip the obsolete index rebuild even when a prior upgrade was stopped.
    19: ("DROP TABLE IF EXISTS lanius_search_reindex_v19",),
    20: ("ALTER TABLE websocket_messages ADD COLUMN protocol TEXT",),
    21: RESPONSE_BODY_MIGRATION + DROP_SEARCH + CREATE_SEARCH + (
        f"""CREATE TABLE {_STORAGE_BACKFILL_STATE} (
            singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
            last_rowid INTEGER
        )""",
        f"INSERT INTO {_STORAGE_BACKFILL_STATE}(singleton) SELECT 1 WHERE EXISTS (SELECT 1 FROM flows)",
    ),
    22: ("ALTER TABLE flows ADD COLUMN response_body_removed INTEGER NOT NULL DEFAULT 0",),
    23: SEARCH_MODE_MIGRATION,
    24: (
        "ALTER TABLE fuzzer_runs ADD COLUMN auto_content_length INTEGER NOT NULL DEFAULT 1",
        "ALTER TABLE fuzzer_runs ADD COLUMN use_host_header INTEGER NOT NULL DEFAULT 0",
    ),
}


def migration_status(path: Path) -> dict[str, Any]:
    """Which schema a project database is at, without changing it.

    Read through SQLite rather than from the file header: a recent upgrade
    can still sit in the WAL, where the header on disk does not show it.
    A missing database is created fresh at the current schema, so it has
    nothing to upgrade.
    """
    path = Path(path)
    size = sum(
        candidate.stat().st_size
        for candidate in (path, path.with_name(path.name + "-wal"))
        if candidate.exists()
    )
    current = SCHEMA_VERSION
    pending = False
    if path.exists():
        conn = sqlite3.connect(path)
        try:
            current = conn.execute("PRAGMA user_version").fetchone()[0]
            pending = 0 < current < SCHEMA_VERSION or (
                current == _STORAGE_BACKFILL_VERSION and _storage_cursor(conn) is not None
            )
        finally:
            conn.close()
    return {
        "current": current,
        "target": SCHEMA_VERSION,
        "pending": pending,
        "size_bytes": size,
    }


@contextlib.contextmanager
def _migration_heartbeat(
    conn: sqlite3.Connection, version: int
) -> Iterator[None]:
    """Keep the shell's liveness clock moving inside a long SQLite statement."""
    if not startup_progress.enabled():
        yield
        return
    last = time.monotonic()

    def heartbeat() -> int:
        nonlocal last
        now = time.monotonic()
        if now - last >= _MIGRATION_HEARTBEAT_SECONDS:
            startup_progress.report(
                "migrating", version=version, target=SCHEMA_VERSION
            )
            last = now
        return 0

    conn.set_progress_handler(heartbeat, _MIGRATION_PROGRESS_OPCODES)
    try:
        yield
    finally:
        conn.set_progress_handler(None, 0)


def _atomic_migration(conn: sqlite3.Connection, version: int) -> None:
    """Apply one ordinary migration without exposing a partial schema."""
    conn.execute("BEGIN IMMEDIATE")
    with conn:
        if conn.execute("PRAGMA user_version").fetchone()[0] >= version:
            return
        for statement in _MIGRATIONS[version]:
            conn.execute(statement)
        conn.execute(f"PRAGMA user_version = {version}")


def _storage_cursor(conn: sqlite3.Connection) -> sqlite3.Row | tuple[Any, ...] | None:
    return conn.execute(f"SELECT last_rowid FROM {_STORAGE_BACKFILL_STATE} WHERE singleton = 1").fetchone()


def _share_legacy_responses(conn: sqlite3.Connection, first: int, last: int) -> None:
    # Skip body pages for responses outside the storage policy. Fetch each
    # eligible BLOB individually so a batch holds at most one body at a time.
    for row in conn.execute(
        "SELECT rowid, type, method, status_code, path, response_mime, response_headers,"
        " length(response_body), response_body_omitted FROM flows WHERE rowid BETWEEN ? AND ?"
        " AND type = 'http' AND method = 'GET' AND status_code BETWEEN 200 AND 299"
        " AND NOT response_body_omitted AND length(response_body) >= ?",
        (first, last, MIN_SHARED_BODY_BYTES),
    ).fetchall():
        rowid, flow_type, method, status, path, mime, raw_headers, size, omitted = row
        mime = next((value for name, value in load_headers(raw_headers) if name.lower() == "content-type"), None) or mime
        if is_static_response(flow_type, method, status, path, mime, size, omitted):
            body = conn.execute("SELECT response_body FROM flows WHERE rowid = ?", (rowid,)).fetchone()[0]
            body_id = share_response_body(conn, body)
            if body_id is not None:
                # The update trigger also indexes this row using its shared body.
                conn.execute("UPDATE flows SET response_body = NULL, response_body_id = ? WHERE rowid = ?", (body_id, rowid))


def _backfill_storage_chunk(conn: sqlite3.Connection) -> int:
    conn.execute("BEGIN IMMEDIATE")
    with conn:
        cursor = _storage_cursor(conn)
        if cursor is None:
            return 0
        if cursor[0] is None:
            ids = conn.execute("SELECT rowid FROM flows ORDER BY rowid LIMIT ?", (_STORAGE_BACKFILL_BATCH_SIZE,)).fetchall()
        else:
            ids = conn.execute(
                "SELECT rowid FROM flows WHERE rowid > ? ORDER BY rowid LIMIT ?",
                (cursor[0], _STORAGE_BACKFILL_BATCH_SIZE),
            ).fetchall()
        if not ids:
            conn.execute(f"DELETE FROM {_STORAGE_BACKFILL_STATE} WHERE singleton = 1")
            return 0
        first, last = ids[0][0], ids[-1][0]
        _share_legacy_responses(conn, first, last)
        conn.execute(REINDEX_RANGE_SQL, (first, last))
        conn.execute(f"UPDATE {_STORAGE_BACKFILL_STATE} SET last_rowid = ? WHERE singleton = 1", (last,))
    return len(ids)


def _backfill_storage(conn: sqlite3.Connection, last_rowid: int | None) -> None:
    completed = int(conn.execute("SELECT count(*) FROM flows WHERE rowid <= ?", (last_rowid,)).fetchone()[0])
    total = int(conn.execute("SELECT count(*) FROM flows").fetchone()[0])
    while count := _backfill_storage_chunk(conn):
        # PASSIVE lets each range reuse the WAL without waiting on readers.
        conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
        completed += count
        startup_progress.report(
            "migrating", version=_STORAGE_BACKFILL_VERSION, target=SCHEMA_VERSION,
            completed=completed, total=total,
        )


def migrate(conn: sqlite3.Connection) -> int:
    """Apply pending migrations; returns the resulting schema version."""
    register_functions(conn)
    register_search_functions(conn)
    conn.execute("PRAGMA recursive_triggers=ON")
    current = conn.execute("PRAGMA user_version").fetchone()[0]
    backfilled_storage = False
    for version in sorted(_MIGRATIONS):
        if version > current:
            startup_progress.report("migrating", version=version, target=SCHEMA_VERSION)
            with _migration_heartbeat(conn, version):
                _atomic_migration(conn, version)
            current = version
        if version == current == _STORAGE_BACKFILL_VERSION and (cursor := _storage_cursor(conn)) is not None:
            with _migration_heartbeat(conn, version):
                _backfill_storage(conn, cursor[0])
            backfilled_storage = True
    conn.commit()
    if backfilled_storage:
        # Include schema changes after the backfill in the final checkpoint.
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    return current
