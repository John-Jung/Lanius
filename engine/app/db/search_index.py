"""Trigram index for literal search across captured HTTP text."""

from __future__ import annotations

import base64
import json
import sqlite3

from .. import charset
from ..content_encoding import BodyDisplayTooLarge, content_encoding, decode_content
from .response_bodies import response_body_sql

# Full bodies remain available. Indexing a very large response can monopolize
# SQLite for minutes.
MAX_INDEX_BODY_BYTES = 8 * 1024 * 1024


def load_headers(raw: str | None) -> list[tuple[str, str]]:
    try:
        return [(str(k), str(v)) for k, v in json.loads(raw or "[]")]
    except (TypeError, ValueError):
        return []


def _body_text(raw: bytes | None, headers: list[tuple[str, str]]) -> str:
    if not raw or len(raw) > MAX_INDEX_BODY_BYTES:
        return ""
    coding = content_encoding(headers)
    try:
        # Bounded at every coding stage: a small compressed body can expand
        # to gigabytes, and this runs on every capture without anyone
        # opening the body.
        shown = decode_content(raw, coding, max_output_bytes=MAX_INDEX_BODY_BYTES)
    except BodyDisplayTooLarge:
        return ""
    except Exception:
        # A malformed content coding must never make capture persistence fail.
        shown = raw
    if not shown or len(shown) > MAX_INDEX_BODY_BYTES:
        return ""
    content_type = next((value for name, value in headers if name.lower() == "content-type"), None)
    return charset.decode_body(content_type, shown)


def _snapshot_text(raw: str | None, *, include_body: bool = True) -> str:
    if not raw:
        return ""
    try:
        item = json.loads(raw)
        headers = [(str(k), str(v)) for k, v in item.get("headers", [])]
        body = base64.b64decode(item.get("body") or "", validate=True) if include_body else None
        return "\n".join([
            *(str(item.get(key) or "") for key in ("method", "host", "path")),
            *(f"{key}: {value}" for key, value in headers),
            _body_text(body, headers),
        ])
    except (AttributeError, TypeError, ValueError, KeyError):
        return raw if include_body else ""


def _request_urls(scheme: object, host: object, port: object,
                  path: object, query: object) -> list[str]:
    if not host:
        return []
    host_path = f"{host}{path or ''}"
    suffix = f"?{query}" if query else ""
    urls = [host_path + suffix]
    if scheme:
        default_port = (scheme == "http" and port == 80) or (scheme == "https" and port == 443)
        port_text = f":{port}" if port is not None and not default_port else ""
        urls.append(f"{scheme}://{host}{port_text}{path or ''}{suffix}")
    return urls


def search_text(*values: object, include_snapshot_bodies: bool = True) -> str:
    (method, host, path, query, request_headers, request_body,
     response_headers, response_body, comment, reason, error,
     request_original, request_auto_modified, scheme, port, http_version,
     status_code, response_mime, source, client_addr, server_addr) = values
    req_headers = load_headers(request_headers if isinstance(request_headers, str) else None)
    resp_headers = load_headers(response_headers if isinstance(response_headers, str) else None)
    return "\n".join([
        *_request_urls(scheme, host, port, path, query),
        *(str(value) if value is not None else "" for value in (
            method, host, path, query, comment, reason, error, scheme, port,
            http_version, status_code, response_mime, source, client_addr,
            server_addr,
        )),
        *(f"{key}: {value}" for key, value in req_headers),
        *(f"{key}: {value}" for key, value in resp_headers),
        _body_text(request_body if isinstance(request_body, bytes) else None, req_headers),
        _body_text(response_body if isinstance(response_body, bytes) else None, resp_headers),
        _snapshot_text(request_original if isinstance(request_original, str) else None,
                       include_body=include_snapshot_bodies),
        _snapshot_text(request_auto_modified if isinstance(request_auto_modified, str) else None,
                       include_body=include_snapshot_bodies),
    ]).replace("\x00", "\n").casefold()


def register_functions(conn: sqlite3.Connection) -> None:
    conn.create_function("lanius_flow_search_text", 21, search_text, deterministic=True)
    conn.create_function("lanius_flow_search_metadata", 21,
                         lambda *values: search_text(*values, include_snapshot_bodies=False), deterministic=True)


