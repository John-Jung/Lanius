"""Validate and upgrade a SQLite backup before replacing an open project."""

from __future__ import annotations

import contextlib
import json
import sqlite3
import tempfile
from dataclasses import dataclass
from pathlib import Path

from ..addons.fuzzer import FuzzerError, RunSpeed
from ..addons.scope import ScopeError, ScopeRule
from .schema import SCHEMA_VERSION, _MIGRATIONS, migrate, register_functions, register_search_functions

SQLITE_HEADER = b"SQLite format 3\x00"


@dataclass
class PreparedDatabase:
    path: Path
    settings: dict[str, str]
    counts: dict[str, int]

    def cleanup(self) -> None:
        for suffix in ("", "-wal", "-shm", "-journal"):
            Path(str(self.path) + suffix).unlink(missing_ok=True)


def _schema(conn: sqlite3.Connection) -> dict[str, tuple[str, str, str]]:
    return {
        name: (kind, table, " ".join(sql.split()))
        for name, kind, table, sql in conn.execute(
            "SELECT name, type, tbl_name, sql FROM sqlite_master WHERE sql IS NOT NULL"
        )
        if not name.startswith("sqlite_")
    }


def _validate(conn: sqlite3.Connection) -> None:
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if not 1 <= version <= SCHEMA_VERSION:
        raise ValueError(f"not a supported Lanius SQLite backup (schema version {version})")
    if conn.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
        raise ValueError("the SQLite backup is corrupt or incomplete")
    # Only the known project schema may govern writes after restoration.
    # In particular, do not accept changed or additional triggers on our tables.
    with contextlib.closing(sqlite3.connect(":memory:")) as reference:
        register_functions(reference)
        register_search_functions(reference)
        for migration in range(1, version + 1):
            for statement in _MIGRATIONS[migration]:
                reference.execute(statement)
        expected = _schema(reference)
    actual = _schema(conn)
    for name, definition in expected.items():
        if actual.get(name) != definition:
            raise ValueError(f"not a recognized Lanius SQLite schema: {name}")
    core_tables = {table for kind, table, _ in expected.values() if kind == "table"}
    for name, (kind, table, _) in actual.items():
        if name not in expected and (kind in {"trigger", "view"} or table in core_tables):
            raise ValueError(f"unsupported SQLite schema object: {name}")
    if version >= 21 and conn.execute(
        "SELECT 1 FROM flows WHERE response_body_id IS NOT NULL AND (response_body IS NOT NULL"
        " OR NOT EXISTS (SELECT 1 FROM flow_response_bodies WHERE id = flows.response_body_id)) LIMIT 1"
    ).fetchone():
        raise ValueError("the SQLite backup contains an invalid shared response body reference")
    if version >= 22 and conn.execute(
        "SELECT 1 FROM flows WHERE response_body_removed AND"
        " (NOT response_body_omitted OR response_body IS NOT NULL OR response_body_id IS NOT NULL) LIMIT 1"
    ).fetchone():
        raise ValueError("the SQLite backup contains an invalid removed response body")
    if version >= 23 and conn.execute("SELECT COUNT(*) FROM history_search_settings").fetchone()[0] != 1:
        raise ValueError("the SQLite backup is missing search index settings")


def validate_project_state(conn: sqlite3.Connection) -> None:
    """Verify data needed by engine startup before installing or committing it."""
    try:
        for kind, host, path, protocol, port, match_type in conn.execute(
            "SELECT kind, host, path, protocol, port, match_type FROM scope_rules"
        ):
            ScopeRule(kind=kind, host=host, path=path, protocol=protocol, port=port, match_type=match_type)
        for concurrency, delay, payloads in conn.execute(
            "SELECT concurrency, delay, payload_sets FROM fuzzer_runs"
        ):
            RunSpeed(concurrency=concurrency, delay=delay)
            json.loads(payloads)
    except (ScopeError, FuzzerError, TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"Invalid project data: {exc}") from exc


def prepare_database(path: str | Path) -> PreparedDatabase:
    """Read-only input; all migration work happens on a private temporary copy."""
    with tempfile.NamedTemporaryFile(prefix="lanius_restore_", suffix=".sqlite", delete=False) as file:
        staged = Path(file.name)
    prepared = PreparedDatabase(staged, {}, {})
    try:
        # Uploads are standalone snapshots: do not create WAL/SHM sidecars.
        uri = Path(path).resolve().as_uri() + "?mode=ro&immutable=1"
        with contextlib.closing(sqlite3.connect(uri, uri=True)) as source:
            source.execute("PRAGMA query_only=ON")
            _validate(source)
            with contextlib.closing(sqlite3.connect(staged)) as target:
                source.backup(target)
                migrate(target)
                # IF NOT EXISTS migrations can silently keep a preexisting
                # table with the right name but incompatible columns.
                _validate(target)
                validate_project_state(target)
                # Old held frames have no live connection to resume.
                target.execute("UPDATE websocket_messages SET paused=0, dropped=1 WHERE paused=1")
                target.commit()
                prepared.settings = dict(target.execute("SELECT key, value FROM settings"))
                prepared.counts = {
                    key: target.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                    for key, table in {
                        "flows": "flow_history", "scope": "scope_rules", "workspace": "workspace",
                        "settings": "settings", "issues": "issues", "websockets": "websocket_messages",
                        "egress_ip_observations": "egress_ip_observations",
                    }.items()
                }
        return prepared
    except Exception:
        prepared.cleanup()
        raise
