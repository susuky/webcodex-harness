"""Binary image attachments and shared process pages in the Server transaction."""

from __future__ import annotations

import base64
import binascii
import sqlite3
import zlib

SCHEMA = """
CREATE TABLE IF NOT EXISTS payloads (
    id INTEGER PRIMARY KEY, task_id TEXT NOT NULL, process_id TEXT, cursor INTEGER,
    body BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS page_lookup ON payloads(task_id,process_id,cursor)
    WHERE process_id IS NOT NULL;
CREATE TABLE IF NOT EXISTS payload_refs (
    job_id TEXT PRIMARY KEY REFERENCES jobs(id), payload_id INTEGER NOT NULL REFERENCES payloads(id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS payload_users ON payload_refs(payload_id);
"""


def available(db: sqlite3.Connection) -> bool:
    # Standalone maintenance can target a database before the Server has upgraded it.
    return (
        db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='payload_refs'"
        ).fetchone()
        is not None
    )


def separate(db, job_id, task_id, tool, result):
    page = None
    process = cursor = None
    if tool == "view_image":
        match result.get("mcp_result"):
            case {"content": [{"type": "image", "data": str(data)} as image]} as native if data:
                try:
                    body = base64.b64decode(data, validate=True)
                except (ValueError, binascii.Error):
                    return result
                result = {**result, "mcp_result": {**native, "content": [{**image, "data": ""}]}}
            case _:
                return result
    elif tool in {"exec_command", "read_process", "cancel_process", "skill_run", "search_files"}:
        process, cursor = result.get("process_id"), result.get("cursor")
        output = result.get("output")
        if (
            not process
            or type(cursor) is not int
            or not 0 <= cursor < 2**63
            or not isinstance(output, str)
            or not output
        ):
            return result
        body = output.encode()
        # Two index entries and a page reference cost more than short terminal messages.
        if len(body) < 256:
            return result
        reference = {"job_id": job_id}
        if len(body) >= 1024:
            compressed = zlib.compress(body, level=1, wbits=-15)
            if len(compressed) + 24 < len(body):
                reference["encoding"] = "deflate"
                body = compressed
        page = db.execute(
            "SELECT id FROM payloads WHERE task_id=? AND process_id=? AND cursor=? AND body=?",
            (task_id, process, cursor, body),
        ).fetchone()
        result = {**result, "output": reference}
    else:
        return result
    key = (
        page[0]
        if page
        else db.execute(
            "INSERT INTO payloads(task_id,process_id,cursor,body) VALUES (?,?,?,?)",
            (task_id, process, cursor, body),
        ).lastrowid
    )
    db.execute("INSERT INTO payload_refs(job_id,payload_id) VALUES (?,?)", (job_id, key))
    return result


def restore(result, body, tool):
    if body is None:
        return
    if tool == "view_image":
        result["mcp_result"]["content"][0]["data"] = base64.b64encode(body).decode("ascii")
    else:
        if result["output"].get("encoding") == "deflate":
            body = zlib.decompress(body, wbits=-15)
        result["output"] = body.decode()


def release(db, job_id):
    row = db.execute(
        "DELETE FROM payload_refs WHERE job_id=? RETURNING payload_id", (job_id,)
    ).fetchone()
    if row is None:
        return 0
    removed = db.execute(
        "DELETE FROM payloads WHERE id=? AND NOT EXISTS (SELECT 1 FROM payload_refs WHERE payload_id=?) RETURNING length(body)",
        (row[0], row[0]),
    ).fetchone()
    return removed[0] if removed else 0
