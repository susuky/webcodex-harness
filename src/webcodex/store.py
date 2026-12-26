from __future__ import annotations

import json
import math
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Annotated, Literal

from pydantic import AfterValidator, ConfigDict, Field, ValidationError, model_validator

from . import __version__, payloads
from .config import StrictModel, identifier, private_dir

PROCESS_STATUSES = {"running", "completed", "failed", "timed_out", "interrupted", "cancelled"}
INTERNAL_OBSERVATION_PREFIXES = ("card-observe:", "manage-observe:", "watch:")
LEGACY_JOB_DEFAULTS = {
    "exec_command": {"timeout_seconds": 3600, "yield_time_ms": 500},
    "computer_screenshot": {"max_dimension": 1600},
}
_ACTIVITY_COLUMNS = """
    task_id TEXT NOT NULL REFERENCES tasks(id), trace_id TEXT NOT NULL,
    tool TEXT NOT NULL, started_at REAL NOT NULL, finished_at REAL,
    outcome TEXT NOT NULL CHECK(outcome IN (
        'running','returned','error','cancelled','interrupted'
    )), window_hash TEXT NOT NULL DEFAULT '', PRIMARY KEY(task_id,window_hash)
"""
ResultIdentifier = Annotated[str, Field(min_length=1, max_length=64), AfterValidator(identifier)]


class SubagentObservation(StrictModel):
    model_config = ConfigDict(extra="allow", strict=True)
    agent_id: ResultIdentifier
    status: Literal["running", "completed", "failed", "timed_out", "interrupted", "cancelled"]
    exit_code: Annotated[int, Field(ge=-(2**63), le=2**63 - 1)] | None = None


class RunnerResult(StrictModel):
    model_config = ConfigDict(extra="allow", strict=True)

    registered: bool = False
    project: Annotated[str, Field(min_length=1, max_length=129)] = ""
    process_id: ResultIdentifier = ""
    agent_id: ResultIdentifier = ""
    agents: Annotated[list[SubagentObservation], Field(max_length=100)] = Field(
        default_factory=list
    )
    status: str = ""
    exit_code: Annotated[int, Field(ge=-(2**63), le=2**63 - 1)] | None = None
    has_more: bool = False
    next_cursor: Annotated[int, Field(ge=0, le=2**63 - 1)] = 0

    @model_validator(mode="after")
    def valid_projection(self):
        if self.registered:
            parts = self.project.split("/")
            if len(parts) != 2:
                raise ValueError("A registered project requires an exact runner/project ID")
            for part in parts:
                identifier(part)
        if (
            self.process_id
            and "status" in self.model_fields_set
            and self.status not in PROCESS_STATUSES
        ):
            raise ValueError("A process result requires a valid process status")
        if self.agent_id and self.status not in PROCESS_STATUSES:
            raise ValueError("A subagent result requires a valid status")
        return self


PROCESS_PAGE = 128


class FinishedProcess(StrictModel):
    task_id: ResultIdentifier
    process_id: ResultIdentifier
    status: Literal["completed", "failed", "cancelled", "timed_out", "interrupted"]
    output_bytes: Annotated[int, Field(ge=0, le=2**63 - 1)]
    finished: Annotated[float, Field(ge=0, allow_inf_nan=False)]
    exit_code: Annotated[int | None, Field(ge=-(2**63), le=2**63 - 1)]


class ProcessSync(StrictModel):
    after: Annotated[list[ResultIdentifier], Field(min_length=2, max_length=2)] | None = None
    finished: list[FinishedProcess] = Field(default_factory=list, max_length=PROCESS_PAGE)


class RunnerCompletion(StrictModel):
    job_id: ResultIdentifier
    instance: ResultIdentifier
    status: Literal["succeeded", "failed", "unknown"]
    result: RunnerResult


class TaskArchived(ValueError):
    def __init__(self):
        super().__init__("Task is archived; restore it in the task center before continuing")


class TaskCardChanged(ValueError):
    """The saved task card has moved past the version being edited."""


class TaskInstructionRequired(ValueError):
    def __init__(self, task_id: str):
        super().__init__("Read the user's instructions before continuing this task")
        self.task_id = task_id


def require_unarchived(task: dict):
    if task["archived_at"] is not None:
        raise TaskArchived()


def new_id() -> str:
    return uuid.uuid4().hex


def reject_json_constant(value: str):
    raise ValueError("Non-finite JSON result")