def candidate_query(folded: str) -> str | None:
    """A bounded postings-only probe. GLOB/instr still decide literal matches."""
    count = len(folded) - 2
    if count < 1 or "\x00" in folded:
        return None
    # With detail=none, MATCH accepts individual trigrams. Sample across the
    # term so a common prefix doesn't hide a rare suffix in a long search.
    offsets = range(count) if count <= 8 else [i * (count - 1) // 7 for i in range(8)]
    trigrams = dict.fromkeys(folded[i:i + 3] for i in offsets)
    return " AND ".join('"' + token.replace('"', '""') + '"' for token in trigrams)


_FIELDS = (
    "method, host, path, query, request_headers, request_body, "
    "response_headers, response_body, comment, reason, error, "
    "request_original, request_auto_modified, scheme, port, http_version, "
    "status_code, response_mime, source, client_addr, server_addr"
)
_NEW = ", ".join(f"NEW.{field.strip()}" for field in _FIELDS.split(","))

MIGRATION: tuple[str, ...] = (
    "CREATE VIRTUAL TABLE flow_search USING fts5(text, tokenize='trigram')",
    f"INSERT INTO flow_search(rowid, text) SELECT rowid, lanius_flow_search_text({_FIELDS}) FROM flows",
    f"""CREATE TRIGGER flow_search_insert AFTER INSERT ON flows BEGIN
        INSERT INTO flow_search(rowid, text) VALUES (NEW.rowid, lanius_flow_search_text({_NEW}));
    END""",
    """CREATE TRIGGER flow_search_delete AFTER DELETE ON flows BEGIN
        DELETE FROM flow_search WHERE rowid = OLD.rowid;
    END""",
    f"""CREATE TRIGGER flow_search_update AFTER UPDATE ON flows BEGIN
        DELETE FROM flow_search WHERE rowid = OLD.rowid;
        INSERT INTO flow_search(rowid, text) VALUES (NEW.rowid, lanius_flow_search_text({_NEW}));
    END""",
)


DROP_SEARCH = (
    "DROP TRIGGER flow_search_insert", "DROP TRIGGER flow_search_delete",
    "DROP TRIGGER flow_search_update", "DROP TABLE flow_search",
)


def search_expression(flow: str, *, index_bodies: bool = True) -> str:
    if index_bodies:
        bounded = f"CASE WHEN length({{body}}) <= {MAX_INDEX_BODY_BYTES} THEN {{body}} END"
        fields = {
            "request_body": bounded.format(body=f"{flow}.request_body"),
            "response_body": response_body_sql(bounded, flow=flow),
        }
        function = "lanius_flow_search_text"
    else:
        fields = {"request_body": "NULL", "response_body": "NULL"}
        function = "lanius_flow_search_metadata"
    return f"{function}(" + ", ".join(
        fields.get(field, f"{flow}.{field}") for field in _FIELDS.split(", ")
    ) + ")"


# Store text for exact matches and short terms. The index needs only which
# documents contain a trigram, since we don't rank results or use positions.
CREATE_SEARCH = (
    "CREATE VIRTUAL TABLE flow_search USING fts5(text, tokenize='trigram', detail=none, columnsize=0)",
    f"""CREATE TRIGGER flow_search_insert AFTER INSERT ON flows BEGIN
        INSERT INTO flow_search(rowid, text) VALUES (NEW.rowid, {search_expression('NEW')});
    END""",
    MIGRATION[3],
    f"""CREATE TRIGGER flow_search_update AFTER UPDATE ON flows BEGIN
        DELETE FROM flow_search WHERE rowid = OLD.rowid;
        INSERT INTO flow_search(rowid, text) VALUES (NEW.rowid, {search_expression('NEW')});
    END""",
)

REINDEX_RANGE_SQL = (
    "INSERT OR REPLACE INTO flow_search(rowid, text) "
    f"SELECT rowid, {search_expression('flows')} FROM flows "
    "WHERE rowid BETWEEN ? AND ? AND response_body_id IS NULL"
)


SEARCH_INDEX_MODE_SQL = "SELECT index_bodies FROM history_search_settings WHERE singleton = 1"


def _configured_search_expression(flow: str) -> str:
    return (
        f"CASE WHEN ({SEARCH_INDEX_MODE_SQL}) THEN {search_expression(flow)}"
        f" ELSE {search_expression(flow, index_bodies=False)} END"
    )


_CONFIGURED_INSERT = f"""CREATE TRIGGER flow_search_insert AFTER INSERT ON flows BEGIN
    INSERT INTO flow_search(rowid, text) VALUES (NEW.rowid, {_configured_search_expression('NEW')});
END"""
_CONFIGURED_UPDATE = f"""CREATE TRIGGER flow_search_update AFTER UPDATE ON flows BEGIN
    DELETE FROM flow_search WHERE rowid = OLD.rowid;
    INSERT INTO flow_search(rowid, text) VALUES (NEW.rowid, {_configured_search_expression('NEW')});
END"""

CREATE_CONFIGURED_SEARCH = (CREATE_SEARCH[0], _CONFIGURED_INSERT, CREATE_SEARCH[2], _CONFIGURED_UPDATE)
SEARCH_MODE_MIGRATION = (
    """CREATE TABLE history_search_settings (
        singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
        index_bodies INTEGER NOT NULL CHECK (index_bodies IN (0, 1))
    )""",
    "INSERT INTO history_search_settings(singleton, index_bodies) VALUES (1, 1)",
    "DROP TRIGGER flow_search_insert",
    "DROP TRIGGER flow_search_update",
    _CONFIGURED_INSERT,
    _CONFIGURED_UPDATE,
)
