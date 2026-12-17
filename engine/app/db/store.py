"""Flow persistence (SQLite).

All public methods are synchronous and thread-safe; callers running inside the
mitmproxy asyncio loop must go through :mod:`app.db.async_store` (or
``asyncio.to_thread``) so the event loop is never blocked.
"""

from __future__ import annotations

import base64
from array import array
from bisect import bisect_right
import contextlib
import ipaddress
import json
import math
import os
import re
import shutil
import sqlite3
import stat
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import asdict, dataclass, field
from dataclasses import fields as dataclasses_fields
from pathlib import Path
from typing import Any, List, Sequence
from urllib.parse import urlsplit

import logging

from .. import charset
from ..content_encoding import body_for_display, body_prefix_for_display
from ..media_storage import MEDIA_BODY_LIMIT_SETTING, prepare_record, read_limit

logger = logging.getLogger(__name__)

ANNOTATION_COLORS = frozenset({"red", "orange", "yellow", "green", "blue", "purple"})
DEFAULT_ANNOTATION_COLOR = "yellow"
COMPACT_DELETE_BATCH_SIZE = 250
EGRESS_IP_ESTIMATE_GRACE_SECONDS = 300


class HistoryQueryCancelled(Exception):
    """The requesting client no longer needs this history page."""

from .database_import import validate_project_state
from .compact_bodies import BodyCleanupFilter, BodyCleanupPreview, preview_bodies
from .response_bodies import is_static_response, response_body_sql, share_response_body
from .schema import migrate
from .search_index import (
    CREATE_CONFIGURED_SEARCH,
    DROP_SEARCH,
    SEARCH_INDEX_MODE_SQL,
    candidate_query,
    register_functions as register_search_functions,
    search_expression,
)
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .payloads import PayloadSetStore

@dataclass(slots=True)
class RequestSnapshot:
    """A request as it existed at one point in the proxy pipeline."""

    method: str
    scheme: str
    host: str
    port: int
    path: str
    http_version: str
    headers: list[tuple[str, str]] = field(default_factory=list)
    body: bytes = b""
    body_omitted: bool = False
    body_size: int = 0

    @classmethod
    def from_mapping(cls, value: dict[str, Any]) -> "RequestSnapshot":
        return cls(
            method=str(value.get("method") or "GET"),
            scheme=str(value.get("scheme") or "http"),
            host=str(value.get("host") or ""),
            port=int(value.get("port") or 80),
            path=str(value.get("path") or "/"),
            http_version=str(value.get("http_version") or "HTTP/1.1"),
            headers=[tuple(item) for item in value.get("headers", [])],
            body=bytes(value.get("body") or b""),
            body_omitted=bool(value.get("body_omitted", False)),
            body_size=int(value.get("body_size") or 0),
        )

    def detail(
        self,
        *,
        auto_decompress: bool,
        charset_override: str | None = None,
        body_output_limit: int | None = None,
    ) -> dict[str, Any]:
        shown, content_encoding, decoded, decode_error = body_for_display(
            self.headers,
            self.body,
            enabled=auto_decompress and not self.body_omitted,
            max_output_bytes=body_output_limit,
        )
        content_type = _content_type(self.headers)
        body_charset = (
            charset.normalise(charset_override)
            if charset_override
            else charset.charset_of(content_type, shown)
        )
        return {
            "method": self.method,
            "scheme": self.scheme,
            "host": self.host,
            "port": self.port,
            "path": self.path,
            "http_version": self.http_version,
            "headers": self.headers,
            "body": charset.decode(shown, body_charset),
            "charset": body_charset,
            "content_encoding": content_encoding,
            "body_decoded": decoded,
            "decode_error": decode_error,
            "body_omitted": self.body_omitted,
            "body_size": self.body_size or len(self.body),
        }


@dataclass(slots=True)
class FlowRecord:
    """A captured flow (request, and optionally response)."""

    id: str
    request_number: int | None = None
    type: str = "http"
    client_addr: str | None = None
    server_addr: str | None = None
    local_source_ip: str | None = None
    scheme: str | None = None
    method: str | None = None
    host: str | None = None
    port: int | None = None
    path: str | None = None
    query: str | None = None
    http_version: str | None = None
    http_mode: str | None = None
    upstream_http_version: str | None = None
    response_http_version: str | None = None
    request_headers: list[tuple[str, str]] = field(default_factory=list)
    request_body: bytes = b""
    request_size: int = 0
    started_at: float | None = None
    status_code: int | None = None
    reason: str | None = None
    response_headers: list[tuple[str, str]] | None = None
    response_body: bytes | None = None
    response_size: int = 0
    response_mime: str | None = None
    completed_at: float | None = None
    duration_ms: float | None = None
    error: str | None = None
    source: str = "proxy"
    comment: str | None = None
    request_original: RequestSnapshot | None = None
    request_auto_modified: RequestSnapshot | None = None
    auto_modified: bool = False
    modified: bool = False
    request_body_omitted: bool = False
    response_body_omitted: bool = False
    response_body_removed: bool = False

    def summary(self) -> dict[str, Any]:
        """Lightweight dict for list views / WS events (no bodies)."""
        data = asdict(self)
        data.pop("request_body", None)
        data.pop("response_body", None)
        data.pop("request_headers", None)
        data.pop("response_headers", None)
        data.pop("request_original", None)
        data.pop("request_auto_modified", None)
        return data

    def detail(
        self,
        *,
        auto_decompress: bool = False,
        request_charset_override: str | None = None,
        response_charset_override: str | None = None,
        repair_response_mojibake: bool = False,
        body_output_limit: int | None = None,
        preview_limit: int | None = None,
        request_body_complete: bool = True,
        response_body_complete: bool = True,
    ) -> dict[str, Any]:
        """Full dict with headers and bodies rendered as text-safe values.

        Bodies are read with a manual display override when supplied, then
        with the charset each message declares or detects. Decoding everything
        as UTF-8 turned a Korean EUC-KR page into replacement characters,
        which cannot be turned back into the original bytes.

        With ``preview_limit`` each body shows at most that many (decoded)
        bytes, and ``*_body_complete=False`` says the stored body continues
        past the bytes in this record.  ``*_body_preview_size`` and
        ``*_body_truncated`` then describe the window actually shown.
        """
        data = asdict(self)
        data.pop("request_original", None)
        data.pop("request_auto_modified", None)

        def display(
            headers: list[tuple[str, str]] | None,
            body: bytes | None,
            omitted: bool,
            complete: bool,
            override: str | None,
        ) -> tuple[bytes | None, str, str | None, bool, str | None, bool]:
            content_type = _content_type(headers)
            if preview_limit is None:
                shown, encoding, decoded, error = body_for_display(
                    headers,
                    body,
                    enabled=auto_decompress and not omitted,
                    max_output_bytes=body_output_limit,
                )
                cut = False
            else:
                shown, encoding, decoded, error, cut = body_prefix_for_display(
                    headers,
                    body,
                    enabled=auto_decompress and not omitted,
                    limit=preview_limit,
                    input_complete=complete,
                )
            if override:
                selected = charset.normalise(override)
            elif cut:
                selected = charset.charset_of_prefix(content_type, shown)
            else:
                selected = charset.charset_of(content_type, shown)
            if cut and shown:
                shown = charset.complete_characters(shown, selected)
            return shown, selected, encoding, decoded, error, cut

        (
            request_display, request_charset, request_encoding,
            request_decoded, request_error, request_cut,
        ) = display(
            self.request_headers, self.request_body, self.request_body_omitted,
            request_body_complete, request_charset_override,
        )
        (
            response_display, response_charset, response_encoding,
            response_decoded, response_error, response_cut,
        ) = display(
            self.response_headers, self.response_body, self.response_body_omitted,
            response_body_complete, response_charset_override,
        )
        if preview_limit is not None:
            data["request_body_preview_size"] = len(request_display or b"")
            data["response_body_preview_size"] = len(response_display or b"")
            data["request_body_truncated"] = request_cut
            data["response_body_truncated"] = response_cut
        data["request_body"] = (
            None
            if request_display is None
            else charset.decode(request_display, request_charset)
        )
        if response_display is None:
            data["response_body"] = None
            response_text = charset.DisplayDecode("")
        else:
            response_text = charset.decode_for_display(
                response_display,
                response_charset,
                repair_mojibake=repair_response_mojibake,
            )
            data["response_body"] = response_text.text
        # So the UI can say how it was read, and reply in the same charset.
        data["request_charset"] = request_charset
        data["response_charset"] = response_charset
        data["request_content_encoding"] = request_encoding
        data["response_content_encoding"] = response_encoding
        data["request_body_decoded"] = request_decoded
        data["response_body_decoded"] = response_decoded
        data["request_decode_error"] = request_error
        data["response_decode_error"] = response_error
        data["response_body_decode_had_errors"] = response_text.had_errors
        data["response_body_mojibake_detected"] = response_text.mojibake_detected
        data["response_body_mojibake_repaired"] = response_text.mojibake_repaired
        data["request_variants"] = None
        # Request variants are small by construction (see get_preview); give
        # them the same output budget as the main preview.
        if preview_limit is not None and body_output_limit is None:
            body_output_limit = preview_limit
        if self.modified and self.request_original is not None:
            final = RequestSnapshot(
                method=self.method or "GET",
                scheme=self.scheme or "http",
                host=self.host or "",
                port=self.port or (443 if self.scheme == "https" else 80),
                path=(self.path or "/") + (f"?{self.query}" if self.query else ""),
                http_version=self.http_version or "HTTP/1.1",
                headers=self.request_headers,
                body=self.request_body,
                body_omitted=self.request_body_omitted,
                body_size=self.request_size,
            )
            automatic = self.request_auto_modified or self.request_original
            data["request_variants"] = {
                "original": self.request_original.detail(
                    auto_decompress=auto_decompress,
                    charset_override=request_charset_override,
                    body_output_limit=body_output_limit,
                ),
                "auto_modified": automatic.detail(
                    auto_decompress=auto_decompress,
                    charset_override=request_charset_override,
                    body_output_limit=body_output_limit,
                ),
                "modified": final.detail(
                    auto_decompress=auto_decompress,
                    charset_override=request_charset_override,
                    body_output_limit=body_output_limit,
                ),
            }
        return data


# Decoded bytes the Inspector reads to guess a captured page's charset.
CHARSET_SNIFF_BYTES = 8 * 1024 * 1024


def _record_from_export(data: dict[str, Any]) -> "FlowRecord":
    """Rebuild a record from an exported flow.

    ``detail()`` renders bodies as text so the export stays JSON, so they
    have to be encoded back on the way in. Bytes that were not valid
    UTF-8 were replaced on the way out and cannot be recovered; that is a
    property of a readable export, not a bug to chase.
    """
    fields = {f.name for f in dataclasses_fields(FlowRecord)}
    kwargs = {key: value for key, value in data.items() if key in fields}
    for key in ("request_body", "response_body"):
        value = kwargs.get(key)
        if isinstance(value, str):
            kwargs[key] = value.encode("utf-8")
    for key in ("request_original", "request_auto_modified"):
        value = kwargs.get(key)
        if isinstance(value, dict):
            body = value.get("body", "")
            value["body"] = body.encode("utf-8") if isinstance(body, str) else body
            kwargs[key] = RequestSnapshot.from_mapping(value)
    for key in ("request_headers", "response_headers"):
        value = kwargs.get(key)
        if isinstance(value, list):
            kwargs[key] = [tuple(pair) for pair in value]
    return FlowRecord(**kwargs)


def _content_type(headers: list[tuple[str, str]] | None) -> str | None:
    for name, value in headers or []:
        if name.lower() == "content-type":
            return value
    return None


def _decode(body: bytes | None) -> str | None:
    if body is None:
        return None
    return body.decode("utf-8", errors="replace")


def _dump_headers(headers: Iterable[tuple[str, str]] | None) -> str | None:
    if headers is None:
        return None
    return json.dumps([list(h) for h in headers])


def _load_headers(raw: str | None) -> list[tuple[str, str]] | None:
    if raw is None:
        return None
    return [(k, v) for k, v in json.loads(raw)]


def _dump_snapshot(snapshot: RequestSnapshot | None) -> str | None:
    if snapshot is None:
        return None
    data = asdict(snapshot)
    data["body"] = base64.b64encode(snapshot.body).decode("ascii")
    return json.dumps(data, ensure_ascii=False)


def _load_snapshot(raw: str | None) -> RequestSnapshot | None:
    if not raw:
        return None
    try:
        data = json.loads(raw)
        data["body"] = base64.b64decode(data.get("body") or "", validate=True)
        return RequestSnapshot.from_mapping(data)
    except (TypeError, ValueError, json.JSONDecodeError):
        logger.warning("discarding unreadable request snapshot")
        return None


_COLUMNS = (
    "id, type, client_addr, server_addr, local_source_ip, scheme, method, host, port, path, query,"
    " http_version, request_headers, request_body, request_size, started_at,"
    " status_code, reason, response_headers, response_body, response_size,"
    " response_mime, completed_at, duration_ms, error, source, comment,"
    " request_original, request_auto_modified, auto_modified, modified, request_body_omitted, response_body_omitted,"
    " request_number, http_mode, upstream_http_version, response_http_version, response_body_removed"
)
# Rows from before schema 16 have no stored number; theirs is the rowid.
_FLOW_SELECT_COLUMNS = _COLUMNS.replace(
    " request_number", " COALESCE(request_number, flows.rowid) AS request_number"
)
_RESPONSE_BODY = response_body_sql()
_RESPONSE_BODY_SIZE = response_body_sql("length({body})")
_SELECT_COLUMNS = _FLOW_SELECT_COLUMNS.replace(
    "response_headers, response_body, response_size",
    f"response_headers, {_RESPONSE_BODY} AS response_body, response_size",
)