class Store:
    def __init__(self, directory: Path):
        self._on_enqueue = None
        self._on_job_change = None
        self.db = sqlite3.connect(private_dir(directory) / "state.sqlite3")
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            PRAGMA foreign_keys=ON;
            PRAGMA busy_timeout=5000;
            CREATE TABLE IF NOT EXISTS metadata (
                key TEXT PRIMARY KEY, value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS runners (
                id TEXT PRIMARY KEY, instance TEXT NOT NULL,
                projects TEXT NOT NULL, seen REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS tasks (
                id TEXT PRIMARY KEY, owner TEXT NOT NULL, runner TEXT NOT NULL,
                project TEXT NOT NULL, binding TEXT NOT NULL, title TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'active', summary TEXT NOT NULL DEFAULT '',
                plan TEXT NOT NULL DEFAULT '[]', created REAL NOT NULL, updated REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS task_instructions (
                id INTEGER PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(id),
                instruction TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS instructions_by_task ON task_instructions(task_id,id);
            CREATE TABLE IF NOT EXISTS task_instruction_reads (
                task_id TEXT NOT NULL REFERENCES tasks(id), window_hash TEXT NOT NULL,
                instruction_id INTEGER NOT NULL, PRIMARY KEY(task_id, window_hash)
            );
            CREATE TABLE IF NOT EXISTS task_handoffs (
                task_id TEXT PRIMARY KEY REFERENCES tasks(id),
                snapshot TEXT NOT NULL, updated REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(id),
                owner TEXT NOT NULL, runner TEXT NOT NULL, project TEXT NOT NULL,
                binding TEXT NOT NULL, tool TEXT NOT NULL, arguments TEXT NOT NULL,
                status TEXT NOT NULL, instance TEXT, result TEXT,
                approved INTEGER NOT NULL DEFAULT 0,
                request_id TEXT, created REAL NOT NULL, updated REAL NOT NULL,
                UNIQUE(owner, task_id, request_id)
            );
            CREATE INDEX IF NOT EXISTS queue ON jobs(runner, status, created);
            CREATE INDEX IF NOT EXISTS pending_jobs ON jobs(owner)
                WHERE status IN ('queued','pending_approval','running');
            CREATE INDEX IF NOT EXISTS task_jobs ON jobs(task_id, updated);
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL REFERENCES tasks(id),
                kind TEXT NOT NULL, data TEXT NOT NULL, created REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS task_events ON events(task_id, id);
            CREATE TABLE IF NOT EXISTS questions (
                id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(id),
                question TEXT NOT NULL, answer TEXT, created REAL NOT NULL
            );
        """)
        self.db.executescript(payloads.SCHEMA)
        # Keep added columns and their backfill atomic across interrupted startup.
        self.db.execute("BEGIN IMMEDIATE")
        self.db.execute(f"CREATE TABLE IF NOT EXISTS task_tool_activity ({_ACTIVITY_COLUMNS})")
        process_columns_added = False
        for table, column, declaration in (
            ("runners", "project_roots", "TEXT NOT NULL DEFAULT '{}'"),
            ("tasks", "kind", "TEXT NOT NULL DEFAULT 'coding'"),
            ("tasks", "request_id", "TEXT"),
            ("tasks", "archived_at", "REAL"),
            ("jobs", "process_id", "TEXT"),
            ("jobs", "process_status", "TEXT"),
            ("jobs", "process_exit_code", "INTEGER"),
            ("task_tool_activity", "window_hash", "TEXT"),
        ):
            if column not in {r[1] for r in self.db.execute(f"PRAGMA table_info({table})")}:
                self.db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")
                process_columns_added |= table == "jobs"
        if not any(
            row[1] == "window_hash" and row[5]
            for row in self.db.execute("PRAGMA table_info(task_tool_activity)")
        ):
            self.db.execute("ALTER TABLE task_tool_activity RENAME TO old_task_tool_activity")
            self.db.execute(f"CREATE TABLE task_tool_activity ({_ACTIVITY_COLUMNS})")
            self.db.execute(
                "INSERT INTO task_tool_activity "
                "SELECT task_id,trace_id,tool,started_at,finished_at,outcome,coalesce(window_hash,'') "
                "FROM old_task_tool_activity"
            )
            self.db.execute("DROP TABLE old_task_tool_activity")
        if process_columns_added:
            # Parse old payloads once; progress queries then read only their small projection.
            for row in self.db.execute(
                "SELECT id,result FROM jobs WHERE status='succeeded' AND result IS NOT NULL "
                "AND tool IN ('exec_command','read_process','cancel_process','skill_run','search_files')"
            ):
                try:
                    result = RunnerResult.model_validate(
                        json.loads(row["result"], parse_constant=reject_json_constant), strict=True
                    )
                except (ValueError, TypeError):
                    continue
                if result.process_id and result.status:
                    self.db.execute(
                        "UPDATE jobs SET process_id=?,process_status=?,process_exit_code=? WHERE id=?",
                        (result.process_id, result.status, result.exit_code, row["id"]),
                    )
        self.db.execute(
            "CREATE INDEX IF NOT EXISTS process_observations ON jobs "
            "(task_id,process_id,updated DESC,id DESC,created,process_status,process_exit_code) "
            "WHERE status='succeeded' AND process_id IS NOT NULL "
            "AND tool IN ('exec_command','read_process','cancel_process','skill_run','search_files')"
        )
        self.db.execute(
            "CREATE INDEX IF NOT EXISTS process_history ON jobs "
            "(task_id,process_id,CASE WHEN json_valid(result) "
            "THEN CASE WHEN json_type(result,'$.next_cursor')='integer' "
            "THEN max(0,json_extract(result,'$.next_cursor')) ELSE 0 END ELSE 0 END,request_id) "
            "WHERE status='succeeded' AND process_id IS NOT NULL"
        )
        self.db.execute(
            "CREATE INDEX IF NOT EXISTS task_job_history ON jobs "
            "(task_id,created DESC,id,tool,status,updated)"
        )
        self.db.execute(
            "CREATE INDEX IF NOT EXISTS latest_task_activity ON task_tool_activity "
            "(task_id,coalesce(finished_at,started_at) DESC)"
        )
        created_process_states = not self.one(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='process_states'"
        )
        if created_process_states:
            self.db.execute(
                "CREATE TABLE process_states ("
                "task_id TEXT NOT NULL REFERENCES tasks(id), process_id TEXT NOT NULL,"
                "job_id TEXT NOT NULL REFERENCES jobs(id), tool TEXT NOT NULL, status TEXT NOT NULL,"
                "exit_code INTEGER, started_at REAL NOT NULL, observed_at REAL NOT NULL,"
                "PRIMARY KEY(task_id,process_id))"
            )
            # Backfill the existing small metadata index once. Saved command/image payloads stay put.
            self.db.execute(
                "INSERT INTO process_states "
                "SELECT first.task_id,first.process_id,latest.id,latest.tool,latest.process_status,"
                "latest.process_exit_code,first.started_at,latest.updated "
                "FROM (SELECT task_id,process_id,min(created) AS started_at "
                "FROM jobs INDEXED BY process_observations "
                "WHERE status='succeeded' AND process_id IS NOT NULL "
                "AND tool IN ('exec_command','read_process','cancel_process','skill_run','search_files') "
                "GROUP BY task_id,process_id) first JOIN jobs latest ON latest.id=("
                "SELECT id FROM jobs WHERE task_id=first.task_id AND process_id=first.process_id "
                "AND status='succeeded' "
                "AND tool IN ('exec_command','read_process','cancel_process','skill_run','search_files') "
                "ORDER BY updated DESC,id DESC LIMIT 1)"
            )
            if self.one(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='agent_observations'"
            ):
                self.db.execute(
                    "INSERT OR REPLACE INTO process_states "
                    "SELECT task_id,agent_id,job_id,'subagent_get',status,exit_code,created,updated "
                    "FROM agent_observations"
                )
                self.db.execute("DROP TABLE agent_observations")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS process_tails ("
            "task_id TEXT NOT NULL, process_id TEXT NOT NULL, job_id TEXT NOT NULL,"
            "bytes INTEGER NOT NULL, PRIMARY KEY(task_id,process_id)) WITHOUT ROWID"
        )
        self.db.execute(
            "CREATE INDEX IF NOT EXISTS recent_process_states ON process_states "
            "(task_id,started_at DESC,process_id)"
        )
        self.db.execute(
            "CREATE INDEX IF NOT EXISTS running_process_states ON process_states "
            "(task_id,observed_at) WHERE status='running'"
        )
        if created_process_states or not self.one(
            "SELECT 1 FROM metadata WHERE key='terminal_process_states'"
        ):
            # Repair running rows that were overwritten by a delayed delivery.
            self.db.execute("""
                WITH terminal AS (
                    SELECT state.task_id,state.process_id,job.id,job.tool,
                        job.process_status,job.process_exit_code,job.updated
                    FROM process_states state JOIN jobs job ON job.id=(
                        SELECT id FROM jobs INDEXED BY process_observations
                        WHERE task_id=state.task_id AND process_id=state.process_id
                          AND status='succeeded' AND process_status!='running'
                          AND tool IN ('exec_command','read_process','cancel_process','skill_run','search_files')
                        ORDER BY updated DESC,id DESC LIMIT 1
                    )
                    WHERE state.status='running' AND state.tool!='subagent_get'
                )
                UPDATE process_states AS state
                SET job_id=terminal.id,tool=terminal.tool,status=terminal.process_status,
                    exit_code=terminal.process_exit_code,observed_at=terminal.updated
                FROM terminal
                WHERE state.task_id=terminal.task_id AND state.process_id=terminal.process_id
            """)
            self.db.execute(
                "INSERT OR IGNORE INTO metadata(key,value) VALUES ('terminal_process_states','1')"
            )
        self.db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS task_requests ON tasks(owner,request_id) "
            "WHERE request_id IS NOT NULL"
        )
        self.db.execute(
            "INSERT OR IGNORE INTO metadata(key,value) VALUES ('service_id',?)", (new_id(),)
        )
        self.db.commit()
        self.service = {
            "id": self.one("SELECT value FROM metadata WHERE key='service_id'")["value"],
            "product": "webcodex-harness",
            "version": __version__,
        }

    def one(self, sql, params=()) -> dict | None:
        row = self.db.execute(sql, params).fetchone()
        if row is None:
            return None
        data = dict(row)
        for key in ["projects", "project_roots", "plan", "arguments", "result", "data"]:
            if key in data and data[key] is not None:
                try:
                    data[key] = (
                        json.loads(data[key], parse_constant=reject_json_constant)
                        if key == "result"
                        else json.loads(data[key])
                    )
                except ValueError:
                    if key != "result":
                        raise
                    # job() reports legacy corruption without changing accepted execution state.
        return data

    def rows(self, sql, params=()) -> list[dict]:
        return [dict(row) for row in self.db.execute(sql, params)]

    def event(self, task: str, kind: str, data: dict):
        self.db.execute(
            "INSERT INTO events(task_id,kind,data,created) VALUES (?,?,?,?)",
            (task, kind, json.dumps(data, ensure_ascii=False), time.time()),
        )

    def start_tool_activity(
        self,
        task_id: str,
        trace_id: str,
        tool: str,
        started_at: float,
        *,
        late_bound: bool = False,
        window: str | None = None,
    ):
        comparison = ">" if late_bound else ">="
        with self.db:
            self.db.execute(
                "INSERT INTO task_tool_activity "
                "(task_id,trace_id,tool,started_at,finished_at,outcome,window_hash) "
                "VALUES (?,?,?,?,NULL,'running',?) "
                "ON CONFLICT(task_id,window_hash) DO UPDATE SET trace_id=excluded.trace_id,tool=excluded.tool,"
                "started_at=excluded.started_at,finished_at=NULL,outcome='running' "
                f"WHERE excluded.started_at {comparison} task_tool_activity.started_at",
                (task_id, trace_id, tool, started_at, window or ""),
            )

    def finish_tool_activity(self, task_id: str, trace_id: str, started_at: float, outcome: str):
        with self.db:
            self.db.execute(
                "UPDATE task_tool_activity SET outcome=?,finished_at=? "
                "WHERE task_id=? AND trace_id=? AND started_at=? AND outcome='running'",
                (outcome, time.time(), task_id, trace_id, started_at),
            )

    def interrupt_tool_activity(self):
        with self.db:
            self.db.execute(
                "UPDATE task_tool_activity SET outcome='interrupted',finished_at=? "
                "WHERE outcome='running'",
                (time.time(),),
            )

    def tool_activity(self, task_id: str, window: str | None = None) -> dict | None:
        try:
            return self.one(
                "SELECT tool,started_at,finished_at,outcome FROM task_tool_activity "
                "WHERE task_id=? AND window_hash=?",
                (task_id, window or ""),
            )
        except sqlite3.Error:
            return None

    def register(
        self,
        runner: str,
        instance: str,
        projects: dict,
        known_jobs: list[str] | None = None,
        project_roots: dict | None = None,
        refresh_inventory: bool = False,
    ):
        now = time.time()
        previous = self.one("SELECT * FROM runners WHERE id=?", (runner,))
        if refresh_inventory and (not previous or previous["instance"] != instance):
            raise ValueError("Runner must register this instance before refreshing its inventory")
        if previous and previous["instance"] != instance and now - previous["seen"] < 15:
            raise ValueError(
                "Another Runner instance is still connected; retry after its lease expires"
            )
        changed_jobs = []
        with self.db:
            if previous and not refresh_inventory:
                for job in self.rows(
                    "SELECT id, task_id FROM jobs WHERE runner=? AND status='running'", (runner,)
                ):
                    if previous["instance"] == instance and job["id"] in (known_jobs or []):
                        continue
                    self.db.execute(
                        "UPDATE jobs SET status='unknown',process_id=NULL,process_status=NULL,"
                        "process_exit_code=NULL,updated=? WHERE id=?",
                        (now, job["id"]),
                    )
                    self.event(job["task_id"], "job.unknown", {"job_id": job["id"]})
                    changed_jobs.append(job["id"])
            self.db.execute(
                "INSERT INTO runners(id,instance,projects,seen,project_roots) VALUES (?,?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET instance=excluded.instance,projects=excluded.projects,"
                "seen=excluded.seen,project_roots=excluded.project_roots",
                (runner, instance, json.dumps(projects), now, json.dumps(project_roots or {})),
            )
        if self._on_job_change:
            for job_id in changed_jobs:
                self._on_job_change(job_id)

    def inventory(self, *, roots: bool = False) -> list[dict]:
        result = []
        for row in self.rows("SELECT * FROM runners ORDER BY id"):
            entries = json.loads(row["project_roots"] if roots else row["projects"])
            for project, value in entries.items():
                result.append(
                    {
                        "id": row["id"] + "/" + project,
                        "online": time.time() - row["seen"] < 15,
                        "binding": value["binding"] if roots else value,
                        **({"projects": value["projects"]} if roots else {}),
                    }
                )
        return result

    def create_task(
        self,
        owner: str,
        project: str,
        title: str,
        kind: str = "coding",
        request_id: str | None = None,
    ) -> dict:
        runner, name = project.split("/", 1)
        row = self.one("SELECT * FROM runners WHERE id=?", (runner,))
        entries = (row["project_roots"] if kind == "project" else row["projects"]) if row else {}
        if name not in entries:
            raise ValueError("Project is not registered; start its Runner first")
        binding = entries[name]["binding"] if kind == "project" else entries[name]
        if request_id is not None:
            previous = self.one(
                "SELECT * FROM tasks WHERE owner=? AND request_id=?", (owner, request_id)
            )
            if previous:
                if (
                    previous["runner"],
                    previous["project"],
                    previous["title"],
                    previous["kind"],
                    previous["binding"],
                ) != (runner, name, title, kind, binding):
                    raise ValueError(
                        "request_id already belongs to a different task or project revision"
                    )
                return previous
        if kind == "project":
            previous = self.one(
                "SELECT id FROM tasks WHERE owner=? AND runner=? AND project=? AND binding=? "
                "AND kind='project' AND archived_at IS NULL ORDER BY created DESC,rowid DESC LIMIT 1",
                (owner, runner, name, binding),
            )
            if previous:
                return self.task(previous["id"], owner)
        task, now = new_id(), time.time()
        self.db.execute("BEGIN IMMEDIATE")
        with self.db:
            # Windows clocks can share a tick. Remote lists only have timestamps and random IDs.
            latest = self.one("SELECT created FROM tasks ORDER BY rowid DESC LIMIT 1")
            if latest and now <= latest["created"]:
                now = math.nextafter(latest["created"], math.inf)
            self.db.execute(
                "INSERT INTO tasks(id,owner,runner,project,binding,title,created,updated,kind,request_id) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (task, owner, runner, name, binding, title, now, now, kind, request_id),
            )
            self.event(task, "task.created", {"title": title})
        return self.task(task, owner)

    def task(self, task_id: str, owner: str) -> dict:
        row = self.one("SELECT * FROM tasks WHERE id=? AND owner=?", (task_id, owner))
        if row is None:
            raise ValueError("Task not found")
        return row

    def latest_task_instruction_id(self, task_id: str) -> int | None:
        row = self.one(
            "SELECT id FROM task_instructions WHERE task_id=? ORDER BY id DESC LIMIT 1",
            (task_id,),
        )
        return row["id"] if row else None

    def last_read_instruction_id(self, task_id: str, window: str | None) -> int:
        if window is None:
            return 0
        row = self.one(
            "SELECT instruction_id FROM task_instruction_reads WHERE task_id=? AND window_hash=?",
            (task_id, window),
        )
        return row["instruction_id"] if row else 0

    def task_instructions(self, task_id: str, window: str | None) -> list[dict]:
        # Include the last directive seen so a repeated read can recover its text.
        return self.rows(
            "SELECT id,instruction FROM task_instructions WHERE task_id=? AND id>=? ORDER BY id",
            (task_id, self.last_read_instruction_id(task_id, window)),
        )

    def mark_instructions_read(self, task_id: str, window: str, instruction_id: int):
        with self.db:
            self.db.execute(
                "INSERT INTO task_instruction_reads(task_id,window_hash,instruction_id) VALUES (?,?,?) "
                "ON CONFLICT(task_id,window_hash) DO UPDATE SET instruction_id=excluded.instruction_id "
                "WHERE excluded.instruction_id>task_instruction_reads.instruction_id",
                (task_id, window, instruction_id),
            )

    def unread_instruction_id(
        self, task_id: str, window: str | None, instruction_id: int | None
    ) -> int | None:
        latest = self.latest_task_instruction_id(task_id)
        if latest is None:
            return None
        if instruction_id is None:
            instruction_id = self.last_read_instruction_id(task_id, window)
        return latest if instruction_id != latest else None

    def update_task(
        self,
        task_id: str,
        owner: str,
        status: str | None,
        summary: str | None,
        plan: list | None,
        *,
        expected_updated: float | None = None,
        handoff: dict | None = None,
        window: str | None = None,
        user_instruction: str | None = None,
        research: dict[str, str] | None = None,
        instruction_id: int | None = None,
    ) -> dict:
        self.db.execute("BEGIN IMMEDIATE")
        with self.db:
            task = self.task(task_id, owner)
            require_unarchived(task)
            if user_instruction is None and self.unread_instruction_id(
                task_id, window, instruction_id
            ):
                raise TaskInstructionRequired(task_id)
            if expected_updated is not None and task["updated"] != expected_updated:
                raise TaskCardChanged()
            if status is not None or summary is not None or plan is not None or handoff:
                updated = max(time.time(), math.nextafter(task["updated"], math.inf))
                self.db.execute(
                    "UPDATE tasks SET status=coalesce(?,status), summary=coalesce(?,summary), "
                    "plan=coalesce(?,plan), updated=? WHERE id=?",
                    (
                        status,
                        summary,
                        json.dumps(plan) if plan is not None else None,
                        updated,
                        task_id,
                    ),
                )
                if handoff:
                    self.db.execute(
                        "INSERT INTO task_handoffs(task_id,snapshot,updated) VALUES (?,?,?) "
                        "ON CONFLICT(task_id) DO UPDATE SET "
                        "snapshot=json_patch(task_handoffs.snapshot,excluded.snapshot), "
                        "updated=excluded.updated",
                        (task_id, json.dumps(handoff, ensure_ascii=False), updated),
                    )
                self.event(task_id, "task.updated", {"status": status or task["status"]})
                task = self.task(task_id, owner)
            if research:
                self.event(task_id, "task.research", research)
            if user_instruction is not None:
                published = self.db.execute(
                    "INSERT INTO task_instructions(task_id,instruction) VALUES (?,?)",
                    (task_id, user_instruction),
                ).lastrowid
                self.event(task_id, "task.instruction_added", {"instruction_id": published})
                task["instruction_id"] = published
            return task

    def enqueue(
        self,
        task: dict,
        tool: str,
        arguments: dict,
        request_id: str | None,
        limit: int,
        *,
        allow_completed: bool = False,
        defaulted_arguments: frozenset[str] = frozenset(),
        check_instructions: bool = False,
        window: str | None = None,
        instruction_id: int | None = None,
    ) -> dict:
        encoded = json.dumps(arguments, sort_keys=True, ensure_ascii=False)
        existing_job_id = None
        new_job_id = None
        self.db.execute("BEGIN IMMEDIATE")
        try:
            current = self.one(
                "SELECT archived_at,status FROM tasks WHERE id=? AND owner=?",
                (task["id"], task["owner"]),
            )
            if current is None:
                raise ValueError("Task not found")
            require_unarchived(current)
            if request_id:
                old = self.one(
                    "SELECT id,tool,arguments FROM jobs WHERE owner=? AND task_id=? AND request_id=?",
                    (task["owner"], task["id"], request_id),
                )
                if old:
                    previous = old["arguments"]
                    if old["tool"] == tool:
                        for key, value in LEGACY_JOB_DEFAULTS.get(tool, {}).items():
                            if previous.get(key) == value:
                                if key not in arguments:
                                    del previous[key]
                                elif key in defaulted_arguments:
                                    previous[key] = arguments[key]
                    if old["tool"] != tool or previous != arguments:
                        raise ValueError("request_id already belongs to a different call")
                    existing_job_id = old["id"]
            if existing_job_id is None:
                if check_instructions and self.unread_instruction_id(
                    task["id"], window, instruction_id
                ):
                    raise TaskInstructionRequired(task["id"])
                if current["status"] == "completed" and not allow_completed:
                    raise ValueError("Task is completed; use task_update to reopen it first")
                runner = self.one("SELECT * FROM runners WHERE id=?", (task["runner"],))
                binding = (
                    runner["project_roots"].get(task["project"], {}).get("binding")
                    if runner and task["kind"] == "project"
                    else runner["projects"].get(task["project"])
                    if runner
                    else None
                )
                if binding != task["binding"]:
                    raise ValueError("Project root changed; create a new task for the new root")
                count = self.db.execute(
                    "SELECT count(*) FROM jobs JOIN tasks ON tasks.id=jobs.task_id WHERE jobs.owner=? "
                    "AND jobs.status IN ('queued','pending_approval','running') "
                    "AND (jobs.status='running' OR tasks.archived_at IS NULL)",
                    (task["owner"],),
                ).fetchone()[0]
                if count >= limit:
                    raise ValueError(
                        "Too many unfinished jobs; finish or cancel existing jobs first"
                    )
                new_job_id, now = new_id(), time.time()
                status = "queued"
                self.db.execute(
                    "INSERT INTO jobs(id,task_id,owner,runner,project,binding,tool,arguments,status,"
                    "request_id,created,updated) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        new_job_id,
                        task["id"],
                        task["owner"],
                        task["runner"],
                        task["project"],
                        task["binding"],
                        tool,
                        encoded,
                        status,
                        request_id,
                        now,
                        now,
                    ),
                )
                self.event(task["id"], "job." + status, {"job_id": new_job_id, "tool": tool})
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise
        if existing_job_id is not None:
            return self.job(existing_job_id, task["owner"])
        if self._on_enqueue:
            self._on_enqueue(task["runner"])
        return self.job(new_job_id, task["owner"])

    def process_output_cursors(self, task_id: str, process_id: str) -> dict:
        """Keep UI observations separate from output returned by model tool calls."""
        return self.one(
            "WITH observations AS (SELECT request_id,"
            "CASE WHEN json_valid(result) THEN CASE WHEN json_type(result,'$.next_cursor')='integer' "
            "THEN max(0,json_extract(result,'$.next_cursor')) ELSE 0 END ELSE 0 END AS cursor "
            "FROM jobs WHERE task_id=? AND process_id=? AND status='succeeded') "
            "SELECT coalesce(max(cursor),0) AS confirmed_end,"
            "coalesce(max(CASE WHEN request_id IS NULL OR NOT "
            "(instr(request_id,'card-observe:')=1 OR instr(request_id,'manage-observe:')=1 "
            "OR instr(request_id,'watch:')=1) THEN cursor ELSE 0 END),0) AS model_cursor "
            "FROM observations",
            (task_id, process_id),
        )

    def job(self, job_id: str, owner: str) -> dict:
        row = self.one(
            "SELECT id,task_id,owner,runner,project,tool,status,result,approved,request_id,created,"
            "updated, (SELECT body FROM payload_refs r JOIN payloads p ON p.id=r.payload_id "
            "WHERE r.job_id=jobs.id) AS payload_body FROM jobs WHERE id=? AND owner=?",
            (job_id, owner),
        )
        if row is None:
            raise ValueError("Job not found")
        body = row.pop("payload_body")
        row["job_id"] = row.pop("id")
        row["service"] = self.service
        row["outcome"] = row["status"]
        if row["status"] in {"queued", "running"}:
            runner = self.one("SELECT seen FROM runners WHERE id=?", (row["runner"],))
            row["runner_online"] = bool(runner and time.time() - runner["seen"] < 15)
            row["next_step"] = (
                "Runner offline; wait and do not resubmit."
                if not row["runner_online"]
                else "Keep calling next_action in this turn until finished; do not end the turn while waiting."
            )
            row["next_action"] = {
                "tool": "job_get",
                "arguments": {"job_id": job_id, "wait_seconds": 20},
            }
        elif row["status"] == "unknown":
            row["next_step"] = "Outcome uncertain; inspect repo/process state before retrying."
        try:
            absent = row["result"] is None and row["status"] not in {"succeeded", "failed"}
            RunnerResult.model_validate({} if absent else row["result"], strict=True)
        except ValidationError:
            row["result"] = {
                "error": "Saved result unavailable; inspect original execution before retrying.",
                "error_type": "InvalidStoredResult",
            }
            row["next_step"] = "Saved result unavailable; do not replay."
            return row
        result = row["result"] or {}
        payloads.restore(result, body, row["tool"])
        if row["status"] == "succeeded" and result.get("registered") is True:
            row["next_action"] = {
                "tool": "work_on_project",
                "arguments": {
                    "project": result["project"],
                    "title": "開發：" + result["project"],
                    "request_id": "start:" + job_id,
                },
            }
            row["next_step"] = "Project registered; follow next_action to start coding."
        if row["status"] == "succeeded" and result.get("process_id") and "status" in result:
            row["outcome"] = result["status"]
            cursor = result.get("next_cursor", 0)
            unread = bool(result.get("has_more"))
            if (row.get("request_id") or "").startswith(INTERNAL_OBSERVATION_PREFIXES):
                cursors = self.process_output_cursors(row["task_id"], result["process_id"])
                cursor = cursors["model_cursor"]
                unread = cursors["confirmed_end"] > cursor or (
                    bool(result.get("has_more")) and cursor <= result.get("next_cursor", 0)
                )
                row["output_cursor"] = cursor
                row["unread_output"] = unread
            if result["status"] == "running" or unread:
                row["next_action"] = {
                    "tool": "read_process",
                    "arguments": {
                        "task_id": row["task_id"],
                        "process_id": result["process_id"],
                        "cursor": cursor,
                        "wait_seconds": 1 if unread else 20,
                    },
                }
                row["next_step"] = (
                    "Keep calling next_action in this turn until finished "
                    "(do not end the turn while waiting); check outcome/exit_code/output."
                )
            elif result["status"] != "completed" or result.get("exit_code") not in (None, 0):
                row["next_step"] = "Command did not succeed; inspect outcome, exit_code and output."
        if row["status"] == "succeeded" and result.get("agent_id"):
            row["outcome"] = result["status"]
            row["next_step"] = "Legacy worker observation; check status and collect final output."
            if result["status"] == "running":
                row["next_action"] = {
                    "tool": "read_process",
                    "arguments": {
                        "task_id": row["task_id"],
                        "process_id": result["agent_id"],
                        "wait_seconds": 20,
                    },
                }
            else:
                row.pop("next_action", None)
        return row

    def task_activity(self, task: dict, *, include_output: bool = True) -> dict:
        """Describe durable observations without treating the saved handoff as live state."""
        task_id = task["id"]
        last = self.one("SELECT max(updated) AS updated FROM jobs WHERE task_id=?", (task_id,))
        # Keep the partial-index IN order and index hint; task_jobs scans completed history.
        pending_count = self.one(
            "SELECT count(*) AS count FROM jobs INDEXED BY pending_jobs WHERE owner=? AND task_id=? "
            "AND status IN ('queued','pending_approval','running')",
            (task["owner"], task_id),
        )["count"]
        pending = [
            self.job(row["id"], task["owner"])
            for row in self.rows(
                "SELECT id FROM jobs INDEXED BY pending_jobs WHERE owner=? AND task_id=? "
                "AND status IN ('queued','pending_approval','running') "
                "ORDER BY status='pending_approval' DESC,created LIMIT 100",
                (task["owner"], task_id),
            )
        ]
        processes = self.rows(
            "SELECT p.job_id,p.tool,p.observed_at,p.started_at,p.process_id,p.status,p.exit_code,"
            "tail.bytes AS synced_bytes FROM process_states p LEFT JOIN process_tails tail "
            "ON p.task_id=tail.task_id AND p.process_id=tail.process_id AND p.job_id=tail.job_id "
            "WHERE p.task_id=? ORDER BY p.started_at DESC,p.process_id LIMIT 100",
            (task_id,),
        )
        for process in processes:
            if process["synced_bytes"] is None:
                del process["synced_bytes"]
        work = self.one(
            "SELECT count(*) AS running_count,min(observed_at) AS observed_at "
            "FROM process_states WHERE task_id=? AND status='running'",
            (task_id,),
        )
        work["pending_count"] = pending_count
        return {
            "summary_stale": bool(last["updated"] and last["updated"] > task["updated"]),
            "last_job_update": last["updated"],
            "pending_jobs": pending,
            "pending_jobs_truncated": pending_count > len(pending),
            "process_observations": processes,
            "latest_execution": self.current_execution(processes[0], task["owner"])
            if include_output and processes
            else None,
            "work": work,
        }

    def current_execution(self, process: dict, owner: str) -> dict:
        job = self.job(process["job_id"], owner)
        if "synced_bytes" in process and job["outcome"] == "running":
            # Only overlay live progress; explicit job_get still replays its original observation.
            result = job["result"]
            cursor = job.get("output_cursor", result.get("next_cursor", 0))
            unread = process["synced_bytes"] > cursor
            result.update(status=process["status"], exit_code=process["exit_code"], has_more=unread)
            result["total_bytes"] = max(result.get("total_bytes", 0), process["synced_bytes"])
            job.update(outcome=process["status"], unread_output=unread)
            if unread:
                job["next_action"]["arguments"]["wait_seconds"] = 0
            else:
                job.pop("next_action", None)
                job.pop("next_step", None)
        return job

    def running_processes(self, task_id: str) -> list[dict]:
        """Read live processes directly, including those outside the recent detail page."""
        return self.rows(
            "SELECT job_id,tool,observed_at,started_at,process_id,status,exit_code "
            "FROM process_states WHERE task_id=? AND status='running'",
            (task_id,),
        )

    def observe_process(
        self,
        task_id,
        process_id,
        job_id,
        tool,
        status,
        exit_code,
        started_at,
        observed_at,
        *,
        has_more=False,
    ):
        updated = self.db.execute(
            "INSERT INTO process_states VALUES (?,?,?,?,?,?,?,?) "
            "ON CONFLICT(task_id,process_id) DO UPDATE SET job_id=excluded.job_id,"
            "tool=CASE WHEN process_states.tool='subagent_get' THEN process_states.tool "
            "ELSE excluded.tool END,status=excluded.status,exit_code=excluded.exit_code,"
            "started_at=min(process_states.started_at,excluded.started_at),"
            "observed_at=excluded.observed_at "
            "WHERE process_states.status='running' OR (excluded.status!='running' "
            "AND (process_states.tool!='subagent_get' OR excluded.tool='subagent_get'))",
            (task_id, process_id, job_id, tool, status, exit_code, started_at, observed_at),
        ).rowcount
        if updated and tool in {"read_process", "cancel_process"} and status != "running":
            if has_more:
                self.db.execute(
                    "UPDATE process_tails SET job_id=? WHERE task_id=? AND process_id=?",
                    (job_id, task_id, process_id),
                )
            else:
                self.db.execute(
                    "DELETE FROM process_tails WHERE task_id=? AND process_id=?",
                    (task_id, process_id),
                )
        if not updated:
            # A delayed start can fill in the original start time without reopening the process.
            self.db.execute(
                "UPDATE process_states SET started_at=? "
                "WHERE task_id=? AND process_id=? AND started_at>?",
                (started_at, task_id, process_id, started_at),
            )

    def sync_processes(self, runner: str, sync: ProcessSync) -> dict:
        # The caller has just validated the polling instance. Update only the live
        # projection: job results are historical observations and remain immutable.
        if sync.finished:
            now = time.time()
            with self.db:
                for p in sync.finished:
                    updated = self.db.execute(
                        "UPDATE process_states SET status=?,exit_code=?,observed_at=max(observed_at,?) "
                        "WHERE task_id=? AND process_id=? AND status='running' "
                        "AND tool!='subagent_get' AND EXISTS (SELECT 1 FROM tasks "
                        "WHERE id=process_states.task_id AND runner=?) RETURNING job_id",
                        (
                            p.status,
                            p.exit_code,
                            min(now, p.finished),
                            p.task_id,
                            p.process_id,
                            runner,
                        ),
                    ).fetchone()
                    if updated:
                        self.db.execute(
                            "INSERT OR REPLACE INTO process_tails VALUES (?,?,?,?)",
                            (p.task_id, p.process_id, updated[0], p.output_bytes),
                        )
        # Missing Runner rows must not starve later entries. Wrap on the final page.
        checks = self.rows(
            "SELECT p.task_id,p.process_id FROM process_states p INDEXED BY running_process_states "
            "JOIN tasks t ON t.id=p.task_id WHERE p.status='running' AND t.runner=? "
            "AND p.tool!='subagent_get' AND (p.task_id,p.process_id)>(?,?) "
            "ORDER BY p.task_id,p.process_id LIMIT ?",
            (runner, *(sync.after or ("", "")), PROCESS_PAGE),
        )
        after = None
        if len(checks) == PROCESS_PAGE:
            after = [checks[-1]["task_id"], checks[-1]["process_id"]]
        return {"checks": checks, "after": after}

    def claim(self, runner_id: str, instance: str, limit: int) -> list[dict]:
        runner = self.one("SELECT * FROM runners WHERE id=?", (runner_id,))
        if not runner or runner["instance"] != instance:
            raise ValueError("Runner must register this instance before polling")
        result = []
        changed_jobs = []
        now = time.time()
        with self.db:
            # Long-poll checks run every 100 ms; persist only the five-second heartbeat.
            if now - runner["seen"] >= 5:
                self.db.execute("UPDATE runners SET seen=? WHERE id=?", (now, runner_id))
            for row in self.rows(
                "SELECT jobs.id FROM jobs JOIN tasks ON tasks.id=jobs.task_id "
                "WHERE jobs.runner=? AND jobs.status='queued' AND tasks.archived_at IS NULL "
                "ORDER BY jobs.created LIMIT ?",
                (runner_id, limit),
            ):
                job = self.one("SELECT * FROM jobs WHERE id=?", (row["id"],))
                job["kind"] = self.one("SELECT kind FROM tasks WHERE id=?", (job["task_id"],))[
                    "kind"
                ]
                binding = (
                    runner["project_roots"].get(job["project"], {}).get("binding")
                    if job["kind"] == "project"
                    else runner["projects"].get(job["project"])
                )
                if binding != job["binding"]:
                    self.db.execute(
                        "UPDATE jobs SET status='failed',result=?,process_id=NULL,process_status=NULL,"
                        "process_exit_code=NULL,updated=? WHERE id=?",
                        (
                            json.dumps({"error": "Project binding changed; job was not executed"}),
                            time.time(),
                            job["id"],
                        ),
                    )
                    changed_jobs.append(job["id"])
                    continue
                self.db.execute(
                    "UPDATE jobs SET status='running',instance=?,updated=? WHERE id=? AND status='queued'",
                    (instance, time.time(), job["id"]),
                )
                self.event(job["task_id"], "job.running", {"job_id": job["id"]})
                job["instance"] = instance
                changed_jobs.append(job["id"])
                result.append(job)
        if self._on_job_change:
            for job_id in changed_jobs:
                self._on_job_change(job_id)
        return result

    def complete(self, runner: str, job_id: str, instance: str, status: str, result: dict):
        try:
            completion = RunnerCompletion.model_validate(
                {"job_id": job_id, "instance": instance, "status": status, "result": result},
                strict=True,
            )
        except (ValueError, TypeError):
            raise ValueError("Invalid Runner completion result or envelope") from None
        # Do not select the saved payload or later columns for acknowledgement retries.
        job = self.one(
            "SELECT instance,status FROM jobs WHERE id=? AND runner=?",
            (job_id, runner),
        )
        if not job or job["instance"] != instance:
            raise ValueError("Job does not belong to this Runner instance")
        if job["status"] in {"succeeded", "failed", "cancelled"}:
            return  # Acknowledgement retry; never rewrite an accepted result.
        job = self.one("SELECT tool,task_id,created FROM jobs WHERE id=?", (job_id,))
        projection = completion.result
        observation = bool(projection.process_id and projection.status)
        observed = time.time()
        with self.db:
            if status == "succeeded":
                result = payloads.separate(self.db, job_id, job["task_id"], job["tool"], result)
            try:
                encoded = json.dumps(result, ensure_ascii=False, allow_nan=False)
            except (ValueError, TypeError):
                raise ValueError("Invalid Runner completion result or envelope") from None
            self.db.execute(
                "UPDATE jobs SET status=?,result=?,process_id=?,process_status=?,process_exit_code=?,"
                "updated=? WHERE id=?",
                (
                    status,
                    encoded,
                    projection.process_id if observation else None,
                    projection.status if observation else None,
                    projection.exit_code if observation else None,
                    observed,
                    job_id,
                ),
            )
            if status == "succeeded" and job["tool"].startswith("subagent_"):
                agents = projection.agents
                if projection.agent_id:
                    agents = [SubagentObservation.model_validate(result, strict=True)]
                for agent in agents:
                    self.observe_process(
                        job["task_id"],
                        agent.agent_id,
                        job_id,
                        "subagent_get",
                        agent.status,
                        agent.exit_code,
                        job["created"],
                        observed,
                    )
            elif (
                status == "succeeded"
                and observation
                and job["tool"]
                in {"exec_command", "read_process", "cancel_process", "skill_run", "search_files"}
            ):
                self.observe_process(
                    job["task_id"],
                    projection.process_id,
                    job_id,
                    job["tool"],
                    projection.status,
                    projection.exit_code,
                    job["created"],
                    observed,
                    has_more=bool(result.get("has_more")),
                )
            self.event(job["task_id"], "job." + status, {"job_id": job_id})
        if self._on_job_change:
            self._on_job_change(job_id)

    def cancel(self, job_id: str, owner: str) -> dict:
        self.job(job_id, owner)
        with self.db:
            self.db.execute(
                "UPDATE jobs SET status='cancelled',updated=? WHERE id=? AND status IN ('queued','pending_approval')",
                (time.time(), job_id),
            )
        if self._on_job_change:
            self._on_job_change(job_id)
        return self.job(job_id, owner)

    def close(self):
        self.db.close()
