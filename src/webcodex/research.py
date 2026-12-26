"""Export task-level snapshots without running Server migrations or loading tool results."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path


def export_research(
    database: Path,
    destination: Path,
    *,
    task_id: str | None = None,
    include_arguments: bool = False,
) -> dict:
    destination = destination.expanduser()
    destination.touch(mode=0o600, exist_ok=False)
    try:
        with closing(sqlite3.connect(destination, uri=True)) as db:
            db.execute("ATTACH DATABASE ? AS live", (database.resolve().as_uri() + "?mode=ro",))
            tasks = db.execute(
                "SELECT id FROM live.tasks WHERE ? IS NULL OR id=?", (task_id, task_id)
            ).fetchall()
            if task_id is not None and not tasks:
                raise ValueError("Task not found")
            db.executescript("""
                CREATE TABLE tasks (
                    id TEXT PRIMARY KEY, runner TEXT, project TEXT, title TEXT, status TEXT,
                    summary TEXT, created REAL, updated REAL, archived_at REAL
                );
                CREATE TABLE jobs (
                    sequence INTEGER PRIMARY KEY, id TEXT UNIQUE, task_id TEXT, tool TEXT,
                    status TEXT, created REAL, updated REAL, arguments TEXT,
                    claimed_at REAL, process_id TEXT
                );
                CREATE TABLE processes (
                    task_id TEXT, process_id TEXT, job_id TEXT, tool TEXT, status TEXT,
                    exit_code INTEGER, started_at REAL, observed_at REAL,
                    PRIMARY KEY(task_id,process_id)
                );
                CREATE TABLE events (
                    id INTEGER PRIMARY KEY, task_id TEXT, kind TEXT, data TEXT, created REAL
                );
            """)
            args = "arguments" if include_arguments else "NULL"
            # Commit per task so long exports do not pin the live WAL for the entire run.
            for key in tasks:
                with db:
                    db.execute(
                        "INSERT INTO tasks SELECT id,runner,project,title,status,summary,created,"
                        "updated,archived_at FROM live.tasks WHERE id=?",
                        key,
                    )
                    db.execute(
                        "INSERT INTO jobs SELECT rowid,id,task_id,tool,status,created,updated,"
                        f"{args},NULL,NULL FROM live.jobs INDEXED BY task_job_history WHERE task_id=?",
                        key,
                    )
                    db.execute(
                        """UPDATE jobs SET process_id=source.process_id
                           FROM live.jobs AS source INDEXED BY process_observations
                           WHERE source.task_id=? AND source.status='succeeded'
                           AND source.process_id IS NOT NULL AND source.tool IN
                           ('exec_command','read_process','cancel_process','skill_run','search_files')
                           AND jobs.sequence=source.rowid""",
                        key,
                    )
                    db.execute(
                        """UPDATE jobs SET claimed_at=e.created
                           FROM live.events e WHERE e.task_id=? AND e.kind='job.running'
                           AND jobs.task_id=e.task_id AND jobs.id=json_extract(e.data,'$.job_id')""",
                        key,
                    )
                    db.execute(
                        "INSERT INTO processes SELECT task_id,process_id,job_id,tool,status,"
                        "exit_code,started_at,observed_at FROM live.process_states WHERE task_id=?",
                        key,
                    )
                    db.execute(
                        "INSERT INTO events SELECT id,task_id,kind,data,created FROM live.events "
                        "WHERE task_id=? AND kind IN ('task.updated','task.research',"
                        "'task.instruction_added')",
                        key,
                    )
            db.executescript("""
                CREATE INDEX job_order ON jobs(task_id,sequence);
                CREATE INDEX event_order ON events(task_id,id);
                CREATE VIEW timings AS
                    SELECT sequence,id,task_id,tool,status,process_id,
                        claimed_at-created AS queue_seconds,
                        CASE WHEN status IN ('succeeded','failed','cancelled')
                             THEN updated-claimed_at END AS execution_seconds
                    FROM jobs;
                CREATE VIEW research AS
                    SELECT task_id,created,
                        json_extract(data,'$.ping_stack_version') AS ping_stack_version,
                        json_extract(data,'$.strategy') AS strategy,
                        json_extract(data,'$.model') AS model,
                        json_extract(data,'$.reasoning_effort') AS reasoning_effort,
                        json_extract(data,'$.validation') AS validation,
                        json_extract(data,'$.intervention') AS intervention
                    FROM events WHERE kind='task.research';
            """)
            return {
                name: db.execute(f"SELECT count(*) FROM {name}").fetchone()[0]
                for name in ("tasks", "jobs", "processes", "events", "research")
            }
    except BaseException:
        destination.unlink(missing_ok=True)
        raise
