"""Remove only saved view_image content from closed tasks, in short transactions."""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from array import array
from contextlib import closing
from pathlib import Path

from . import payloads

_CLOSED = """
    SELECT id FROM tasks WHERE (status='completed' OR archived_at IS NOT NULL)
    AND updated<=:cutoff AND coalesce(archived_at,0)<=:cutoff
"""
_BATCH = 16


def _without_image(raw: str, now: float, size: int = 0) -> str | None:
    result = json.loads(raw)
    if not isinstance(result, dict) or "retention" in result:
        return None
    native = result.get("mcp_result")
    match native:
        case {"content": [{"type": "image", "data": str(data)} as image]} if data or size:
            result["retention"] = {
                "payload_removed_at": now,
                "original_bytes": size + len(raw.encode()),
                "mime_type": image.get("mimeType"),
            }
            native["content"] = [
                {
                    "type": "text",
                    "text": "Saved preview removed. Use view_image to read the current file.",
                }
            ]
        case _:
            return None
    return json.dumps(result, ensure_ascii=False, separators=(",", ":"))


def prune_images(database: Path, days: int, *, apply: bool = False) -> dict:
    if days < 0:
        raise ValueError("days must be nonnegative")
    now = time.time()
    cutoff = now - days * 86400
    uri = database.resolve().as_uri() + ("?mode=rw" if apply else "?mode=ro")
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as db:
        # Keep each batch of image pages in cache between reading and updating.
        db.execute("PRAGMA cache_size=-65536")
        # Read the covering index once. Release its snapshot before touching large payloads.
        ids = array(
            "q",
            (
                row[0]
                for row in db.execute(
                    f"""SELECT rowid FROM jobs INDEXED BY task_job_history
                WHERE tool='view_image' AND status='succeeded' AND updated<=:cutoff
                AND task_id IN ({_CLOSED}) ORDER BY rowid""",
                    {"cutoff": cutoff},
                )
            ),
        )
        attached = payloads.available(db)
        size_query = (
            "(SELECT length(body) FROM payload_refs r JOIN payloads p ON p.id=r.payload_id "
            "WHERE r.job_id=jobs.id)"
            if attached
            else "NULL"
        )
        count = saved = 0
        last = time.monotonic()
        for offset in range(0, len(ids), _BATCH):
            batch = ids[offset : offset + _BATCH]
            changes = []
            for key, jid, raw, size in db.execute(
                f"SELECT rowid,id,result,{size_query} FROM jobs WHERE rowid IN ({','.join('?' for _ in batch)}) "
                "AND tool='view_image' AND status='succeeded' AND result IS NOT NULL",
                batch,
            ):
                compact = _without_image(raw, now, size or 0)
                if compact is not None:
                    changes.append((key, jid, raw, compact, size or 0))
            # Recheck eligibility and the exact result after decoding outside the write lock.
            with db:
                for key, jid, raw, compact, size in changes:
                    if apply:
                        changed = db.execute(
                            f"""UPDATE jobs SET result=:compact WHERE rowid=:key AND id=:jid
                                AND tool='view_image' AND status='succeeded'
                                AND updated<=:cutoff AND result=:raw
                                AND EXISTS ({_CLOSED} AND id=jobs.task_id)""",
                            {
                                "key": key,
                                "jid": jid,
                                "raw": raw,
                                "compact": compact,
                                "cutoff": cutoff,
                            },
                        ).rowcount
                        if not changed:
                            continue
                        if size:
                            size = payloads.release(db, jid)
                    count += 1
                    saved += size + len(raw.encode()) - len(compact.encode())
            if time.monotonic() - last >= 30:
                logging.info("Checked %d/%d jobs, %d images", offset + len(batch), len(ids), count)
                last = time.monotonic()
        return {"dry_run": not apply, "images": count, "payload_bytes_saved": saved}
