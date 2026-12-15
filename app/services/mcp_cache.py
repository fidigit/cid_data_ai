"""Bounded, local, sanitized MCP results. No ODPS dependency on the read path."""
import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import time
from contextlib import closing
from itertools import islice
from uuid import UUID

from app.core.config import get_settings

PUBLIC = {"dt", "event_date", "cid_parm", "sys", "ver", "is_new", "detail_time2", "time"}
OPTIONAL = {"country", "province", "city", "cid_parm_name", "uid", "hdid"} | {
    f"value{i}" for i in range(1, 26)
}
DEFAULT = ["dt", "cid_parm", "sys", "ver", "is_new"]
AGG = ["event_date", "event_code", "pv", "uv"]


class Rejected(ValueError):
    pass


def check_fields(fields):
    allowed = PUBLIC | (OPTIONAL & set(get_settings().mcp_allowed_fields.replace(" ", "").split(",")))
    if not fields or len(set(fields)) != len(fields) or not set(fields) <= allowed:
        raise Rejected("FIELD_NOT_ALLOWED")


def clean(field, value, salt):
    if value is None:
        return None
    if field in ("pv", "uv"):
        return int(value)
    text = str(value)
    if field in ("uid", "hdid"):
        return hmac.new(salt, text.encode(), hashlib.sha256).hexdigest()[:24]
    if field == "time" and text.isdecimal():
        return text[:20]
    if len(text) > 128 or re.search(
        r"\d{10,}|@|(?:\d{1,3}\.){3}\d{1,3}\b|[A-Za-z0-9]{24,}|bearer|password|secret|https?://|[\r\n]",
        text, re.I
    ):
        return "[redacted]"
    if field.startswith("value") and (re.search(r"token|key|auth|cookie", text, re.I) or not re.fullmatch(r"[\w .-]{0,64}", text)):
        return "[redacted]"
    return text


def path_for(job):
    return get_settings().artifacts_dir / "mcp" / (str(UUID(job)) + ".sqlite3")


def purge():
    root = get_settings().artifacts_dir / "mcp"
    for path in root.glob("????????-????-????-????-????????????.sqlite3"):
        try:
            if path == path_for(path.stem) and path.stat().st_mtime < time.time() - 86400:
                path.unlink(missing_ok=True)
        except (ValueError, OSError):
            continue


def store(job, columns, stream, cap):
    path = path_for(job)
    path.parent.mkdir(parents=True, exist_ok=True)
    indexes = [tuple(c.lower() for c in stream.columns).index(c) for c in columns]
    salt = secrets.token_bytes(32)
    with closing(sqlite3.connect(path)) as cache, cache:
        cache.execute("CREATE TABLE results (" + ",".join(f"c{i}" for i in range(len(columns))) + ")")
        sql = "INSERT INTO results VALUES (" + ",".join("?" for _ in columns) + ")"
        cache.executemany(sql, (
            tuple(clean(c, row[idx], salt) for c, idx in zip(columns, indexes))
            for row in islice(stream.rows, cap)
        ))
        return cache.total_changes


def read(job, columns, offset, limit, groups=None, sample=False):
    path = path_for(job)
    if not path.is_file():
        raise Rejected("CACHE_EXPIRED")
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as cache:
        total = cache.execute("SELECT count(*) FROM results").fetchone()[0]
        if groups:
            if not set(groups) <= set(columns) or len(set(groups)) != len(groups):
                raise Rejected("FIELD_NOT_AVAILABLE")
            # Only generated column positions are interpolated, never model input.
            keys = ",".join(f"c{columns.index(g)}" for g in groups)
            sql = (f"SELECT {keys},count(*),round(count(*)*100.0/{max(1,total)},4) "
                   f"FROM results GROUP BY {keys} ORDER BY count(*) DESC,{keys}")
            columns = groups + ["count", "percentage"]
        else:
            sql = "SELECT * FROM results ORDER BY rowid"
        rows, size, next_offset = [], 0, None
        for row in cache.execute(sql + " LIMIT ? OFFSET ?", (limit+1, offset)):
            size += len(json.dumps(row, ensure_ascii=False).encode()) + 2
            if len(rows) == limit or size > 48000:
                next_offset = offset + len(rows)
                break
            rows.append(row)
        return dict(columns=columns, rows=rows, cached_rows=total, next_offset=next_offset,
                    scope="cached_rows_only", sample=sample)