# Detail panes only need a bounded window into each body.  Keep the limit in
# the SQL expression: fetching the full BLOB and slicing it in Python still
# allocates the full capture and is exactly what makes a 100+ MiB response
# freeze History.
_PREVIEW_SELECT_COLUMNS = (
    _FLOW_SELECT_COLUMNS
    .replace(
        "request_headers, request_body, request_size",
        "request_headers, COALESCE(substr(request_body, 1, :body_limit), zeroblob(0)) AS request_body,"
        " length(request_body) AS request_body_captured_size, request_size",
    )
    .replace(
        "response_headers, response_body, response_size",
        "response_headers, CASE WHEN response_body IS NOT NULL OR response_body_id IS NOT NULL"
        f" THEN COALESCE({response_body_sql('substr({body}, 1, :body_limit)')}, zeroblob(0)) END AS response_body,"
        f" {_RESPONSE_BODY_SIZE} AS response_body_captured_size, response_size",
    )
    # Modified-request snapshots contain base64 bodies.  A large upload can
    # therefore hide another unbounded body in these JSON columns.  Small
    # snapshots retain the existing request-stage UI; oversized ones are
    # represented by the final bounded request above.
    .replace(
        "request_original, request_auto_modified,",
        "CASE WHEN length(request_original) <= :snapshot_limit THEN request_original END AS request_original,"
        " CASE WHEN length(request_auto_modified) <= :snapshot_limit THEN request_auto_modified END AS request_auto_modified,"
        " length(request_original) AS request_original_size,"
        " length(request_auto_modified) AS request_auto_modified_size,",
    )
)

# Replay, Fuzzer, and code generation need the captured request but never the
# captured response.  Selecting NULL here avoids walking the response BLOB's
# overflow pages at all.
_REQUEST_SELECT_COLUMNS = (
    _FLOW_SELECT_COLUMNS
    .replace(
        "response_headers, response_body, response_size",
        "NULL AS response_headers, NULL AS response_body, response_size",
    )
    .replace(
        "request_original, request_auto_modified,",
        "NULL AS request_original, NULL AS request_auto_modified,",
    )
)

_SUMMARY_COLUMNS = (
    "id, type, client_addr, server_addr, local_source_ip, scheme, method, host, port, path, query,"
    " http_version, request_size, started_at, status_code, reason, response_size,"
    " response_mime, completed_at, duration_ms, error, source, comment,"
    " auto_modified, modified, request_body_omitted, response_body_omitted,"
    " COALESCE(request_number, flows.rowid) AS request_number,"
    " flows.rowid AS history_rowid,"
    " COALESCE((SELECT bookmarked FROM flow_annotations WHERE flow_id = flows.id), 0) AS bookmarked,"
    " (SELECT color FROM flow_annotations WHERE flow_id = flows.id) AS annotation_color"
)


def _request_number_search(search: str | None) -> int | None:
    """``#123`` in the history search box means request number 123."""
    match = re.fullmatch(r"\s*#\s*(\d{1,18})\s*", search or "")
    return int(match.group(1)) if match else None


