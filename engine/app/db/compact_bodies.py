"""Select captured HTTP response bodies without reading their payload bytes."""

from __future__ import annotations

import hashlib
import sqlite3
from array import array
from collections import Counter
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Literal
from urllib.parse import unquote

from .response_bodies import response_body_sql
from .search_index import load_headers

ResponseContent = Literal["all", "png-jpg-webp", "images"]
_IMAGE_MIMES = {"image/png", "image/jpeg", "image/jpg", "image/webp"}
_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp"}
_OTHER_IMAGE_SUFFIXES = {
    ".gif", ".avif", ".bmp", ".ico", ".svg", ".tif", ".tiff", ".jxl", ".heic", ".heif",
}


@dataclass(frozen=True)
class BodyCleanupFilter:
    start_at: float | None = None
    end_before: float | None = None
    content: ResponseContent = "all"
    min_bytes: int = 1
    keep_bookmarks: bool = True


@dataclass(frozen=True)
class BodyCleanupPreview:
    token: str
    flows: int
    body_bytes: int
    reclaimable_body_bytes: int


def _matches_image(content: ResponseContent, mime: str | None, raw_headers: str | None,
                   path: str | None) -> bool:
    mime = next(
        (value for name, value in load_headers(raw_headers) if name.lower() == "content-type"),
        mime or "",
    ).partition(";")[0].strip().lower()
    if content == "images" and mime.startswith("image/"):
        return True
    if mime in _IMAGE_MIMES:
        return True
    if mime not in {"", "application/octet-stream", "binary/octet-stream"}:
        return False
    suffix = PurePosixPath(unquote((path or "").split("?", 1)[0]).lower()).suffix
    return suffix in _IMAGE_SUFFIXES or (content == "images" and suffix in _OTHER_IMAGE_SUFFIXES)


def preview_bodies(
    conn: sqlite3.Connection, filters: BodyCleanupFilter, rowids: array[int] | None = None,
) -> BodyCleanupPreview:
    size = response_body_sql("length({body})")
    clauses = ["type = 'http'", "NOT response_body_omitted", f"{size} >= ?"]
    params: list[int | float] = [filters.min_bytes]
    if filters.start_at is not None:
        clauses.append("started_at >= ?")
        params.append(filters.start_at)
    if filters.end_before is not None:
        clauses.append("started_at < ?")
        params.append(filters.end_before)
    if filters.keep_bookmarks:
        clauses.append(
            "NOT EXISTS (SELECT 1 FROM flow_annotations WHERE flow_id = flows.id AND bookmarked = 1)"
        )
    image_filter = filters.content != "all"
    image_columns = ", response_mime, response_headers, path" if image_filter else ""
    rows = conn.execute(
        f"SELECT rowid, id, started_at, completed_at, response_body_id, {size}{image_columns}"
        f" FROM flows WHERE {' AND '.join(clauses)} ORDER BY started_at DESC, rowid ASC",
        params,
    )
    digest = hashlib.sha256()
    shared_counts: Counter[int] = Counter()
    shared_sizes: dict[int, int] = {}
    count = logical = inline = 0
    for row in rows:
        rowid, _, _, _, shared_id, body_size = row[:6]
        if image_filter and not _matches_image(filters.content, row[6], row[7], row[8]):
            continue
        digest.update(repr(tuple(row[:6])).encode("utf-8") + b"\n")
        if rowids is not None:
            rowids.append(rowid)
        count += 1
        logical += body_size
        if shared_id is None:
            inline += body_size
        else:
            shared_counts[shared_id] += 1
            shared_sizes[shared_id] = body_size

    # Each shared body frees its bytes only when the last reference is removed.
    # Probe the reference index once per distinct body, even for a popular asset.
    reclaimable = inline
    for shared_id, selected in shared_counts.items():
        remaining = conn.execute(
            "SELECT 1 FROM flows WHERE response_body_id = ? LIMIT 1 OFFSET ?",
            (shared_id, selected),
        ).fetchone()
        if remaining is None:
            reclaimable += shared_sizes[shared_id]
    return BodyCleanupPreview(digest.hexdigest(), count, logical, reclaimable)