def _like_literal(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _glob_literal(value: str) -> str:
    return value.replace("[", "[[]").replace("*", "[*]").replace("?", "[?]")


def _summary_row(row: sqlite3.Row) -> dict[str, Any]:
    data = dict(row)
    data.pop("history_rowid", None)
    data["request_size"] = data["request_size"] or 0
    data["response_size"] = data["response_size"] or 0
    data["source"] = data["source"] or "proxy"
    data["auto_modified"] = bool(data["auto_modified"])
    data["modified"] = bool(data["modified"])
    data["bookmarked"] = bool(data["bookmarked"])
    data["request_body_omitted"] = bool(data["request_body_omitted"])
    data["response_body_omitted"] = bool(data["response_body_omitted"])
    return data


def _history_cursor(row: sqlite3.Row) -> str:
    return json.dumps([row["started_at"], row["history_rowid"]], separators=(",", ":"))


def _cursor_filter(cursor: str) -> tuple[str, list[Any]]:
    try:
        started_at, rowid = json.loads(cursor)
        if (started_at is not None and (
                isinstance(started_at, bool) or not isinstance(started_at, (int, float))
                or not math.isfinite(started_at))) \
                or not isinstance(rowid, int) or isinstance(rowid, bool) or rowid < 1:
            raise ValueError
    except (ValueError, TypeError) as exc:
        raise ValueError("invalid history cursor") from exc
    if started_at is None:
        return "(started_at IS NULL AND rowid < ?)", [rowid]
    return "(started_at < ? OR started_at IS NULL OR (started_at = ? AND rowid < ?))", [started_at, started_at, rowid]


class FlowStore:
    """Thread-safe SQLite-backed flow store."""

    def __init__(self, path: str | Path = ":memory:") -> None:
        self.path = str(path)
        if self.path != ":memory:":
            parent = Path(self.path).parent
            parent.mkdir(parents=True, exist_ok=True)
            if os.name == "posix":
                parent.chmod(stat.S_IRWXU)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        if self.path != ":memory:" and os.name == "posix":
            Path(self.path).chmod(stat.S_IRUSR | stat.S_IWUSR)
            for suffix in ("-wal", "-shm"):
                sidecar = Path(f"{self.path}{suffix}")
                if sidecar.exists():
                    sidecar.chmod(stat.S_IRUSR | stat.S_IWUSR)
        self._conn.execute("PRAGMA recursive_triggers=ON")
        self._payload_sets: "PayloadSetStore | None" = None
        self._conn.execute("PRAGMA synchronous=NORMAL")
        migrate(self._conn)
        self.media_body_limit_mb = read_limit(self.get_setting(MEDIA_BODY_LIMIT_SETTING))
        # A held frame cannot be resumed after its proxy process has gone.
        self._conn.execute(
            "UPDATE websocket_messages SET paused = 0, dropped = 1 WHERE paused = 1"
        )
        self._conn.commit()
        # WAL allows capture writes to commit while a reader holds a snapshot.
        # An in-memory store cannot be reopened, so tests share its connection.
        self._read_lock = threading.RLock() if self.path != ":memory:" else self._lock
        if self.path == ":memory:":
            self._read_conn = self._conn
            self._history_conn = self._conn
            self._history_lock = self._lock
        else:
            uri = Path(self.path).resolve().as_uri() + "?mode=ro"
            self._read_conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
            self._read_conn.row_factory = sqlite3.Row
            self._read_conn.execute("PRAGMA query_only=ON")
            # A slow search must not serialize detail panes, settings reads or
            # dashboard queries behind the history connection's lock.
            self._history_lock = threading.RLock()
            self._history_conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
            self._history_conn.row_factory = sqlite3.Row
            self._history_conn.execute("PRAGMA query_only=ON")
            register_search_functions(self._history_conn)

    def close(self) -> None:
        if self._history_conn is not self._conn:
            with self._history_lock:
                self._history_conn.close()
        if self._read_conn is not self._conn:
            with self._read_lock:
                self._read_conn.close()
        with self._lock:
            self._conn.close()

    def backup_database(self) -> str:
        """Create a consistent complete SQLite snapshot without stopping capture."""
        if self.path == ":memory:":
            raise ValueError("in-memory projects have no database file to back up")
        with tempfile.NamedTemporaryFile(prefix="lanius_backup_", suffix=".sqlite", delete=False) as temp:
            destination = temp.name
        try:
            uri = Path(self.path).resolve().as_uri() + "?mode=ro"
            with contextlib.closing(sqlite3.connect(uri, uri=True)) as source:
                with contextlib.closing(sqlite3.connect(destination)) as target:
                    source.backup(target)
            return destination
        except Exception:
            Path(destination).unlink(missing_ok=True)
            raise

    def restore_database(
        self, path: str | Path, *, preserve_settings: Sequence[str] = (),
        keep_enabled: Sequence[str] = (),
    ) -> None:
        """Atomically restore a validated, migrated snapshot into this store.

        Keep the same connection object for payload stores and capture writers.
        The proxy must be stopped and drained before this method is called.
        """
        with self._history_lock, self._read_lock, self._lock:
            with contextlib.closing(sqlite3.connect(path)) as source:
                with source:
                    for key in preserve_settings:
                        current = self.get_setting(key)
                        source.execute("DELETE FROM settings WHERE key=?", (key,))
                        if current is not None:
                            source.execute("INSERT INTO settings(key,value) VALUES (?,?)", (key, current))
                    for key in keep_enabled:
                        if self.get_setting(key) == "1":
                            source.execute("INSERT OR REPLACE INTO settings(key,value) VALUES (?, '1')", (key,))
                # SQLite's backup API commits the destination as one transaction;
                # a failed copy cannot leave a partially restored project.
                source.backup(self._conn)
            self._conn.execute("PRAGMA recursive_triggers=ON")
            self.media_body_limit_mb = read_limit(self.get_setting(MEDIA_BODY_LIMIT_SETTING))

    # --- writes -----------------------------------------------------------
    def upsert(self, record: FlowRecord) -> int:
        return self.upsert_many((record,))[0]

    def upsert_many(self, records: Sequence[FlowRecord]) -> list[int]:
        """Persist multiple flow snapshots in one atomic transaction.

        Capture normally sees a request and its response as two snapshots of
        the same flow.  Committing every snapshot separately makes SQLite and
        all of the derived-index triggers pay the transaction cost twice.  A
        batch keeps input order (and therefore request-number order), while a
        failure rolls the whole transaction back so callers can retry or
        isolate the bad record without leaving a partial batch behind.
        """
        prepared = [self.prepare_capture_record(record) for record in records]
        return self.upsert_prepared_many(prepared)

    def upsert_prepared_many(self, records: Sequence[FlowRecord]) -> list[int]:
        """Persist records which already have capture-storage policy applied."""
        if not records:
            return []
        with self._lock:
            try:
                request_numbers = [
                    self._upsert_uncommitted(record) for record in records
                ]
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
            # A failed batch may be retried after another writer commits.
            # Only expose numbers that actually survived the transaction.
            for record, number in zip(records, request_numbers, strict=True):
                record.request_number = number
            return request_numbers

    def prepare_capture_record(self, record: FlowRecord) -> FlowRecord:
        """Use cached policy in capture hooks; no SQLite work on their loop."""
        return prepare_record(record, self.media_body_limit_mb)

    def _upsert_uncommitted(self, record: FlowRecord) -> int:
        request_number = record.request_number
        existing = self._conn.execute(
            "SELECT COALESCE(request_number, rowid) AS request_number, response_body_removed"
            " FROM flows WHERE id = ?",
            (record.id,),
        ).fetchone()
        if existing is not None and existing["request_number"] is not None:
            request_number = int(existing["request_number"])
        elif request_number is None:
            # Older projects can have a counter behind their captured rows.
            # Reserve above both stored numbers and legacy rowid numbers,
            # using indexed maxima without reading capture bodies. Keep the
            # counter's high-water mark even after History is cleared.
            row = self._conn.execute(
                "UPDATE flow_request_sequence SET next_value = MAX("
                "next_value, "
                "COALESCE((SELECT MAX(request_number) FROM flows "
                "WHERE request_number IS NOT NULL), 0) + 1, "
                "COALESCE((SELECT MAX(rowid) FROM flows), 0) + 1"
                ") + 1 WHERE singleton = 1 "
                "RETURNING next_value - 1 AS request_number"
            ).fetchone()
            request_number = int(row["request_number"])
        else:
            if (
                isinstance(request_number, bool)
                or not isinstance(request_number, int)
                or request_number < 1
            ):
                raise ValueError("request_number must be a positive integer")
            self._conn.execute(
                "UPDATE flow_request_sequence "
                "SET next_value = MAX(next_value, ?) WHERE singleton = 1",
                (request_number + 1,),
            )
        removed = record.response_body_removed or bool(existing and existing["response_body_removed"])
        omitted = removed or record.response_body_omitted
        body = None if removed else record.response_body
        body_id = None
        if body and is_static_response(
            record.type, record.method, record.status_code, record.path,
            _content_type(record.response_headers) or record.response_mime,
            len(body), omitted,
        ):
            body_id = share_response_body(self._conn, body)
        values = (
            record.id,
            record.type,
            record.client_addr,
            record.server_addr,
            record.local_source_ip,
            record.scheme,
            record.method,
            record.host,
            record.port,
            record.path,
            record.query,
            record.http_version,
            _dump_headers(record.request_headers),
            record.request_body,
            record.request_size,
            record.started_at,
            record.status_code,
            record.reason,
            _dump_headers(record.response_headers),
            body if body_id is None else None,
            record.response_size,
            record.response_mime,
            record.completed_at,
            record.duration_ms,
            record.error,
            record.source,
            record.comment,
            _dump_snapshot(record.request_original),
            _dump_snapshot(record.request_auto_modified),
            int(record.auto_modified),
            int(record.modified),
            int(record.request_body_omitted),
            int(omitted),
            request_number, record.http_mode, record.upstream_http_version, record.response_http_version,
            int(removed), body_id,
        )
        columns = _COLUMNS + ", response_body_id"
        placeholders = ", ".join(["?"] * len(values))
        updates = ", ".join(
            (f"{column.strip()} = COALESCE(excluded.{column.strip()}, flows.{column.strip()})"
             if column.strip() == "local_source_ip"
             else f"{column.strip()} = excluded.{column.strip()}")
            for column in columns.split(",") if column.strip() != "id"
        )
        self._conn.execute(
            f"INSERT INTO flows ({columns}) VALUES ({placeholders})"
            f" ON CONFLICT(id) DO UPDATE SET {updates}",
            values,
        )
        return request_number

    def log_event(self, ts: float, level: str, message: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO events (ts, level, message) VALUES (?, ?, ?)",
                (ts, level, message),
            )
            self._conn.commit()

    def clear(self) -> None:
        with self._lock:
            # Deleting rows through the FTS trigger re-tokenizes each old body.
            # A few large captures can keep Clear busy for minutes. Drop the
            # entire search index first, then rebuild it empty in the same
            # transaction so a failed clear restores both history and search.
            # sqlite3's context manager does not begin a transaction for DDL.
            self._conn.execute("BEGIN IMMEDIATE")
            with self._conn:
                for statement in DROP_SEARCH:
                    self._conn.execute(statement)
                self._conn.execute("DELETE FROM flows")
                for statement in CREATE_CONFIGURED_SEARCH:
                    self._conn.execute(statement)

    def search_index_bodies(self) -> bool:
        with self._read_lock:
            return bool(self._read_conn.execute(SEARCH_INDEX_MODE_SQL).fetchone()[0])

    def _set_search_index_bodies(self, enabled: bool) -> bool:
        """Switch trigger mode and rebuild under the caller's write transaction."""
        if bool(self._conn.execute(SEARCH_INDEX_MODE_SQL).fetchone()[0]) == enabled:
            return False
        self._conn.execute("UPDATE history_search_settings SET index_bodies = ? WHERE singleton = 1", (int(enabled),))
        for statement in (*DROP_SEARCH, *CREATE_CONFIGURED_SEARCH):
            self._conn.execute(statement)
        self._conn.execute(
            "INSERT INTO flow_search(rowid, text)"
            f" SELECT rowid, {search_expression('flows', index_bodies=enabled)} FROM flows"
        )
        return True

    def set_search_index_bodies(self, enabled: bool) -> bool:
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            return self._set_search_index_bodies(enabled)

    def has_flow(self, flow_id: str) -> bool:
        with self._read_lock:
            row = self._read_conn.execute("SELECT 1 FROM flows WHERE id = ?", (flow_id,)).fetchone()
        return row is not None

    def get_annotation(self, flow_id: str) -> dict[str, Any] | None:
        with self._read_lock:
            exists = self._read_conn.execute("SELECT 1 FROM flows WHERE id = ?", (flow_id,)).fetchone()
            if exists is None:
                return None
            row = self._read_conn.execute(
                "SELECT bookmarked, color FROM flow_annotations WHERE flow_id = ?", (flow_id,)
            ).fetchone()
        return {"id": flow_id, "bookmarked": bool(row["bookmarked"]) if row else False,
                "annotation_color": row["color"] if row else None}

    def patch_annotation(self, flow_id: str, changes: dict[str, Any]) -> dict[str, Any] | None:
        """Keep user marks independent from later request/response capture upserts."""
        if "bookmarked" in changes and not isinstance(changes["bookmarked"], bool):
            raise ValueError("bookmarked must be a boolean")
        if "annotation_color" in changes:
            color = changes["annotation_color"]
            if color is not None and (not isinstance(color, str) or color not in ANNOTATION_COLORS):
                raise ValueError("invalid annotation color")
        with self._lock:
            if self._conn.execute("SELECT 1 FROM flows WHERE id = ?", (flow_id,)).fetchone() is None:
                return None
            row = self._conn.execute(
                "SELECT bookmarked, color FROM flow_annotations WHERE flow_id = ?", (flow_id,)
            ).fetchone()
            was_bookmarked = bool(row["bookmarked"]) if row else False
            bookmarked = changes.get("bookmarked", was_bookmarked)
            color = changes.get("annotation_color", row["color"] if row else None)
            if (
                bookmarked
                and not was_bookmarked
                and "annotation_color" not in changes
                and color is None
            ):
                color = DEFAULT_ANNOTATION_COLOR
            if bookmarked or color:
                self._conn.execute(
                    "INSERT INTO flow_annotations (flow_id, bookmarked, color) VALUES (?, ?, ?)"
                    " ON CONFLICT(flow_id) DO UPDATE SET bookmarked = excluded.bookmarked, color = excluded.color",
                    (flow_id, int(bookmarked), color),
                )
            else:
                self._conn.execute("DELETE FROM flow_annotations WHERE flow_id = ?", (flow_id,))
            self._conn.commit()
        return {"id": flow_id, "bookmarked": bookmarked, "annotation_color": color}

    def all_annotations(self) -> dict[str, dict[str, Any]]:
        with self._read_lock:
            rows = self._read_conn.execute("SELECT flow_id, bookmarked, color FROM flow_annotations").fetchall()
        return {row["flow_id"]: {"bookmarked": bool(row["bookmarked"]),
                                  "annotation_color": row["color"]} for row in rows}

    def delete(self, flow_ids: Sequence[str]) -> int:
        """Remove flows by id. Returns how many rows went."""
        return self.delete_selection(flow_ids, [])

    def delete_by_prefix(
        self,
        *,
        host: str | None = None,
        port: int | None = None,
        port_is_null: bool = False,
        scheme: str | None = None,
        path_prefix: str | None = None,
    ) -> int:
        """Remove everything under a host, or under a path on that host.

        What the site map's folders stand for. Deleting a subtree one id
        at a time would mean shipping thousands of ids to say something
        the database can work out itself.
        """
        if not any((host, port is not None, port_is_null, scheme, path_prefix)):
            # Refuse to read an empty filter as "everything": clear() is
            # the way to do that, and it is not reached by accident.
            return 0
        return self.delete_selection([], [(host, port, port_is_null, scheme, path_prefix)])

    def delete_selection(
        self,
        flow_ids: Sequence[str],
        subtrees: Sequence[tuple[str | None, int | None, bool, str | None, str | None]],
    ) -> int:
        """Delete mixed request and folder selections in one transaction.

        A parent folder and its selected child can overlap; row counts only
        include rows actually deleted. IDs are batched for SQLite's bind limit.
        """
        if not flow_ids and not subtrees:
            return 0
        deleted = 0
        with self._lock:
            with self._conn:
                for offset in range(0, len(flow_ids), 500):
                    batch = flow_ids[offset : offset + 500]
                    placeholders = ", ".join("?" for _ in batch)
                    cursor = self._conn.execute(
                        f"DELETE FROM flows WHERE id IN ({placeholders})", batch
                    )
                    deleted += cursor.rowcount
                for host, port, port_is_null, scheme, path_prefix in subtrees:
                    clauses: list[str] = []
                    params: list[Any] = []
                    if host:
                        clauses.append("host = ?")
                        params.append(host)
                    if port_is_null:
                        clauses.append("port IS NULL")
                    elif port is not None:
                        clauses.append("port = ?")
                        params.append(port)
                    if scheme:
                        clauses.append("scheme = ?")
                        params.append(scheme)
                    if path_prefix:
                        # Binary range preserves path case and treats %, _
                        # and backslash as ordinary characters.
                        low, high = _folder_bounds(path_prefix)
                        clauses.append("(path = ? OR (path >= ? AND path < ?))")
                        params.extend([path_prefix, low, high])
                    if not clauses:
                        raise ValueError("empty subtree cannot be deleted")
                    cursor = self._conn.execute(
                        f"DELETE FROM flows WHERE {' AND '.join(clauses)}", params
                    )
                    deleted += cursor.rowcount
        return deleted

    def _vacuum_space(self, conn: sqlite3.Connection) -> tuple[int, int | None]:
        page_size = int(conn.execute("PRAGMA page_size").fetchone()[0])
        pages = int(conn.execute("PRAGMA page_count").fetchone()[0])
        free = int(conn.execute("PRAGMA freelist_count").fetchone()[0])
        live_bytes = (pages - free) * page_size
        if self.path == ":memory:":
            return live_bytes, None
        database_dir = Path(self.path).resolve().parent
        temp_dir = Path(os.environ.get("SQLITE_TMPDIR") or tempfile.gettempdir())
        if not temp_dir.is_dir():
            temp_dir = Path(tempfile.gettempdir())
        available = min(shutil.disk_usage(database_dir).free, shutil.disk_usage(temp_dir).free)
        return live_bytes, available

    def _require_vacuum_space(self) -> int:
        live_bytes, available = self._vacuum_space(self._conn)
        # VACUUM creates a rebuilt copy and writes it back via the WAL.
        if available is not None and available < 2 * live_bytes:
            raise OSError(
                f"Database compaction needs about {2 * live_bytes / 1024**3:.2f} GiB free"
                f" ({available / 1024**3:.2f} GiB available)"
            )
        return live_bytes

    def _compact_checkpoint(self) -> None:
        busy, _, _ = self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if busy:
            raise sqlite3.OperationalError("a database reader is keeping the write-ahead log open")

    def reclaim_space(self, on_phase: Callable[..., None] | None = None) -> None:
        """Hand freed pages back to the filesystem.

        Deleting rows only marks pages reusable, so the file does not
        shrink, and saving space is the whole reason for deleting.

        The checkpoint is not optional. In WAL mode the vacuum's own
        writes land in the -wal file and the main database keeps its old
        size until something moves them across, so vacuuming alone left
        the file exactly as large as before.
        """
        with self._lock:
            self._require_vacuum_space()
            # FTS5 keeps deleted document text in old index segments until
            # they are merged. VACUUM alone cannot reclaim those pages.
            if on_phase:
                on_phase("optimizing")
            with self._conn:
                self._conn.execute("INSERT INTO flow_search(flow_search) VALUES ('optimize')")
            # Start the VACUUM with an empty log. Its rebuilt file is then
            # the only thing the log grows by, which is what progress reads.
            self._compact_checkpoint()
            live_bytes = self._require_vacuum_space()
            if on_phase:
                on_phase("vacuuming", live_bytes=live_bytes)
            self._conn.execute("VACUUM")
            if on_phase:
                on_phase("checkpointing")
            self._compact_checkpoint()

    def preview_response_cleanup(
        self, filters: BodyCleanupFilter,
    ) -> tuple[BodyCleanupPreview, int, int | None]:
        if self.path == ":memory:":
            with self._lock:
                preview = preview_bodies(self._conn, filters)
                live, available = self._vacuum_space(self._conn)
        else:
            # A multi-gigabyte preview can take seconds. Use its own read
            # snapshot so flow details, status, and capture keep running.
            uri = Path(self.path).resolve().as_uri() + "?mode=ro"
            with contextlib.closing(sqlite3.connect(uri, uri=True)) as conn, conn:
                conn.execute("BEGIN")
                preview = preview_bodies(conn, filters)
                live, available = self._vacuum_space(conn)
        return preview, 2 * live, available

    def remove_response_bodies(
        self, filters: BodyCleanupFilter, expected_token: str, expected_flows: int,
        on_progress: Callable[[int], None], *, check_compaction_space: bool,
    ) -> BodyCleanupPreview:
        rowids = array("q")
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            if check_compaction_space:
                self._require_vacuum_space()
            # Bind the destructive step to the exact previewed set. Counts
            # alone miss a captured flow replacing another between requests.
            preview = preview_bodies(self._conn, filters, rowids)
            if preview.token != expected_token or preview.flows != expected_flows:
                raise ValueError("capture changed; refresh the cleanup preview")
            for start in range(0, len(rowids), COMPACT_DELETE_BATCH_SIZE):
                batch = rowids[start:start + COMPACT_DELETE_BATCH_SIZE]
                marks = ",".join("?" for _ in batch)
                self._conn.execute(
                    "UPDATE flows SET response_body = NULL, response_body_id = NULL,"
                    " response_body_omitted = 1, response_body_removed = 1"
                    f" WHERE rowid IN ({marks})",
                    batch,
                )
                on_progress(start + len(batch))
        return preview

    def compact_overview(self) -> dict[str, Any]:
        """Disk use and captured sites for a project cleanup preview.

        Content bytes count each flow's bodies, headers and snapshots.
        Shared bodies may have references on several sites, so use this to
        rank sites and measure reclaimed disk space after compaction.
        """
        with self._read_lock:
            rows = self._read_conn.execute(
                "SELECT scheme, host, port, COUNT(*) AS flows,"
                " SUM(COALESCE(length(request_body), 0)"
                f" + COALESCE({_RESPONSE_BODY_SIZE}, 0)"
                " + COALESCE(length(CAST(request_headers AS BLOB)), 0)"
                " + COALESCE(length(CAST(response_headers AS BLOB)), 0)"
                " + COALESCE(length(CAST(request_original AS BLOB)), 0)"
                " + COALESCE(length(CAST(request_auto_modified AS BLOB)), 0))"
                " AS content_bytes"
                " FROM flows GROUP BY scheme, host, port"
                " ORDER BY content_bytes DESC, flows DESC"
            ).fetchall()
            page_size = int(self._read_conn.execute("PRAGMA page_size").fetchone()[0])
            free_pages = int(self._read_conn.execute("PRAGMA freelist_count").fetchone()[0])
            total_flows = int(self._read_conn.execute("SELECT flows FROM flow_totals").fetchone()[0])
            index_bodies = bool(self._read_conn.execute(SEARCH_INDEX_MODE_SQL).fetchone()[0])
        return {
            "db_bytes": self.project_size(),
            "reclaimable_bytes": page_size * free_pages,
            "total_flows": total_flows,
            "search_index_bodies": index_bodies,
            "sites": [dict(row) for row in rows],
        }

    def project_size(self) -> int:
        """Bytes currently occupied by the project database and its WAL."""
        if self.path == ":memory:":
            return 0
        total = 0
        for candidate in (Path(self.path), Path(f"{self.path}-wal")):
            try:
                total += candidate.stat().st_size
            except FileNotFoundError:
                # A checkpoint can remove the WAL between discovering and
                # measuring it. Treat that as zero instead of failing a
                # dashboard refresh.
                pass
        return total

    def delete_sites(
        self,
        sites: Sequence[tuple[str | None, str | None, int | None, int]],
        on_progress: Callable[[int, int], None] | None = None,
    ) -> int:
        """Delete exact sites only if their previewed counts still match."""
        if not sites:
            return 0
        total = sum(site[3] for site in sites)
        with self._lock:
            deleted = 0
            with self._conn:
                for scheme, host, port, expected in sites:
                    count = self._conn.execute(
                        "SELECT COUNT(*) FROM flows"
                        " WHERE scheme IS ? AND host IS ? AND port IS ?",
                        (scheme, host, port),
                    ).fetchone()[0]
                    if count != expected:
                        raise ValueError("capture changed; refresh the cleanup preview")
                for scheme, host, port, _ in sites:
                    while True:
                        rows = self._conn.execute(
                            "SELECT rowid FROM flows"
                            " WHERE scheme IS ? AND host IS ? AND port IS ?"
                            " LIMIT ?",
                            (scheme, host, port, COMPACT_DELETE_BATCH_SIZE),
                        ).fetchall()
                        if not rows:
                            break
                        placeholders = ",".join("?" for _ in rows)
                        cursor = self._conn.execute(
                            f"DELETE FROM flows WHERE rowid IN ({placeholders})",
                            [row[0] for row in rows],
                        )
                        deleted += cursor.rowcount
                        if on_progress:
                            on_progress(deleted, total)
            return deleted

    # --- reads ------------------------------------------------------------
    def get(self, flow_id: str) -> FlowRecord | None:
        with self._read_lock:
            row = self._read_conn.execute(
                f"SELECT {_SELECT_COLUMNS} FROM flows WHERE id = ?", (flow_id,)
            ).fetchone()
        return _row_to_record(row) if row else None

    def get_preview(
        self, flow_id: str, *, body_limit: int
    ) -> tuple[FlowRecord, dict[str, int | bool]] | None:
        """A detail record whose bodies never exceed ``body_limit`` bytes.

        The returned sizes describe bytes stored in the project, independently
        of the original on-wire size retained in ``request_size`` and
        ``response_size``.  This distinction matters for old partial captures
        and bodies deliberately omitted by the media-storage policy.
        """
        if isinstance(body_limit, bool) or not isinstance(body_limit, int) or body_limit < 0:
            raise ValueError("body_limit must be a non-negative integer")
        snapshot_limit = max(64 * 1024, body_limit * 2)
        with self._read_lock:
            row = self._read_conn.execute(
                f"SELECT {_PREVIEW_SELECT_COLUMNS} FROM flows WHERE id = :flow_id",
                {
                    "flow_id": flow_id,
                    "body_limit": body_limit,
                    "snapshot_limit": snapshot_limit,
                },
            ).fetchone()
        if row is None:
            return None
        record = _row_to_record(row)
        request_size = int(row["request_body_captured_size"] or 0)
        response_size = int(row["response_body_captured_size"] or 0)
        request_preview_size = len(record.request_body)
        response_preview_size = len(record.response_body or b"")
        return record, {
            "request_body_captured_size": request_size,
            "response_body_captured_size": response_size,
            "request_body_preview_size": request_preview_size,
            "response_body_preview_size": response_preview_size,
            "request_body_truncated": request_size > request_preview_size,
            "response_body_truncated": response_size > response_preview_size,
            "request_variants_truncated": bool(
                (row["request_original_size"] or 0) > snapshot_limit
                or (row["request_auto_modified_size"] or 0) > snapshot_limit
            ),
        }

    def get_request(self, flow_id: str) -> FlowRecord | None:
        """Load one editable request without ever selecting its response BLOB."""
        with self._read_lock:
            row = self._read_conn.execute(
                f"SELECT {_REQUEST_SELECT_COLUMNS} FROM flows WHERE id = ?",
                (flow_id,),
            ).fetchone()
        return _row_to_record(row) if row else None

    def body_size(self, flow_id: str, side: str) -> int | None:
        if side not in {"request", "response"}:
            raise ValueError("side must be request or response")
        size_sql = _RESPONSE_BODY_SIZE if side == "response" else "length(request_body)"
        with self._read_lock:
            row = self._read_conn.execute(
                f"SELECT {size_sql} FROM flows WHERE id = ?", (flow_id,)
            ).fetchone()
        return int(row[0] or 0) if row is not None else None

    def get_body_chunk(
        self, flow_id: str, side: str, *, offset: int, limit: int
    ) -> tuple[bytes | None, int, list[tuple[str, str]], bool] | None:
        """Read one raw body window without materialising the whole BLOB."""
        if side not in {"request", "response"}:
            raise ValueError("side must be request or response")
        if any(isinstance(value, bool) or not isinstance(value, int) or value < 0
               for value in (offset, limit)):
            raise ValueError("offset and limit must be non-negative integers")
        part = "substr({body}, :start, :limit)"
        if side == "response":
            part_sql, size_sql = response_body_sql(part), _RESPONSE_BODY_SIZE
        else:
            part_sql, size_sql = part.format(body="request_body"), "length(request_body)"
        with self._read_lock:
            row = self._read_conn.execute(
                f"SELECT {part_sql}, {size_sql},"
                f" {side}_headers, {side}_body_omitted"
                " FROM flows WHERE id = :flow_id",
                {"start": offset + 1, "limit": limit, "flow_id": flow_id},
            ).fetchone()
        if row is None:
            return None
        return (
            # SQLite returns NULL for substr(zeroblob, ...), including a
            # stored zero-length BLOB.  length() still distinguishes that
            # valid empty body (0) from a missing body (NULL).
            bytes(row[0] or b"") if row[1] is not None else None,
            int(row[1] or 0),
            _load_headers(row[2]) or [],
            bool(row[3]),
        )

    def list_ids(self, *, limit: int) -> List[str]:
        """Flow ids in history order, newest first, without loading bodies."""
        with self._read_lock:
            rows = self._read_conn.execute(
                "SELECT id FROM flows ORDER BY started_at DESC, rowid DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [row[0] for row in rows]

    def get_many(self, flow_ids: Sequence[str]) -> List[FlowRecord]:
        """Records for these ids, in the given order; deleted ones are skipped."""
        if not flow_ids:
            return []
        marks = ",".join("?" * len(flow_ids))
        with self._read_lock:
            rows = self._read_conn.execute(
                f"SELECT {_SELECT_COLUMNS} FROM flows WHERE id IN ({marks})", tuple(flow_ids)
            ).fetchall()
        found = {record.id: record for record in map(_row_to_record, rows)}
        return [found[flow_id] for flow_id in flow_ids if flow_id in found]

    def get_body_bytes(self, flow_id: str, side: str) -> bytes | None:
        if side not in {"request", "response"}:
            raise ValueError("side must be request or response")
        body_sql = _RESPONSE_BODY if side == "response" else "request_body"
        with self._read_lock:
            row = self._read_conn.execute(
                f"SELECT {body_sql}, {side}_body_omitted FROM flows WHERE id = ?", (flow_id,)
            ).fetchone()
        return bytes(row[0]) if row is not None and row[0] is not None and not row[1] else None

    def captured_stylesheet(
        self, flow_id: str, url: str, *, max_bytes: int
    ) -> tuple[bytes, list[tuple[str, str]], str] | None:
        """Read the complete captured GET closest to the page at this exact URL."""
        try:
            parts = urlsplit(url)
            default_port = {"http": 80, "https": 443}.get(parts.scheme)
            port = parts.port if parts.port is not None else default_port
        except ValueError:
            return None
        if default_port is None or not parts.hostname or parts.username is not None:
            return None
        with self._read_lock:
            row = self._read_conn.execute(
                f"SELECT {_RESPONSE_BODY}, flows.response_headers, flows.response_mime FROM flows"
                " JOIN flows AS page ON page.id = ?"
                " WHERE flows.scheme = ? AND flows.host = ? AND (flows.port IS ? OR flows.port IS ?)"
                " AND flows.path = ? AND COALESCE(flows.query, '') = ?"
                " AND flows.type = 'http' AND flows.method = 'GET'"
                " AND flows.status_code BETWEEN 200 AND 299 AND flows.status_code != 206"
                " AND NOT flows.response_body_omitted"
                f" AND {_RESPONSE_BODY_SIZE} BETWEEN MAX(1, COALESCE(flows.response_size, 0)) AND ?"
                " ORDER BY ABS(flows.started_at - page.started_at) ASC NULLS LAST,"
                " flows.started_at DESC, flows.rowid DESC LIMIT 1",
                (flow_id, parts.scheme, parts.hostname, port, None if port == default_port else port,
                 parts.path or "/", parts.query, max_bytes),
            ).fetchone()
        if row is None:
            return None
        return row[0], _load_headers(row[1]) or [], row[2] or ""

    def page_charset(self, url: str) -> str | None:
        """The charset of the most recent response captured for this URL.

        Browsers encode a submitted form in the charset of the page that
        holds it, so this is what the Inspector asks about a Referer.
        None when the page was not captured or says nothing either way.
        """
        try:
            parts = urlsplit(url)
            port = parts.port or {"http": 80, "https": 443}.get(parts.scheme)
        except ValueError:
            return None
        if not parts.hostname:
            return None
        with self._read_lock:
            # The exact page first, then the same path with another query.
            row = self._read_conn.execute(
                f"SELECT response_headers, {_RESPONSE_BODY}, response_body_omitted FROM flows"
                " WHERE scheme = ? AND host = ? AND port IS ? AND path = ?"
                " AND response_headers IS NOT NULL"
                " ORDER BY (COALESCE(query, '') = ?) DESC, started_at DESC LIMIT 1",
                (parts.scheme, parts.hostname, port, parts.path or "/", parts.query),
            ).fetchone()
        if row is None:
            return None
        headers = _load_headers(row[0])
        body = None if row[2] else row[1]
        # The page is attacker-controlled and only its charset is wanted, so
        # a compression bomb must not expand here either.
        display, _, _, _ = body_for_display(
            headers, body, enabled=True, max_output_bytes=CHARSET_SNIFF_BYTES
        )
        content_type = _content_type(headers)
        found = charset.charset_of(content_type, display)
        declared = charset.charset_from_headers(content_type) is not None
        if declared or found != charset.DEFAULT_CHARSET:
            return found
        if display and not display.isascii():
            # Undeclared, but the page itself is valid UTF-8 text.
            try:
                display.decode(charset.DEFAULT_CHARSET)
            except UnicodeDecodeError:
                return None
            return found
        return None

    def list(
        self,
        *,
        limit: int = 100,
        offset: int = 0,
        host: str | None = None,
        method: str | None = None,
        status_code: int | None = None,
        search: str | None = None,
        methods: Sequence[str] | None = None,
        status_classes: Sequence[int] | None = None,
        extensions: Sequence[str] | None = None,
        exclude_extensions: Sequence[str] | None = None,
    ) -> List[FlowRecord]:
        request_number = _request_number_search(search)
        if request_number is not None:
            search = None
        where, params = self._flow_filters(
            request_number=request_number,
            host=host, method=method, status_code=status_code, search=search,
            methods=methods, status_classes=status_classes,
            extensions=extensions, exclude_extensions=exclude_extensions,
        )
        with self._read_lock:
            rows = self._read_conn.execute(
                f"SELECT {_SELECT_COLUMNS} FROM flows {where}"
                " ORDER BY started_at DESC, rowid DESC LIMIT ? OFFSET ?",
                (*params, limit, offset),
            ).fetchall()
        return [_row_to_record(row) for row in rows]

    @staticmethod
    def _flow_filters(
        *, host: str | None = None, method: str | None = None,
        status_code: int | None = None, search: str | None = None,
        request_number: int | None = None,
        methods: Sequence[str] | None = None,
        status_classes: Sequence[int] | None = None,
        extensions: Sequence[str] | None = None,
        exclude_extensions: Sequence[str] | None = None,
        exclude_sources: Sequence[str] | None = None,
        bookmarked_only: bool = False, annotation_color: str | None = None,
    ) -> tuple[str, List[Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if host:
            clauses.append("host LIKE ? ESCAPE '\\'")
            params.append(f"%{_like_literal(host)}%")
        if method:
            clauses.append("method = ?")
            params.append(method.upper())
        if methods:
            # A list rather than one value, so the filter can be a set of
            # checkboxes instead of a single choice.
            placeholders = ", ".join("?" for _ in methods)
            clauses.append(f"method IN ({placeholders})")
            params.extend(m.upper() for m in methods)
        if status_code is not None:
            clauses.append("status_code = ?")
            params.append(status_code)
        if status_classes:
            # By class, because 2xx is the useful unit, not 204 vs 200.
            # A flow with no response yet is kept out rather than falling
            # into whichever class happens to be selected.
            ranges = " OR ".join(
                "(status_code >= ? AND status_code < ?)" for _ in status_classes
            )
            clauses.append(f"({ranges})")
            for cls in status_classes:
                params.extend([cls * 100, cls * 100 + 100])
        if extensions:
            # The query string lives in its own column, so matching the
            # end of the path is exact rather than a guess.
            matches = " OR ".join("lower(path) LIKE ? ESCAPE '\\'" for _ in extensions)
            clauses.append(f"({matches})")
            params.extend(f"%.{_like_literal(ext.lower().lstrip('.'))}" for ext in extensions)
        if exclude_extensions:
            for ext in exclude_extensions:
                clauses.append("(path IS NULL OR lower(path) NOT LIKE ? ESCAPE '\\')")
                params.append(f"%.{_like_literal(ext.lower().lstrip('.'))}")
        if exclude_sources:
            # Rows stored before the source column existed read as proxy.
            placeholders = ", ".join("?" for _ in exclude_sources)
            clauses.append(f"COALESCE(source, 'proxy') NOT IN ({placeholders})")
            params.extend(exclude_sources)
        if request_number is not None:
            # Rows from before schema 16 have no stored number; theirs is the
            # rowid. The subquery uses the unique index on flows.
            clauses.append(
                "(rowid IN (SELECT rowid FROM flows WHERE request_number = ?)"
                " OR (request_number IS NULL AND rowid = ?))"
            )
            params.extend([request_number, request_number])
        if search:
            clauses.append("rowid IN (SELECT rowid FROM flow_search WHERE text GLOB ?)")
            params.append(f"*{_glob_literal(search.casefold())}*")
        if bookmarked_only:
            clauses.append("EXISTS (SELECT 1 FROM flow_annotations WHERE flow_id = flows.id AND bookmarked = 1)")
        if annotation_color:
            clauses.append("EXISTS (SELECT 1 FROM flow_annotations WHERE flow_id = flows.id AND color = ?)")
            params.append(annotation_color)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        return where, params

    @contextlib.contextmanager
    def _history_reader(
        self,
        scope_predicate: Callable[[str | None, str | None, int | None, str | None], bool] | None,
        cancel_event: threading.Event | None = None,
    ) -> Iterator[sqlite3.Connection]:
        # A disconnected request must leave the queue as well as stop active
        # SQL. Never interrupt the shared connection from another thread:
        # it might already be serving a different client by then.
        while not self._history_lock.acquire(timeout=0.05):
            if cancel_event is not None and cancel_event.is_set():
                raise HistoryQueryCancelled
        try:
            if cancel_event is not None and cancel_event.is_set():
                raise HistoryQueryCancelled
            if scope_predicate is not None:
                self._history_conn.create_function(
                    "lanius_history_scope", 4,
                    lambda scheme, host, port, path: int(scope_predicate(scheme, host, port, path)),
                )
            try:
                if cancel_event is not None:
                    self._history_conn.set_progress_handler(cancel_event.is_set, 1000)
                yield self._history_conn
            except sqlite3.OperationalError as exc:
                if cancel_event is not None and cancel_event.is_set():
                    raise HistoryQueryCancelled from exc
                raise
            finally:
                if cancel_event is not None:
                    self._history_conn.set_progress_handler(None, 0)
                # Do not retain the engine or reuse a previous request's scope.
                if scope_predicate is not None:
                    self._history_conn.create_function("lanius_history_scope", 4, None)
        finally:
            self._history_lock.release()

    def page_summaries(
        self, *, limit: int = 200, offset: int = 0,
        cancel_event: threading.Event | None = None,
        anchor: int | None = None,
        cursor: str | None = None,
        sort_by: str = "started_at", sort_desc: bool = True,
        scope_predicate: Callable[[str | None, str | None, int | None, str | None], bool] | None = None,
        host: str | None = None, method: str | None = None,
        status_code: int | None = None, search: str | None = None,
        search_bodies: bool = False,
        methods: Sequence[str] | None = None,
        status_classes: Sequence[int] | None = None,
        extensions: Sequence[str] | None = None,
        exclude_extensions: Sequence[str] | None = None,
        exclude_sources: Sequence[str] | None = None,
        bookmarked_only: bool = False, annotation_color: str | None = None,
    ) -> dict[str, Any]:
        """A bounded page over small history rows, with opt-in body scanning.

        Scope rules may depend on arbitrary paths. Evaluate them before SQL
        pagination and before reading text in the bounded search probe.
        """
        if cursor is not None and offset:
            raise ValueError("cursor and offset cannot be combined")
        if annotation_color is not None and annotation_color not in ANNOTATION_COLORS:
            raise ValueError("invalid annotation color")
        sort_columns = {
            "request_number": "COALESCE(request_number, flows.rowid)",
            "started_at": "started_at", "method": "method", "host": "host",
            "url": "path || COALESCE('?' || query, '')", "status_code": "status_code",
            "modified": "modified", "response_size": "response_size",
            "duration_ms": "duration_ms",
        }
        if sort_by not in sort_columns:
            raise ValueError("invalid history sort column")
        default_sort = sort_by == "started_at" and sort_desc
        if cursor is not None and not default_sort:
            raise ValueError("cursor is only available for newest-first history")
        direction = "DESC" if sort_desc else "ASC"
        order = f"{sort_columns[sort_by]} {direction}, flows.rowid {direction}"
        request_number = _request_number_search(search)
        if request_number is not None:
            search = None
        scan_bodies = search_bodies and bool(search)
        # One/two-character terms have no trigram postings. In newest-first
        # order, scan text by history row and stop as soon as the page is full
        # instead of materializing matches across the entire project.
        folded_search = (search or "").casefold()
        ordered_text_scan = not scan_bodies and 0 < len(folded_search) < 3 and default_sort
        where, params = self._flow_filters(
            host=host, method=method, status_code=status_code,
            search=None if ordered_text_scan or scan_bodies else search,
            request_number=request_number,
            methods=methods, status_classes=status_classes,
            extensions=extensions, exclude_extensions=exclude_extensions,
            exclude_sources=exclude_sources,
            bookmarked_only=bookmarked_only, annotation_color=annotation_color,
        )
        scope_sql = "lanius_history_scope(scheme, host, port, path) = 1"
        with self._history_reader(scope_predicate, cancel_event) as conn:
            if anchor is None:
                anchor = int(conn.execute(
                    "SELECT COALESCE(MAX(rowid), 0) FROM flow_history"
                ).fetchone()[0])
            where = f"{where} {'AND' if where else 'WHERE'} rowid <= ?"
            params.append(anchor)
            if scope_predicate is not None:
                where += f" AND {scope_sql}"
            if cursor is not None:
                cursor_sql, cursor_params = _cursor_filter(cursor)
                where += f" AND {cursor_sql}"
                params.extend(cursor_params)
            if scan_bodies:
                # Resolve one filtered history row at a time. Keep payloads
                # bounded just as in the full index, and allow the history
                # reader's progress handler to stop a disconnected scan.
                where += (" AND EXISTS (SELECT 1 FROM flows AS captured"
                          f" WHERE captured.rowid = flows.rowid AND instr({search_expression('captured')}, ?) > 0)")
                params.append(folded_search)
            elif ordered_text_scan:
                where += (" AND EXISTS (SELECT 1 FROM flow_search AS hit"
                          " WHERE hit.rowid = flows.rowid AND instr(hit.text, ?) > 0)")
                params.append(folded_search)
            # A common search term can match millions of rows. Probe a
            # bounded slice in display order first, so the first few pages do
            # not materialize every matching FTS rowid. If the slice does
            # not prove has_more, the complete index query below decides.
            needed = offset + limit + 1
            probe_search = bool(search) and not (scan_bodies or ordered_text_scan) and needed <= 1000
            if probe_search and search:
                candidate = candidate_query(folded_search)
                if candidate is not None:
                    # MATCH reads postings without loading stored HTTP text.
                    # Skip the body-heavy recent probe for rare/absent terms,
                    # even in the default order. This is only a candidate
                    # count; instr/GLOB below still decide literal matches.
                    probe_search = conn.execute(
                        "SELECT 1 FROM flow_search WHERE flow_search MATCH ? LIMIT 1 OFFSET ?",
                        (candidate, needed - 1),
                    ).fetchone() is not None
                elif scope_predicate is not None or not default_sort:
                    # Short terms have no trigram. Avoid scanning all text
                    # just to decide whether to sort/scope a recent slice.
                    probe_search = False
            if probe_search and search:
                base_where, base_params = self._flow_filters(
                    host=host, method=method, status_code=status_code,
                    methods=methods, status_classes=status_classes,
                    extensions=extensions,
                    exclude_extensions=exclude_extensions,
                    exclude_sources=exclude_sources,
                    bookmarked_only=bookmarked_only, annotation_color=annotation_color,
                )
                base_where = (
                    f"{base_where} {'AND' if base_where else 'WHERE'} rowid <= ?"
                )
                if scope_predicate is not None:
                    base_where += f" AND {scope_sql}"
                if cursor is not None:
                    base_where += f" AND {cursor_sql}"
                probe = max(needed, 300)
                recent = conn.execute(
                    "WITH recent AS MATERIALIZED ("
                    f" SELECT rowid FROM flow_history AS flows {base_where}"
                    f" ORDER BY {order} LIMIT ?)"
                    f" SELECT {_SUMMARY_COLUMNS} FROM flow_history AS flows"
                    " JOIN recent ON flows.rowid = recent.rowid"
                    " WHERE EXISTS (SELECT 1 FROM flow_search AS hit"
                    " WHERE hit.rowid = flows.rowid AND instr(hit.text, ?) > 0)"
                    f" ORDER BY {order} LIMIT ?",
                    (*base_params, anchor,
                     *(cursor_params if cursor is not None else []), probe,
                     search.casefold(), needed),
                ).fetchall()
                if len(recent) == needed:
                    return {
                        "items": [_summary_row(row) for row in recent[offset:offset + limit]],
                        "has_more": True, "anchor": anchor,
                        "next_cursor": _history_cursor(recent[offset + limit - 1]) if default_sort else None,
                    }
            rows = conn.execute(
                f"SELECT {_SUMMARY_COLUMNS} FROM flow_history AS flows {where}"
                f" ORDER BY {order} LIMIT ? OFFSET ?",
                (*params, limit + 1, offset),
            ).fetchall()
            return {"items": [_summary_row(row) for row in rows[:limit]],
                    "has_more": len(rows) > limit, "anchor": anchor,
                    "next_cursor": (_history_cursor(rows[limit - 1])
                    if len(rows) >= limit else (_history_cursor(rows[-1]) if rows else None))
                    if default_sort else None}

    def count(self) -> int:
        with self._read_lock:
            return int(self._read_conn.execute("SELECT flows FROM flow_totals").fetchone()[0])

    # --- WebSocket history ------------------------------------------------
    def append_websocket_message(self, item: dict[str, Any], content: bytes) -> int:
        """Commit raw message bytes before announcing the live event."""
        with self._lock:
            cursor = self._conn.execute(
                """INSERT INTO websocket_messages
                (id, connection_id, host, path, from_client, is_text, timestamp,
                 content, injected, dropped, paused, protocol)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (item["id"], item["connection_id"], item["host"], item["path"],
                 int(item["from_client"]), int(item["is_text"]), item["timestamp"],
                 content, int(item["injected"]), int(item["dropped"]), int(item["paused"]),
                 item.get("protocol")),
            )
            self._conn.commit()
            return int(cursor.lastrowid or 0)

    def update_websocket_message(
        self, message_id: str, content: bytes, *, dropped: bool
    ) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE websocket_messages SET content = ?, dropped = ?, paused = 0 WHERE id = ?",
                (content, int(dropped), message_id),
            )
            self._conn.commit()

    def page_websocket_messages(
        self, *, limit: int = 200, before: int | None = None, query: str = ""
    ) -> dict[str, Any]:
        from ..addons.websocket_proxy import _encoded

        conditions = []
        params: list[Any] = []
        if before is not None:
            conditions.append("seq < ?")
            params.append(before)
        if query:
            fields = ("host", "path", "protocol", "CAST(content AS TEXT)")
            conditions.append("(" + " OR ".join(
                f"instr(lower({field}), lower(?)) > 0" for field in fields
            ) + ")")
            params.extend([query] * len(fields))
        where = " WHERE " + " AND ".join(conditions) if conditions else ""
        with self._read_lock:
            rows = self._read_conn.execute(
                "SELECT * FROM websocket_messages" + where + " ORDER BY seq DESC LIMIT ?",
                (*params, limit + 1),
            ).fetchall()
        items = []
        for row in rows[:limit]:
            raw = bytes(row["content"])
            item = {key: row[key] for key in (
                "seq", "id", "connection_id", "host", "path", "timestamp", "protocol"
            )}
            item.update({key: bool(row[key]) for key in (
                "from_client", "is_text", "injected", "dropped", "paused"
            )})
            item.update({"size": len(raw), **_encoded(raw, item["is_text"])})
            items.append(item)
        return {
            "items": items,
            "has_more": len(rows) > limit,
            "next_before": items[-1]["seq"] if items else None,
        }

    def clear_websocket_messages(self) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM websocket_messages")
            self._conn.commit()

    def get_websocket_message_bytes(self, message_id: str) -> bytes | None:
        with self._read_lock:
            row = self._read_conn.execute(
                "SELECT content FROM websocket_messages WHERE id = ?", (message_id,)
            ).fetchone()
        return bytes(row[0]) if row is not None else None

    # --- scope rules (M4) -------------------------------------------------
    def list_scope_rules(self) -> List[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, kind, host, path, protocol, port, match_type, enabled"
                " FROM scope_rules ORDER BY id"
            ).fetchall()
        return [
            {
                "id": row["id"],
                "kind": row["kind"],
                "host": row["host"],
                "path": row["path"],
                "protocol": row["protocol"],
                "port": row["port"],
                "match_type": row["match_type"],
                "enabled": bool(row["enabled"]),
            }
            for row in rows
        ]

    def add_scope_rule(self, rule: dict[str, Any]) -> int:
        with self._lock:
            cursor = self._conn.execute(
                "INSERT INTO scope_rules (kind, host, path, protocol, port,"
                " match_type, enabled) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    rule["kind"],
                    rule["host"],
                    rule["path"],
                    rule["protocol"],
                    rule["port"],
                    rule["match_type"],
                    int(rule["enabled"]),
                ),
            )
            self._conn.commit()
            return int(cursor.lastrowid or 0)

    def update_scope_rule(self, rule_id: int, changes: dict[str, Any]) -> bool:
        allowed = {
            "kind",
            "host",
            "path",
            "protocol",
            "port",
            "match_type",
            "enabled",
        }
        fields = {k: v for k, v in changes.items() if k in allowed}
        if not fields:
            return False
        assignments = ", ".join(f"{k} = ?" for k in fields)
        values: list[Any] = [
            int(v) if k == "enabled" else v for k, v in fields.items()
        ]
        values.append(rule_id)
        with self._lock:
            cursor = self._conn.execute(
                f"UPDATE scope_rules SET {assignments} WHERE id = ?", values
            )
            self._conn.commit()
            return cursor.rowcount > 0

    def delete_scope_rule(self, rule_id: int) -> bool:
        with self._lock:
            cursor = self._conn.execute(
                "DELETE FROM scope_rules WHERE id = ?", (rule_id,)
            )
            self._conn.commit()
            return cursor.rowcount > 0

    # --- settings ---------------------------------------------------------
    def get_setting(self, key: str, default: str | None = None) -> str | None:
        """Read committed settings without queueing behind a long write.

        Settings are read on the event loop (plugin watcher, request
        checks). Waiting there for the writer lock froze the whole API
        while a cleanup VACUUM held it for minutes. A thread already
        inside a write still reads through the writer, so it sees its
        own uncommitted changes.
        """
        read_conn = getattr(self, "_read_conn", None)
        if read_conn is None or read_conn is self._conn or self._lock._is_owned():  # type: ignore[attr-defined]
            with self._lock:
                row = self._conn.execute(
                    "SELECT value FROM settings WHERE key = ?", (key,)
                ).fetchone()
        else:
            with self._read_lock:
                row = read_conn.execute(
                    "SELECT value FROM settings WHERE key = ?", (key,)
                ).fetchone()
        return row["value"] if row else default

    def set_setting(self, key: str, value: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
                (key, value),
            )
            self._conn.commit()
            if key == MEDIA_BODY_LIMIT_SETTING:
                self.media_body_limit_mb = read_limit(value)

    def batch_settings(self, values: dict[str, str], delete: Sequence[str] = ()) -> None:
        """Commit related plugin values and removals as one transaction."""
        with self._lock, self._conn:
            self._conn.executemany(
                "DELETE FROM settings WHERE key = ?", ((key,) for key in delete),
            )
            self._conn.executemany(
                "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
                values.items(),
            )

    # --- observed public egress addresses -------------------------------
    def estimate_egress_ips(self, flow_ids: Sequence[str]) -> dict[str, str | None]:
        """Match saved observations to request times; never perform IP lookups.

        Use the upstream peer's address family and the latest observation at
        or before the request. Allow at most five minutes (the longest polling
        interval) after its last confirmation, including when recording stops.
        These are estimates: a target can use a different route than the observer.
        """
        estimates: dict[str, str | None] = dict.fromkeys(flow_ids)
        if not flow_ids:
            return estimates
        with self._read_lock:
            rows = self._read_conn.execute(
                "SELECT id, type, started_at, server_addr FROM flow_history WHERE id IN ("
                + ",".join("?" for _ in flow_ids) + ")", tuple(flow_ids),
            ).fetchall()
            times = [row["started_at"] for row in rows if row["started_at"] is not None]
            if not times:
                return estimates
            observations = self._read_conn.execute(
                "SELECT family, ip, first_seen_at, last_seen_at FROM egress_ip_observations "
                "WHERE first_seen_at <= ? AND last_seen_at >= ? ORDER BY first_seen_at, id",
                (max(times), min(times) - EGRESS_IP_ESTIMATE_GRACE_SECONDS),
            ).fetchall()
        for family in (4, 6):
            periods = [row for row in observations if row["family"] == family]
            starts = [row["first_seen_at"] for row in periods]
            for flow in rows:
                if flow["type"] != "http" or flow["started_at"] is None or not flow["server_addr"]:
                    continue
                try:
                    peer = ipaddress.ip_address(flow["server_addr"].rsplit(":", 1)[0].strip("[]"))
                except ValueError:
                    continue
                version = 4 if isinstance(peer, ipaddress.IPv6Address) and peer.ipv4_mapped else peer.version
                if version != family:
                    continue
                index = bisect_right(starts, flow["started_at"]) - 1
                if index >= 0 and flow["started_at"] <= periods[index]["last_seen_at"] + EGRESS_IP_ESTIMATE_GRACE_SECONDS:
                    estimates[flow["id"]] = periods[index]["ip"]
        return estimates

    def record_egress_ip_observation(
        self,
        *,
        family: int,
        ip: str,
        observed_at: float,
        observer_url: str,
    ) -> dict[str, Any]:
        """Extend the current IP period or create one when the IP changes."""
        with self._lock:
            previous = self._conn.execute(
                "SELECT * FROM egress_ip_observations WHERE family=? ORDER BY id DESC LIMIT 1",
                (family,),
            ).fetchone()
            if previous is not None and previous["ip"] == ip:
                self._conn.execute(
                    """UPDATE egress_ip_observations
                       SET last_seen_at=?, check_count=check_count+1, observer_url=?
                       WHERE id=?""",
                    (observed_at, observer_url, previous["id"]),
                )
                row_id = int(previous["id"])
            else:
                cursor = self._conn.execute(
                    """INSERT INTO egress_ip_observations
                       (family, ip, first_seen_at, last_seen_at, check_count, observer_url)
                       VALUES (?, ?, ?, ?, 1, ?)""",
                    (family, ip, observed_at, observed_at, observer_url),
                )
                row_id = int(cursor.lastrowid or 0)
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM egress_ip_observations WHERE id=?", (row_id,)
            ).fetchone()
        return dict(row)

    def list_egress_ip_observations(
        self, *, limit: int = 1000, family: int | None = None
    ) -> List[dict[str, Any]]:
        if family not in (None, 4, 6):
            raise ValueError("family must be 4 or 6")
        limit = max(1, min(int(limit), 100_000))
        with self._read_lock:
            if family is None:
                rows = self._read_conn.execute(
                    "SELECT * FROM egress_ip_observations ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            else:
                rows = self._read_conn.execute(
                    """SELECT * FROM egress_ip_observations
                       WHERE family=? ORDER BY id DESC LIMIT ?""",
                    (family, limit),
                ).fetchall()
        return [dict(row) for row in rows]

    def latest_egress_ip_observation(self, family: int) -> dict[str, Any] | None:
        with self._read_lock:
            row = self._read_conn.execute(
                "SELECT * FROM egress_ip_observations WHERE family=? ORDER BY id DESC LIMIT 1",
                (family,),
            ).fetchone()
        return dict(row) if row is not None else None

    def all_egress_ip_observations(self) -> List[dict[str, Any]]:
        with self._read_lock:
            rows = self._read_conn.execute(
                "SELECT * FROM egress_ip_observations ORDER BY id"
            ).fetchall()
        return [dict(row) for row in rows]

    # --- workspace (Replay/Decoder/Fuzzer state) ----------------------
    def save_fuzzer_run(self, run: dict[str, Any]) -> None:
        with self._lock:
            self._conn.execute(
                """INSERT INTO fuzzer_runs
                (id, mode, url, template, payload_sets, concurrency, delay, total,
                 status, started_at, finished_at, error, http_mode,
                 auto_content_length, use_host_header)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    status=excluded.status, finished_at=excluded.finished_at,
                    error=excluded.error""",
                (run["id"], run["mode"], run["url"], run["template"],
                 json.dumps(run["payload_sets"]), run["speed"]["concurrency"],
                 run["speed"]["delay"], run["total"], run["status"],
                 run["started_at"], run["finished_at"], run["error"], run.get("http_mode"),
                 int(run.get("auto_content_length", True)), int(run.get("use_host_header", False))),
            )
            self._conn.commit()

    def save_fuzzer_result(self, run_id: str, result: dict[str, Any]) -> None:
        with self._lock:
            self._conn.execute(
                """INSERT OR REPLACE INTO fuzzer_results
                (run_id, result_index, payloads, status_code, length,
                 duration_ms, error, flow_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (run_id, result["index"], json.dumps(result["payloads"]),
                 result["status_code"], result["length"], result["duration_ms"],
                 result["error"], result["flow_id"]),
            )
            self._conn.commit()

    def list_fuzzer_runs(self, *, include_results: bool = True) -> List[dict[str, Any]]:
        with self._read_lock:
            runs = self._read_conn.execute(
                """SELECT fuzzer_runs.*, COUNT(fuzzer_results.result_index) AS completed
                FROM fuzzer_runs LEFT JOIN fuzzer_results ON fuzzer_runs.id=fuzzer_results.run_id
                GROUP BY fuzzer_runs.id ORDER BY fuzzer_runs.started_at DESC"""
            ).fetchall()
            results = (self._read_conn.execute(
                "SELECT * FROM fuzzer_results ORDER BY run_id, result_index"
            ).fetchall() if include_results else [])
        by_id: dict[str, list[dict[str, Any]]] = {}
        for row in results:
            by_id.setdefault(row["run_id"], []).append({
                "index": row["result_index"],
                "payloads": json.loads(row["payloads"]),
                "status_code": row["status_code"],
                "length": row["length"],
                "duration_ms": row["duration_ms"],
                "error": row["error"],
                "flow_id": row["flow_id"],
            })
        return [{
            "id": row["id"], "mode": row["mode"], "url": row["url"],
            "template": row["template"], "http_mode": row["http_mode"],
            "auto_content_length": bool(row["auto_content_length"]),
            "use_host_header": bool(row["use_host_header"]),
            "payload_sets": json.loads(row["payload_sets"]),
            "speed": {"concurrency": row["concurrency"], "delay": row["delay"]},
            "total": row["total"], "status": row["status"],
            "completed": row["completed"],
            "started_at": row["started_at"], "finished_at": row["finished_at"],
            "error": row["error"], "results": by_id.get(row["id"], []),
        } for row in runs]

    def get_fuzzer_results(self, run_id: str) -> List[dict[str, Any]]:
        """Load one run's results only when its detail view is opened."""
        with self._read_lock:
            rows = self._read_conn.execute(
                "SELECT * FROM fuzzer_results WHERE run_id=? ORDER BY result_index",
                (run_id,),
            ).fetchall()
        return [{
            "index": row["result_index"], "payloads": json.loads(row["payloads"]),
            "status_code": row["status_code"], "length": row["length"],
            "duration_ms": row["duration_ms"], "error": row["error"],
            "flow_id": row["flow_id"],
        } for row in rows]

    def interrupt_fuzzer_runs(self) -> None:
        with self._lock:
            self._conn.execute(
                """UPDATE fuzzer_runs SET status='stopped', finished_at=?
                WHERE status IN ('pending', 'running')""",
                (time.time(),),
            )
            self._conn.commit()

    def get_workspace(self, key: str) -> Any | None:
        """Saved workspace state, or None if this key was never written."""
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM workspace WHERE key = ?", (key,)
            ).fetchone()
        if row is None:
            return None
        try:
            return json.loads(row["value"])
        except json.JSONDecodeError:
            # Corrupt state must not stop the app from opening.
            logger.warning("discarding unreadable workspace entry %r", key)
            return None

    def set_workspace(self, key: str, value: Any) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO workspace (key, value, updated_at)"
                " VALUES (?, ?, ?)",
                (key, json.dumps(value), time.time()),
            )
            self._conn.commit()

    def all_workspace(self) -> dict[str, Any]:
        """Everything saved, for export."""
        with self._lock:
            rows = self._conn.execute("SELECT key, value FROM workspace").fetchall()
        out: dict[str, Any] = {}
        for row in rows:
            try:
                out[row["key"]] = json.loads(row["value"])
            except json.JSONDecodeError:
                continue
        return out

    def clear_workspace(self) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM workspace")
            self._conn.commit()

    def all_settings(self) -> dict[str, str]:
        with self._lock:
            rows = self._conn.execute("SELECT key, value FROM settings").fetchall()
        return {row["key"]: row["value"] for row in rows}

    def import_settings_subset(
        self,
        *,
        scope: List[dict[str, Any]] | None,
        settings: dict[str, str],
    ) -> dict[str, int]:
        """Apply settings translated from an external tool.

        Unlike a native Lanius settings export, an external file has no
        workspace, issue, Fuzzer, or observation data to replace.  Updating
        only the represented categories also keeps the conversion allowlist
        from turning absent Burp fields into destructive defaults.
        """

        with self._lock:
            with self._conn:
                if scope is not None:
                    self._conn.execute("DELETE FROM scope_rules")
                    for rule in scope:
                        self._conn.execute(
                            "INSERT INTO scope_rules (kind, host, path, protocol,"
                            " port, match_type, enabled) VALUES (?, ?, ?, ?, ?, ?, ?)",
                            (
                                rule.get("kind", "include"),
                                rule.get("host", "*"),
                                rule.get("path", "*"),
                                rule.get("protocol", "any"),
                                rule.get("port"),
                                rule.get("match_type", "glob"),
                                int(bool(rule.get("enabled", True))),
                            ),
                        )
                for key, value in settings.items():
                    self._conn.execute(
                        "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
                        (key, value),
                    )
            self.media_body_limit_mb = read_limit(self.get_setting(MEDIA_BODY_LIMIT_SETTING))

        return {
            "scope": len(scope) if scope is not None else 0,
            "workspace": 0,
            "settings": len(settings),
            "flows": 0,
            "issues": 0,
            "egress_ip_observations": 0,
        }

    def import_project(self, data: dict[str, Any]) -> dict[str, int]:
        """Replace the open project with an exported one.

        Everything happens in one transaction: a half-imported project
        would be worse than a failed import.
        """
        scope = data.get("scope") or []
        workspace = data.get("workspace") or {}
        settings = data.get("settings") or {}
        index_bodies = data.get("search_index_bodies")
        if "search_index_bodies" in data and not isinstance(index_bodies, bool):
            raise ValueError("search_index_bodies must be a boolean")
        flows = data.get("flows", [])
        if not isinstance(flows, list):
            raise ValueError("project flows must be a list")
        issues = data.get("issues") or []
        fuzzer_runs = data.get("fuzzer_runs") or []
        egress_ip_observations = data.get("egress_ip_observations") or []

        imported_flows = 0
        imported_issues = 0
        with self._lock:
            with self._conn:  # transaction
                self._conn.execute("DELETE FROM scope_rules")
                self._conn.execute("DELETE FROM workspace")
                self._conn.execute("DELETE FROM issues")
                self._conn.execute("DELETE FROM fuzzer_results")
                self._conn.execute("DELETE FROM fuzzer_runs")
                self._conn.execute("DELETE FROM egress_ip_observations")
                if "flows" in data:
                    self._conn.execute("DELETE FROM websocket_messages")
                    self._conn.execute("DELETE FROM flows")
                    self._conn.execute(
                        "UPDATE flow_request_sequence SET next_value = 1 WHERE singleton = 1"
                    )
                if isinstance(index_bodies, bool):
                    self._set_search_index_bodies(index_bodies)

                for rule in scope:
                    self._conn.execute(
                        "INSERT INTO scope_rules (kind, host, path, protocol,"
                        " port, match_type, enabled) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (
                            rule.get("kind", "include"),
                            rule.get("host", "*"),
                            rule.get("path", "*"),
                            rule.get("protocol", "any"),
                            rule.get("port"),
                            rule.get("match_type", "glob"),
                            int(bool(rule.get("enabled", True))),
                        ),
                    )
                now = time.time()
                for key, value in workspace.items():
                    self._conn.execute(
                        "INSERT OR REPLACE INTO workspace (key, value, updated_at)"
                        " VALUES (?, ?, ?)",
                        (key, json.dumps(value), now),
                    )
                for run in fuzzer_runs:
                    speed = run.get("speed") or {}
                    self._conn.execute(
                        """INSERT INTO fuzzer_runs
                        (id, mode, url, template, payload_sets, concurrency, delay,
                         total, status, started_at, finished_at, error, http_mode,
                         auto_content_length, use_host_header)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (run["id"], run["mode"], run["url"], run["template"],
                         json.dumps(run.get("payload_sets", [])), speed.get("concurrency", 5),
                         speed.get("delay", 0), run["total"], run["status"],
                         run["started_at"], run.get("finished_at"), run.get("error"), run.get("http_mode"),
                         int(run.get("auto_content_length", True)), int(run.get("use_host_header", False))),
                    )
                    for result in run.get("results", []):
                        self._conn.execute(
                            """INSERT INTO fuzzer_results
                            (run_id, result_index, payloads, status_code, length,
                             duration_ms, error, flow_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                            (run["id"], result["index"], json.dumps(result["payloads"]),
                             result.get("status_code"), result.get("length", 0),
                             result.get("duration_ms"), result.get("error"),
                             result.get("flow_id")),
                        )
                for key, value in settings.items():
                    self._conn.execute(
                        "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
                        (key, str(value)),
                    )
                for item in egress_ip_observations:
                    try:
                        family = int(item["family"])
                        if family not in (4, 6):
                            raise ValueError("invalid address family")
                        first_seen = float(item["first_seen_at"])
                        last_seen = float(item["last_seen_at"])
                        checks = max(1, int(item.get("check_count", 1)))
                        self._conn.execute(
                            """INSERT INTO egress_ip_observations
                               (family, ip, first_seen_at, last_seen_at, check_count, observer_url)
                               VALUES (?, ?, ?, ?, ?, ?)""",
                            (family, str(item["ip"]), first_seen, last_seen, checks,
                             str(item["observer_url"])),
                        )
                    except (KeyError, TypeError, ValueError):
                        logger.warning("skipping an unreadable public IP observation")
                for flow in flows:
                    try:
                        self._upsert_uncommitted(_record_from_export(flow))
                        bookmarked = flow.get("bookmarked", False)
                        color = flow.get("annotation_color")
                        if isinstance(bookmarked, bool) and color in (
                            None, "red", "orange", "yellow", "green", "blue", "purple"
                        ) and (bookmarked or color):
                            self._conn.execute(
                                "INSERT OR REPLACE INTO flow_annotations (flow_id, bookmarked, color) VALUES (?, ?, ?)",
                                (flow["id"], int(bookmarked), color),
                            )
                        imported_flows += 1
                    except Exception:
                        # One malformed flow must not abandon the rest.
                        logger.warning("skipping an unreadable flow during import")
                issue_columns = (
                    "id", "fingerprint", "plugin_id", "check_id", "scan_mode",
                    "title", "severity", "confidence", "status", "detail",
                    "remediation", "url", "host", "path", "parameter", "flow_id",
                    "evidence", "first_seen", "last_seen", "occurrences",
                )
                for issue in issues:
                    try:
                        values = tuple(
                            json.dumps(issue.get(name), ensure_ascii=False)
                            if name == "evidence" and issue.get(name) is not None
                            else issue.get(name)
                            for name in issue_columns
                        )
                        self._conn.execute(
                            f"INSERT INTO issues ({', '.join(issue_columns)})"
                            f" VALUES ({', '.join('?' for _ in issue_columns)})",
                            values,
                        )
                        imported_issues += 1
                    except Exception:
                        logger.warning("skipping an unreadable issue during import")

                validate_project_state(self._conn)

            self.media_body_limit_mb = read_limit(self.get_setting(MEDIA_BODY_LIMIT_SETTING))

        return {
            "scope": len(scope),
            "workspace": len(workspace),
            "settings": len(settings),
            "flows": imported_flows,
            "issues": imported_issues,
            "egress_ip_observations": len(egress_ip_observations),
        }

    def delete_setting(self, key: str) -> None:
        """Remove a setting, so its absence is distinct from an empty value."""
        with self._lock:
            self._conn.execute("DELETE FROM settings WHERE key = ?", (key,))
            self._conn.commit()
            if key == MEDIA_BODY_LIMIT_SETTING:
                self.media_body_limit_mb = read_limit(None)

    # --- scanner issues --------------------------------------------------
    def upsert_issue(self, issue: dict[str, Any]) -> dict[str, Any]:
        """Insert a finding or merge another observation into its fingerprint."""

        columns = (
            "id", "fingerprint", "plugin_id", "check_id", "scan_mode", "title",
            "severity", "confidence", "status", "detail", "remediation", "url",
            "host", "path", "parameter", "flow_id", "evidence", "first_seen",
            "last_seen", "occurrences",
        )
        values = tuple(
            json.dumps(issue.get(name), ensure_ascii=False)
            if name == "evidence" and issue.get(name) is not None
            else issue.get(name)
            for name in columns
        )
        with self._lock:
            self._conn.execute(
                f"INSERT INTO issues ({', '.join(columns)})"
                f" VALUES ({', '.join('?' for _ in columns)})"
                " ON CONFLICT(fingerprint) DO UPDATE SET"
                " last_seen=excluded.last_seen,"
                " occurrences=issues.occurrences + 1,"
                " severity=excluded.severity,"
                " confidence=excluded.confidence,"
                " detail=excluded.detail,"
                " remediation=excluded.remediation,"
                " evidence=excluded.evidence,"
                " flow_id=COALESCE(excluded.flow_id, issues.flow_id)",
                values,
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM issues WHERE fingerprint = ?",
                (issue["fingerprint"],),
            ).fetchone()
        assert row is not None
        return self._issue_row(row)

    @staticmethod
    def _issue_row(row: sqlite3.Row) -> dict[str, Any]:
        value = dict(row)
        try:
            value["evidence"] = json.loads(value["evidence"]) if value["evidence"] else None
        except (TypeError, ValueError):
            value["evidence"] = None
        return value

    def list_issues(
        self,
        *,
        status: str | None = None,
        severity: str | None = None,
        host: str | None = None,
        search: str | None = None,
        limit: int = 500,
    ) -> List[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            clauses.append("status = ?")
            params.append(status)
        if severity:
            clauses.append("severity = ?")
            params.append(severity)
        if host:
            clauses.append("host = ?")
            params.append(host)
        if search:
            clauses.append("(title LIKE ? OR detail LIKE ? OR parameter LIKE ?)")
            pattern = f"%{search}%"
            params.extend([pattern, pattern, pattern])
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM issues" + where
                + " ORDER BY CASE severity"
                " WHEN 'critical' THEN 0 WHEN 'high' THEN 1 WHEN 'medium' THEN 2"
                " WHEN 'low' THEN 3 ELSE 4 END, last_seen DESC LIMIT ?",
                params,
            ).fetchall()
        return [self._issue_row(row) for row in rows]

    def get_issue(self, issue_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM issues WHERE id = ?", (issue_id,)
            ).fetchone()
        return self._issue_row(row) if row is not None else None

    def set_issue_status(self, issue_id: str, status: str) -> dict[str, Any] | None:
        with self._lock:
            self._conn.execute(
                "UPDATE issues SET status = ? WHERE id = ?", (status, issue_id)
            )
            self._conn.commit()
        return self.get_issue(issue_id)

    def delete_issue(self, issue_id: str) -> bool:
        with self._lock:
            cursor = self._conn.execute("DELETE FROM issues WHERE id = ?", (issue_id,))
            self._conn.commit()
        return cursor.rowcount > 0

    def issue_summary(self) -> dict[str, Any]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT severity, status, COUNT(*) AS count FROM issues"
                " GROUP BY severity, status"
            ).fetchall()
        return {
            "total": sum(row["count"] for row in rows),
            "by_severity": {
                severity: sum(
                    row["count"] for row in rows if row["severity"] == severity
                )
                for severity in ("info", "low", "medium", "high", "critical")
            },
            "by_status": {
                status: sum(row["count"] for row in rows if row["status"] == status)
                for status in ("open", "resolved", "false_positive")
            },
        }

    def all_issues(self) -> List[dict[str, Any]]:
        return self.list_issues(limit=100_000)

    def list_events(self, limit: int = 200) -> List[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, ts, level, message FROM events"
                " ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    # --- sitemap / endpoints (M4) -----------------------------------------
    # --- dashboard aggregates --------------------------------------------
    def dashboard(self, top: int = 8, recent_window: float = 300.0) -> dict[str, Any]:
        """Read counters maintained by flow triggers, without a table scan."""
        with self._read_lock:
            conn = self._read_conn
            totals = conn.execute("SELECT * FROM flow_totals WHERE id = 1").fetchone()
            hosts = conn.execute(
                "SELECT COUNT(DISTINCT host) FROM flow_site_stats"
            ).fetchone()[0]
            first_row = conn.execute(
                "SELECT started_at FROM flows WHERE started_at IS NOT NULL"
                " ORDER BY started_at ASC LIMIT 1"
            ).fetchone()
            last_row = conn.execute(
                "SELECT started_at FROM flows WHERE started_at IS NOT NULL"
                " ORDER BY started_at DESC LIMIT 1"
            ).fetchone()
            status_rows = conn.execute(
                "SELECT bucket, flows AS count FROM flow_status_stats ORDER BY bucket"
            ).fetchall()
            method_rows = conn.execute(
                "SELECT method, flows AS count FROM flow_method_stats"
                " ORDER BY flows DESC, method"
            ).fetchall()
            host_rows = conn.execute(
                "SELECT host, MIN(scheme) AS scheme, MIN(port) AS port,"
                " SUM(flows) AS flows, SUM(errors) AS errors, SUM(bytes) AS bytes,"
                " MAX(last_seen) AS last_seen FROM flow_site_stats"
                " GROUP BY host ORDER BY flows DESC, host LIMIT ?",
                (top,),
            ).fetchall()
            first_seen = first_row[0] if first_row else None
            last_seen = last_row[0] if last_row else None
            cutoff = (last_seen or 0.0) - recent_window
            recent = int(conn.execute(
                "SELECT COUNT(*) FROM flows WHERE started_at >= ?", (cutoff,)
            ).fetchone()[0])

        status_groups = {
            f"{int(row['bucket'])}xx": int(row["count"])
            for row in status_rows
            if row["bucket"] is not None
        }

        span = (last_seen - first_seen) if (first_seen and last_seen) else 0.0

        return {
            "project_bytes": self.project_size(),
            "flows": int(totals["flows"] or 0),
            "hosts": int(hosts or 0),
            "bytes": int(totals["bytes"] or 0),
            "avg_duration_ms": (
                round(totals["duration_sum"] / totals["duration_count"], 2)
                if totals["duration_count"] else None
            ),
            "errors": int(totals["errors"] or 0),
            "pending": int(totals["pending"]),
            "first_seen": first_seen,
            "last_seen": last_seen,
            "span_seconds": round(span, 3),
            "recent_flows": recent,
            "recent_window_seconds": recent_window,
            "status_groups": status_groups,
            "methods": [
                {"method": row["method"], "count": int(row["count"])}
                for row in method_rows
            ],
            "top_hosts": [
                {
                    "host": row["host"],
                    "scheme": row["scheme"] or None,
                    "port": None if row["port"] == -1 else row["port"],
                    "flows": int(row["flows"]),
                    "errors": int(row["errors"] or 0),
                    "bytes": int(row["bytes"] or 0),
                    "last_seen": row["last_seen"],
                }
                for row in host_rows
            ],
        }

    def distinct_sites(self) -> List[dict[str, Any]]:
        """One row per (scheme, host, port) with flow counts."""
        with self._read_lock:
            rows = self._read_conn.execute(
                "SELECT scheme, host, port, flows, paths, last_seen"
                " FROM flow_site_stats ORDER BY host"
            ).fetchall()
        return [
            {**dict(row), "scheme": row["scheme"] or None,
             "port": None if row["port"] == -1 else row["port"]}
            for row in rows
        ]

    def page_endpoints(
        self, *, host: str | None = None, limit: int = 5000,
        offset: int = 0,
        scope_predicate: Callable[[str | None, str | None, int | None, str | None], bool] | None = None,
        scope_site_wide: bool = False,
    ) -> dict[str, Any]:
        """Read materialized groups; path-dependent scope uses a full scan."""
        from ..addons.endpoints import build_endpoints

        params: list[Any] = []
        where = ""
        if host:
            where = "WHERE host LIKE ? ESCAPE '\\'"
            params.append(f"%{_like_literal(host)}%")
        with self._read_lock:
            if scope_site_wide and scope_predicate is not None:
                self._read_conn.create_function(
                    "lanius_scope_site", 3,
                    lambda scheme, name, port: int(scope_predicate(
                        scheme, name, None if port == -1 else port, "/",
                    )),
                )
                where += (" AND " if where else "WHERE ") + (
                    "lanius_scope_site(scheme, host, port) = 1"
                )
            if scope_predicate is None or scope_site_wide:
                from ..addons.endpoints import Endpoint, templatize

                total = self._read_conn.execute(
                    f"SELECT COUNT(*) FROM flow_endpoint_stats {where}", params,
                ).fetchone()[0]
                groups = self._read_conn.execute(
                    "SELECT scheme, host, port, method, template, flows, last_seen"
                    f" FROM flow_endpoint_stats {where}"
                    " ORDER BY host, template, method LIMIT ? OFFSET ?",
                    (*params, limit, offset),
                ).fetchall()
                items: list[dict[str, Any]] = []
                for group in groups:
                    key = tuple(group[column] for column in (
                        "scheme", "host", "port", "method", "template",
                    ))
                    statuses = self._read_conn.execute(
                        "SELECT status_code FROM flow_endpoint_status_stats"
                        " WHERE scheme = ? AND host = ? AND port = ?"
                        " AND method = ? AND template = ? ORDER BY status_code", key,
                    ).fetchall()
                    names = self._read_conn.execute(
                        "SELECT name FROM flow_endpoint_query_stats"
                        " WHERE scheme = ? AND host = ? AND port = ?"
                        " AND method = ? AND template = ? ORDER BY name", key,
                    ).fetchall()
                    samples = self._read_conn.execute(
                        "SELECT path, query FROM flow_endpoint_keys"
                        " WHERE scheme = ? AND host = ? AND port = ?"
                        " AND method = ? AND template = ?"
                        " ORDER BY started_at DESC LIMIT 100", key,
                    ).fetchall()
                    examples: list[str] = []
                    path_params: set[str] = set()
                    for sample in samples:
                        path = sample["path"] or "/"
                        example = path + (f"?{sample['query']}" if sample["query"] else "")
                        if len(examples) < 5 and example not in examples:
                            examples.append(example)
                        if len(path_params) < 100:
                            path_params.update(
                                value if len(value) <= 32 else f"{value[:29]}…"
                                for value in templatize(path)[1]
                            )
                    endpoint = Endpoint(
                        method=group["method"], scheme=group["scheme"],
                        host=group["host"],
                        port=None if group["port"] == -1 else group["port"],
                        template=group["template"], count=group["flows"],
                        statuses=[row[0] for row in statuses],
                        query_params=[row[0] for row in names],
                        path_params=sorted(path_params)[:100],
                        examples=examples, last_seen=group["last_seen"],
                    )
                    items.append(endpoint.as_dict())
                return {"items": items, "count": int(total)}

            def in_scope(scheme: str, name: str, port: int, path: str | None) -> int:
                return int(scope_predicate(
                    scheme, name, None if port == -1 else port, path,
                ))

            self._read_conn.create_function("lanius_scope_contains", 4, in_scope)
            scope_where = (where + " AND " if where else "WHERE ") + (
                "lanius_scope_contains(scheme, host, port, path) = 1"
            )
            rows = self._read_conn.execute(
                "SELECT scheme, host, port, method, template,"
                " COUNT(*) AS flows, MAX(started_at) AS last_seen"
                " FROM flow_endpoint_keys"
                f" {scope_where}"
                " GROUP BY scheme, host, port, method, template"
                " ORDER BY host, template, method LIMIT ? OFFSET ?",
                (*params, limit, offset),
            ).fetchall()
            # Count groups across the whole scope, including later pages.
            total = self._read_conn.execute(
                "SELECT COUNT(*) FROM ("
                "SELECT 1 FROM flow_endpoint_keys"
                f" {scope_where}"
                " GROUP BY scheme, host, port, method, template)", params,
            ).fetchone()[0]
            scoped_items: list[dict[str, Any]] = []
            for group in rows:
                key = tuple(group[column] for column in (
                    "scheme", "host", "port", "method", "template",
                ))
                cursor = self._read_conn.execute(
                    "SELECT method, scheme, host, port, path, query, status_code,"
                    " started_at FROM flow_endpoint_keys"
                    " WHERE scheme = ? AND host = ? AND port = ?"
                    " AND method = ? AND template = ?"
                    " AND lanius_scope_contains(scheme, host, port, path) = 1"
                    " ORDER BY started_at DESC", key,
                )

                def candidates() -> Iterable[dict[str, Any]]:
                    for row in cursor:
                        item = dict(row)
                        item["port"] = None if item["port"] == -1 else item["port"]
                        yield item

                scoped_items.extend(item.as_dict() for item in build_endpoints(candidates()))
            return {"items": scoped_items, "count": int(total)}

    def page_endpoint_flows(
        self, scheme: str, host: str, port: int | None, method: str,
        template: str, *, limit: int = 200, offset: int = 0,
        scope_predicate: Callable[[str | None, str | None, int | None, str | None], bool] | None = None,
        scope_site_wide: bool = False,
    ) -> dict[str, Any]:
        """Page one template through its indexed flow keys."""
        clauses = [
            "scheme = ?", "host = ?", "method = ?", "port = ?",
            "template = ?",
        ]
        params: list[Any] = [scheme, host, method.upper(), -1 if port is None else port, template]
        items: list[dict[str, Any]] = []
        count = 0
        with self._read_lock:
            if scope_site_wide and scope_predicate is not None:
                if not scope_predicate(scheme, host, port, "/"):
                    return {"items": [], "count": 0}
                scope_predicate = None
            if scope_predicate is None:
                total = self._read_conn.execute(
                    "SELECT flows FROM flow_endpoint_stats"
                    f" WHERE {' AND '.join(clauses)}", params,
                ).fetchone()
                rows = self._read_conn.execute(
                    "SELECT id, method, path, query, status_code, response_size,"
                    " started_at FROM flow_endpoint_keys"
                    f" WHERE {' AND '.join(clauses)}"
                    " ORDER BY started_at DESC, id DESC LIMIT ? OFFSET ?",
                    (*params, limit, offset),
                ).fetchall()
                return {"items": [dict(row) for row in rows],
                        "count": int(total[0]) if total else 0}
            cursor = self._read_conn.execute(
                "SELECT id, method, path, query, status_code, response_size,"
                " started_at FROM flow_endpoint_keys"
                f" WHERE {' AND '.join(clauses)}"
                " ORDER BY started_at DESC, id DESC",
                params,
            )
            for row in cursor:
                path = row["path"] or "/"
                if scope_predicate is not None and not scope_predicate(scheme, host, port, path):
                    continue
                if offset <= count < offset + limit:
                    items.append({**dict(row), "method": row["method"] or "GET"})
                count += 1
        return {"items": items, "count": count}

    def endpoint_candidates(self, host: str | None = None) -> List[dict[str, Any]]:
        """All HTTP requests with only the fields needed for grouping."""
        params: list[Any] = []
        where = "WHERE type = 'http' AND host IS NOT NULL"
        if host:
            where += " AND host LIKE ?"
            params.append(f"%{host}%")
        with self._lock:
            rows = self._conn.execute(
                "SELECT method, scheme, host, port, path, query, status_code,"
                f" started_at FROM flows {where} ORDER BY started_at DESC, rowid DESC",
                params,
            ).fetchall()
        return [dict(row) for row in rows]

    def paths_for_endpoint(
        self, scheme: str, host: str, port: int | None, method: str, template: str
    ) -> List[dict[str, Any]]:
        """Every captured request belonging to one endpoint template."""
        from ..addons.endpoints import templatize

        clauses = [
            "type = 'http'", "COALESCE(scheme, 'http') = ?", "host = ?",
            "upper(COALESCE(method, 'GET')) = ?",
        ]
        params: list[Any] = [scheme, host, method.upper()]
        if port is None:
            clauses.append("port IS NULL")
        else:
            clauses.append("port = ?")
            params.append(port)
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, method, path, query, status_code, response_size,"
                " started_at FROM flows"
                f" WHERE {' AND '.join(clauses)}"
                " ORDER BY started_at DESC, rowid DESC",
                params,
            ).fetchall()
        return [
            {**dict(row), "method": row["method"] or "GET"}
            for row in rows
            if templatize(row["path"] or "/")[0] == template
        ]

    def distinct_paths_for_site(
        self, scheme: str, host: str, port: int | None
    ) -> List[str]:
        """Distinct paths for one site (used for scope evaluation)."""
        with self._read_lock:
            rows = self._read_conn.execute(
                "SELECT path FROM flow_path_stats WHERE scheme = ? AND host = ?"
                " AND port = ?",
                (scheme or "", host, -1 if port is None else port),
            ).fetchall()
        return [row["path"] for row in rows]

    def all_paths_start_with_slash(self) -> bool:
        """Whether a /* scope rule applies equally to every saved path."""
        with self._read_lock:
            row = self._read_conn.execute(
                "SELECT 1 FROM flow_path_stats"
                " WHERE path != '' AND substr(path, 1, 1) != '/' LIMIT 1"
            ).fetchone()
        return row is None

    def any_path_for_site(
        self,
        scheme: str | None,
        host: str,
        port: int | None,
        predicate: Callable[[str], bool],
    ) -> bool:
        """Evaluate scope on distinct paths without materializing a capture."""
        with self._read_lock:
            cursor = self._read_conn.execute(
                "SELECT path FROM flow_path_stats WHERE scheme = ? AND host = ?"
                " AND port = ?",
                (scheme or "", host, -1 if port is None else port),
            )
            return any(predicate(row[0]) for row in cursor)

    def page_paths_for_site(
        self,
        scheme: str | None,
        host: str,
        port: int | None,
        *,
        limit: int = 200,
        offset: int = 0,
        path_prefix: str | None = None,
        port_is_null: bool = False,
        scope_predicate: Callable[[str | None, str | None, int | None, str | None], bool] | None = None,
    ) -> dict[str, Any]:
        """Fetch one bounded site or folder page for the Target tree."""
        clauses = ["scheme IS ?", "host = ?"]
        params: list[Any] = [scheme, host]
        stat_clauses = ["scheme = ?", "host = ?"]
        stat_params: list[Any] = [scheme or "", host]
        if port is not None or port_is_null:
            clauses.append("port IS ?")
            params.append(port)
            stat_clauses.append("port = ?")
            stat_params.append(-1 if port is None else port)
        if path_prefix:
            low, high = _folder_bounds(path_prefix)
            clauses.append("(path = ? OR (path >= ? AND path < ?))")
            params.extend([path_prefix, low, high])
        with self._read_lock:
            if scope_predicate is not None:
                cursor = self._read_conn.execute(
                    "SELECT id, method, path, query, status_code, response_size,"
                    " started_at, port FROM flows"
                    f" WHERE {' AND '.join(clauses)}"
                    " ORDER BY path, method, id", params,
                )
                items: list[dict[str, Any]] = []
                matched = 0
                for row in cursor:
                    if not scope_predicate(scheme, host, row["port"], row["path"]):
                        continue
                    if offset <= matched < offset + limit:
                        item = dict(row)
                        item.pop("port")
                        items.append(item)
                    matched += 1
                return {"items": items, "count": matched}
            if path_prefix:
                total = self._read_conn.execute(
                    "SELECT COALESCE(SUM(flows), 0) FROM flow_path_stats"
                    f" WHERE {' AND '.join(stat_clauses)}"
                    " AND (path = ? OR (path >= ? AND path < ?))",
                    (*stat_params, path_prefix, low, high),
                ).fetchone()[0]
            else:
                row = self._read_conn.execute(
                    "SELECT COALESCE(SUM(flows), 0) FROM flow_site_stats"
                    f" WHERE {' AND '.join(stat_clauses)}", stat_params,
                ).fetchone()
                total = row[0] if row else 0
            rows = self._read_conn.execute(
                "SELECT id, method, path, query, status_code, response_size,"
                " started_at FROM flows"
                f" WHERE {' AND '.join(clauses)}"
                " ORDER BY path, method, id LIMIT ? OFFSET ?",
                (*params, limit, offset),
            ).fetchall()
        return {"items": [dict(row) for row in rows], "count": int(total)}

    def page_folders_for_site(
        self, scheme: str | None, host: str, port: int | None, *,
        path_prefix: str | None = None, limit: int = 200, offset: int = 0,
        port_is_null: bool = False,
        scope_predicate: Callable[[str | None, str | None, int | None, str | None], bool] | None = None,
    ) -> dict[str, Any]:
        """List immediate child paths, even when their flows are on late pages."""
        base = path_prefix.rstrip("/") if path_prefix else ""
        low = f"{base}/"
        high = f"{base}0" if base else "0"
        clauses = ["scheme = ?", "host = ?", "path >= ?", "path < ?"]
        params: list[Any] = [scheme or "", host, low, high]
        if port is not None or port_is_null:
            clauses.append("port = ?")
            params.append(-1 if port is None else port)
        items: list[str] = []
        cursor_path = low
        found = 0
        seen: set[str] = set()
        with self._read_lock:
            if scope_predicate is not None:
                cursor = self._read_conn.execute(
                    "SELECT path, port FROM flow_path_stats"
                    f" WHERE {' AND '.join(clauses)} ORDER BY path", params,
                )
                for row in cursor:
                    path = row["path"]
                    if not scope_predicate(
                        scheme, host, None if row["port"] == -1 else row["port"], path
                    ):
                        continue
                    child = path[len(low):].split("/", 1)[0]
                    if not child:
                        continue
                    folder = low + child
                    if folder in seen:
                        continue
                    seen.add(folder)
                    found += 1
                    if found > offset:
                        if len(items) == limit:
                            return {"items": items, "has_more": True}
                        items.append(folder)
                return {"items": items, "has_more": False}
            while True:
                row = self._read_conn.execute(
                    "SELECT path FROM flow_path_stats"
                    f" WHERE {' AND '.join(clauses)} AND path >= ?"
                    " ORDER BY path LIMIT 1",
                    (*params, cursor_path),
                ).fetchone()
                if row is None:
                    break
                child = row["path"][len(low):].split("/", 1)[0]
                if not child:
                    cursor_path = row["path"] + "\x00"
                    continue
                folder = low + child
                if folder in seen:
                    cursor_path = f"{folder}0"
                    continue
                seen.add(folder)
                found += 1
                if found > offset:
                    if len(items) == limit:
                        return {"items": items, "has_more": True}
                    items.append(folder)
                # An exact path sorts before sibling names containing '-'
                # or '.', which in turn sort before '/'. Scan those siblings
                # before jumping over this folder's descendants.
                cursor_path = (row["path"] + "\x00"
                               if row["path"] == folder else f"{folder}0")
        return {"items": items, "has_more": False}

    def paths_for_site(
        self, scheme: str, host: str, port: int | None
    ) -> List[dict[str, Any]]:
        clauses = ["host = ?", "scheme = ?"]
        params: list[Any] = [host, scheme]
        if port is not None:
            clauses.append("port = ?")
            params.append(port)
        with self._read_lock:
            rows = self._read_conn.execute(
                "SELECT id, method, path, query, status_code, response_size,"
                " started_at FROM flows"
                f" WHERE {' AND '.join(clauses)}"
                " ORDER BY path, method",
                params,
            ).fetchall()
        return [dict(row) for row in rows]

    @property
    def payload_sets(self) -> "PayloadSetStore":
        """Payload sets, sharing this connection and its lock."""
        if self._payload_sets is None:
            from .payloads import PayloadSetStore

            self._payload_sets = PayloadSetStore(self._conn, self._lock)
        return self._payload_sets

    def paths_by_site(self) -> dict[tuple[str, str, int | None], List[dict[str, Any]]]:
        """Every site's paths in one pass.

        The site map needs this for every host it shows. Asking per host
        meant one request and one query per host, which on a real capture
        with sixty hosts took seconds and grew with every new host seen.
        """
        with self._read_lock:
            rows = self._read_conn.execute(
                "SELECT id, scheme, host, port, method, path, query,"
                " status_code, response_size, started_at FROM flows"
                " ORDER BY host, path, method"
            ).fetchall()
        grouped: dict[tuple[str, str, int | None], List[dict[str, Any]]] = {}
        for row in rows:
            item = dict(row)
            key = (item.pop("scheme"), item.pop("host"), item.pop("port"))
            grouped.setdefault(key, []).append(item)
        return grouped


def _folder_bounds(prefix: str) -> tuple[str, str]:
    stem = prefix.rstrip("/")
    return f"{stem}/", f"{stem}0"


def _row_to_record(row: sqlite3.Row) -> FlowRecord:
    return FlowRecord(
        id=row["id"],
        request_number=row["request_number"],
        type=row["type"],
        client_addr=row["client_addr"],
        server_addr=row["server_addr"],
        local_source_ip=row["local_source_ip"],
        scheme=row["scheme"],
        method=row["method"],
        host=row["host"],
        port=row["port"],
        path=row["path"],
        query=row["query"],
        http_version=row["http_version"],
        http_mode=row["http_mode"],
        upstream_http_version=row["upstream_http_version"],
        response_http_version=row["response_http_version"],
        request_headers=_load_headers(row["request_headers"]) or [],
        request_body=row["request_body"] or b"",
        request_size=row["request_size"] or 0,
        started_at=row["started_at"],
        status_code=row["status_code"],
        reason=row["reason"],
        response_headers=_load_headers(row["response_headers"]),
        response_body=row["response_body"],
        response_size=row["response_size"] or 0,
        response_mime=row["response_mime"],
        completed_at=row["completed_at"],
        duration_ms=row["duration_ms"],
        error=row["error"],
        source=row["source"],
        comment=row["comment"],
        request_original=_load_snapshot(row["request_original"]),
        request_auto_modified=_load_snapshot(row["request_auto_modified"]),
        auto_modified=bool(row["auto_modified"]),
        modified=bool(row["modified"]),
        request_body_omitted=bool(row["request_body_omitted"]),
        response_body_omitted=bool(row["response_body_omitted"]),
        response_body_removed=bool(row["response_body_removed"]),
    )
