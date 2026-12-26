"""Authenticated task views and status updates for the existing task records."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import time
from pathlib import Path

from starlette.responses import HTMLResponse, JSONResponse
from starlette.routing import Route

from . import payloads
from .config import identifier
from .store import INTERNAL_OBSERVATION_PREFIXES, TaskArchived, TaskCardChanged, require_unarchived

PROCESS_FRESH_SECONDS = 90
STATUS_CONFLICT_MESSAGE = "任務已更新，請重新整理。"


def requested_status(body: dict) -> str:
    if (
        not isinstance(body, dict)
        or set(body) != {"status"}
        or body["status"] not in ("active", "completed")
    ):
        raise ValueError("Expected active or completed task status")
    return body["status"]


def requested_answer(body: dict) -> str:
    value = body.get("answer") if isinstance(body, dict) else None
    if (
        not isinstance(body, dict)
        or set(body) != {"answer"}
        or not isinstance(value, str)
        or not value.strip()
        or len(value) > 16000
    ):
        raise ValueError("Answer must contain 1–16,000 characters")
    return value


def execution_freshness(task: dict, *, now: float | None = None) -> dict:
    """Project current work for the dashboard without turning history into a blocker."""
    now = time.time() if now is None else now
    task = {
        **task,
        "created_at": task.get("created_at", task.get("created")),
        "started_at": task.get("started_at"),
    }

    def process_view(process):
        unconfirmed = process.get("status") == "running" and (
            not task.get("runner_online")
            or now - (process.get("observed_at") or 0) > PROCESS_FRESH_SECONDS
        )
        display_status = "unconfirmed" if unconfirmed else process.get("status")
        if (
            process.get("status") == "completed"
            and type(process.get("exit_code")) is int
            and process["exit_code"] != 0
        ):
            display_status = "failed"
        return {**process, "display_status": display_status}

    task["processes"] = [process_view(process) for process in task.get("processes", [])]
    if "outputs" in task:
        task["outputs"] = [process_view(process) for process in task["outputs"]]
    liveness = {**task.get("liveness", {})}
    work = {**liveness.get("work", {})}
    fresh = sum(process["display_status"] == "running" for process in task["processes"])
    observed = max(
        work.get("running_count", 0),
        sum(process.get("status") == "running" for process in task["processes"]),
    )
    work.update(confirmed_running_count=fresh, unconfirmed_count=max(0, observed - fresh))
    job_counts = work.get("job_counts")
    active_pending = (
        bool(job_counts["queued"] or job_counts["running"])
        if job_counts is not None
        else any(job.get("status") in {"queued", "running"} for job in task.get("jobs", []))
    )
    pending_approval = (
        bool(job_counts["pending_approval"])
        if job_counts is not None
        else task.get("state") == "pending_approval"
        or any(job.get("status") == "pending_approval" for job in task.get("jobs", []))
    )
    task["liveness"] = {**liveness, "work": work}
    if task.get("archived"):
        task["state"] = "archived"
    elif task.get("status") == "completed":
        task["state"] = "completed"
    elif task.get("state") in {"project_changed", "waiting_operator"}:
        pass
    elif fresh or active_pending:
        task["state"] = "observing" if task.get("runner_online") else "waiting_runner"
    elif pending_approval:
        task["state"] = "pending_approval"
    elif job_counts is None and (work.get("pending_count") or task.get("jobs")):
        task["state"] = "observing" if task.get("runner_online") else "waiting_runner"
    elif work["unconfirmed_count"]:
        task["state"] = "needs_confirmation"
    else:
        task["state"] = "ready"
    return task


class Management:
    def __init__(self, service):
        self.service = service
        self.observed: dict[tuple[str, str], float] = {}
        self.lock = asyncio.Lock()

    def owner(self, request) -> str:
        owner = request.state.owner
        client = self.service.config.clients.get(owner)
        if client is None or "read" not in client.permissions:
            raise ValueError("Read permission is required")
        return owner

    def task(self, owner: str, task_id: str) -> dict:
        task = self.service.store.task(task_id, owner)
        self.service.check_project(owner, task["runner"] + "/" + task["project"], task["kind"])
        return task

    def describe(self, task: dict) -> dict:
        store = self.service.store
        runner = store.one("SELECT * FROM runners WHERE id=?", (task["runner"],))
        online = bool(runner and time.time() - runner["seen"] < 15)
        processes = store.rows(
            "SELECT job_id,tool,observed_at,started_at,process_id,status,exit_code "
            "FROM process_states WHERE task_id=? ORDER BY started_at DESC,process_id LIMIT 100",
            (task["id"],),
        )
        running = store.running_processes(task["id"])
        visible = {process["process_id"] for process in processes}
        processes.extend(process for process in running if process["process_id"] not in visible)
        processes.sort(key=lambda p: (p["status"] != "running", -p["started_at"], p["process_id"]))
        activity = store.one(
            "SELECT tool,started_at,finished_at,outcome FROM task_tool_activity WHERE task_id=? "
            "ORDER BY coalesce(finished_at,started_at) DESC LIMIT 1",
            (task["id"],),
        )
        external = " AND ".join("request_id NOT LIKE ?" for _ in INTERNAL_OBSERVATION_PREFIXES)
        pending = store.rows(
            "SELECT id AS job_id,tool,status,updated,count(*) OVER () AS pending_count,"
            "sum(status='queued') OVER () AS queued_count,"
            "sum(status='running') OVER () AS running_count,"
            "sum(status='pending_approval') OVER () AS pending_approval_count "
            "FROM jobs INDEXED BY pending_jobs WHERE owner=? AND task_id=? "
            "AND status IN ('queued','pending_approval','running') "
            f"AND (request_id IS NULL OR ({external})) ORDER BY created LIMIT 100",
            (
                task["owner"],
                task["id"],
                *(prefix + "%" for prefix in INTERNAL_OBSERVATION_PREFIXES),
            ),
        )
        work = {
            "running_count": len(running),
            "observed_at": min((process["observed_at"] for process in running), default=None),
            "pending_count": pending[0]["pending_count"] if pending else 0,
            "job_counts": {
                status: pending[0][status + "_count"] if pending else 0
                for status in ("queued", "running", "pending_approval")
            },
        }
        binding = (
            runner["project_roots"].get(task["project"], {}).get("binding")
            if runner and task["kind"] == "project"
            else runner["projects"].get(task["project"])
            if runner
            else None
        )
        pending_questions = store.rows(
            "SELECT id,question,created FROM questions WHERE task_id=? AND answer IS NULL "
            "ORDER BY created,id",
            (task["id"],),
        )
        unanswered = len(pending_questions)
        state = (
            "project_changed"
            if binding != task["binding"]
            else "waiting_runner"
            if not online and (pending or running)
            else "waiting_operator"
            if unanswered
            else "ready"
        )
        issues = store.rows(
            "SELECT id AS job_id,tool,status FROM jobs INDEXED BY task_jobs "
            "WHERE task_id=? AND updated>? AND status IN ('failed','unknown') "
            "ORDER BY updated DESC LIMIT 30",
            (task["id"], task["updated"]),
        )
        started = self.service.store.one(
            "SELECT created AS started_at FROM jobs WHERE task_id=? "
            f"AND (request_id IS NULL OR ({external})) ORDER BY created LIMIT 1",
            (task["id"], *(prefix + "%" for prefix in INTERNAL_OBSERVATION_PREFIXES)),
        )
        job_activity = self.service.store.one(
            "SELECT tool,created AS started_at,updated AS finished_at,status AS outcome "
            f"FROM jobs WHERE task_id=? AND (request_id IS NULL OR ({external})) "
            "ORDER BY updated DESC,id DESC LIMIT 1",
            (task["id"], *(prefix + "%" for prefix in INTERNAL_OBSERVATION_PREFIXES)),
        )
        if job_activity and (
            not activity
            or job_activity["finished_at"] > (activity["finished_at"] or activity["started_at"])
        ):
            activity = job_activity
        return execution_freshness(
            {
                **{
                    k: task[k]
                    for k in ("id", "title", "runner", "project", "status", "summary", "updated")
                },
                "archived": task["archived_at"] is not None,
                "runner_online": online,
                "created_at": task["created"],
                "started_at": started["started_at"] if started else None,
                "state": state,
                "unanswered_operator_questions": unanswered,
                "pending_questions": pending_questions,
                "processes": processes,
                "jobs": [
                    {k: j.get(k) for k in ("job_id", "tool", "status", "updated")} for j in pending
                ],
                "issues": issues,
                "liveness": {
                    "observed_at": time.time(),
                    "runner_last_seen": runner["seen"] if runner else None,
                    "host_turn_state": "unknown",
                    "data_freshness": "live" if online else "historical",
                    "conversation": activity,
                    "operation": None,
                    "work": work,
                },
                "stale": not online,
            }
        )

    def listing(
        self, owner: str, offset: int = 0, *, catalog: bool = False, include_archived: bool = True
    ) -> dict:
        rows, next_offset = self.service.list_task_page(
            owner, offset, 60, include_archived=include_archived, catalog=catalog
        )
        return {
            "tasks": [self.describe(self.task(owner, row["id"])) for row in rows],
            "next_offset": next_offset,
        }

    async def state(self, request):
        owner = self.owner(request)
        offset = int(request.query_params.get("offset", 0))
        if offset < 0:
            raise ValueError("Invalid offset")
        return JSONResponse(
            await self.state_data(
                owner, offset, catalog=request.query_params.get("catalog") == "1"
            ),
            headers={"Cache-Control": "no-store"},
        )

    def runners(self, owner: str) -> list[dict]:
        allowed = self.service.allowed_projects(owner)
        roots = self.service.config.clients[owner].project_roots
        runner_ids = {p.split("/", 1)[0] for p in [*allowed, *roots]}
        return [
            {"id": r["id"], "last_seen": r["seen"], "online": time.time() - r["seen"] < 15}
            for r in self.service.store.rows("SELECT id,seen FROM runners ORDER BY id")
            if r["id"] in runner_ids
        ]

    async def state_data(self, owner: str, offset: int = 0, *, catalog: bool = False) -> dict:
        result = self.listing(owner, offset, catalog=catalog)
        result["runners"] = self.runners(owner)
        result["observed_at"] = time.time()
        return result

    async def refresh(self, request):
        owner = self.owner(request)
        body = await request.json()
        return JSONResponse(
            await self.refresh_data(owner, body), headers={"Cache-Control": "no-store"}
        )

    async def refresh_data(self, owner: str, body: dict) -> dict:
        if not isinstance(body, dict):
            raise ValueError("Expected a refresh object")
        task_id = body.get("task_id")
        task_ids = body.get("task_ids")
        if task_id is not None and (not isinstance(task_id, str) or not task_id):
            raise ValueError("Invalid task ID")
        if task_ids is not None and (
            not isinstance(task_ids, list)
            or len(task_ids) > 100
            or any(not isinstance(value, str) or not value for value in task_ids)
        ):
            raise ValueError("Expected at most 100 task IDs")
        if task_id is not None and task_ids is not None:
            raise ValueError("Use task_id or task_ids")
        if task_id is not None:
            tasks = [self.describe(self.task(owner, task_id))]
        elif task_ids is None:
            tasks = self.listing(owner, include_archived=False)["tasks"]
        else:
            tasks = []
            for value in dict.fromkeys(task_ids):
                try:
                    task = self.task(owner, value)
                except ValueError:
                    # The browser may still have a task whose project grant was removed.
                    continue
                tasks.append(self.describe(task))
        # The dashboard puts the selected task first in a batched refresh.
        detail_id = task_id or (task_ids[0] if task_ids else None)
        tails = {}
        if (
            tasks
            and tasks[0]["id"] == detail_id
            and tasks[0]["runner_online"]
            and not tasks[0]["archived"]
        ):
            store = self.service.store
            visible = [p["process_id"] for p in tasks[0]["processes"][:20]]
            if visible:
                for row in store.rows(
                    "SELECT job_id,process_id,bytes FROM process_tails WHERE task_id=? AND bytes>0 "
                    f"AND process_id IN ({','.join('?' for _ in visible)})",
                    (detail_id, *visible),
                ):
                    if (
                        row["bytes"]
                        > store.process_output_cursors(detail_id, row["process_id"])[
                            "confirmed_end"
                        ]
                    ):
                        tails[row["job_id"]] = row["bytes"]
        candidates = sorted(
            (
                (task, p)
                for task in tasks
                if task["runner_online"] and not task["archived"]
                for p in task["processes"]
                if p["status"] == "running" or p["job_id"] in tails
            ),
            key=lambda pair: self.observed.get((owner, pair[1]["process_id"]), 0),
        )
        updates = []
        async with self.lock:
            # Limits are shared across tabs. Observe the same pending job on retries.
            for task, process in candidates:
                key = (owner, process["process_id"])
                if time.monotonic() - self.observed.get(key, 0) < 10:
                    continue
                if len(updates) >= 4:
                    break
                self.observed[key] = time.monotonic()
                try:
                    result = await self.service.request_process_observation(
                        owner,
                        task["id"],
                        process["process_id"],
                        process["job_id"],
                        request_prefix="manage-observe:",
                        max_bytes=16384,
                        tail_bytes=tails.get(process["job_id"], 0),
                    )
                    updates.append(
                        {
                            "process_id": process["process_id"],
                            "job_id": result.get("job_id"),
                            "status": result.get("status"),
                        }
                    )
                except ValueError as error:
                    updates.append({"process_id": process["process_id"], "error": str(error)[:500]})
            if len(self.observed) > 2000:
                cutoff = time.monotonic() - 600
                self.observed = {k: v for k, v in self.observed.items() if v >= cutoff}
        return {"updates": updates, "observed_at": time.time()}

    async def detail(self, request):
        owner = self.owner(request)
        return JSONResponse(
            self.detail_data(owner, request.path_params["task_id"]),
            headers={"Cache-Control": "no-store"},
        )

    async def update_status(self, owner: str, task_id: str, status: str) -> dict:
        task = self.task(owner, task_id)
        require_unarchived(task)
        if task["kind"] != "coding":
            raise ValueError("專案管理紀錄需保持開啟")
        updated = await self.service.traced_call(
            owner,
            "task_update",
            {
                "task_id": task_id,
                "status": status,
                "expected_updated": task["updated"],
                "instruction_id": self.service.store.latest_task_instruction_id(task_id),
            },
            track_activity=True,
        )
        if updated["status"] in {"conflict", "instruction_required"}:
            raise TaskCardChanged()
        return {key: updated[key] for key in ("id", "status", "updated")}

    async def set_status(self, request):
        owner = self.owner(request)
        if "write" not in self.service.config.clients[owner].permissions:
            return JSONResponse({"error": "沒有更新任務的權限"}, 403)
        status = requested_status(await request.json())
        task_id = request.path_params["task_id"]
        try:
            self.task(owner, task_id)
        except ValueError:
            return JSONResponse({"error": "任務不存在或無權存取"}, 404)
        try:
            updated = await self.update_status(owner, task_id, status)
        except TaskArchived:
            return JSONResponse({"error": "請先還原任務"}, 409)
        except TaskCardChanged:
            return JSONResponse({"error": STATUS_CONFLICT_MESSAGE}, 412)
        return JSONResponse(
            updated,
            headers={"Cache-Control": "no-store"},
        )

    async def answer_question(self, request):
        owner = self.owner(request)
        if "write" not in self.service.config.clients[owner].permissions:
            return JSONResponse({"error": "沒有回覆問題的權限"}, 403)
        task_id, question_id = request.path_params["task_id"], request.path_params["question_id"]
        identifier(task_id)
        identifier(question_id)
        value = requested_answer(await request.json())
        try:
            task = self.task(owner, task_id)
        except ValueError:
            return JSONResponse({"error": "任務不存在或無權存取"}, 404)
        if task["archived_at"] is not None:
            return JSONResponse({"error": "請先還原任務"}, 409)
        if task["status"] == "completed":
            return JSONResponse({"error": "任務已完成"}, 409)
        store = self.service.store
        with store.db:
            changed = store.db.execute(
                "UPDATE questions SET answer=? WHERE id=? AND task_id=? AND answer IS NULL",
                (value, question_id, task_id),
            )
            if not changed.rowcount:
                exists = store.one(
                    "SELECT id FROM questions WHERE id=? AND task_id=?", (question_id, task_id)
                )
                return JSONResponse(
                    {"error": "問題已回覆" if exists else "問題不存在"}, 409 if exists else 404
                )
            answered_at = time.time()
            store.event(task_id, "question.answered", {"question_id": question_id})
            remaining = store.one(
                "SELECT count(*) AS count FROM questions WHERE task_id=? AND answer IS NULL",
                (task_id,),
            )["count"]
        return JSONResponse(
            {
                "task_id": task_id,
                "question_id": question_id,
                "answered": True,
                "remaining_questions": remaining,
                "answered_at": answered_at,
            },
            headers={"Cache-Control": "no-store"},
        )

    def detail_data(self, owner: str, task_id: str) -> dict:
        task = self.task(owner, task_id)
        result = self.describe(task)
        result["can_answer_questions"] = (
            {"read", "write"} <= self.service.config.clients[owner].permissions
            and task["archived_at"] is None
            and task["status"] != "completed"
        )
        result["plan"] = task["plan"]
        result["answered_questions"] = self.service.store.rows(
            "SELECT q.id,q.question,q.answer,q.created,e.created AS answered_at "
            "FROM events AS e INDEXED BY task_events "
            "JOIN questions AS q ON q.id=json_extract(e.data,'$.question_id') "
            "AND q.task_id=e.task_id "
            "WHERE e.task_id=? AND e.kind='question.answered' AND q.answer IS NOT NULL "
            "ORDER BY e.id DESC LIMIT 30",
            (task["id"],),
        )
        result["outputs"] = []
        for process in result["processes"][:20]:
            # A later observation may be empty. Show the most recent non-empty output too.
            jobs = self.service.store.rows(
                "SELECT recent.result,recent.updated,p.body FROM ("
                "SELECT result,updated FROM jobs WHERE task_id=?1 AND process_id=?2 "
                "AND status='succeeded' AND process_id IS NOT NULL "
                "AND tool IN ('exec_command','read_process','cancel_process','skill_run','search_files') "
                "AND CASE WHEN json_valid(result) THEN "
                "json_type(result,'$.output')='text' AND json_extract(result,'$.output')!='' "
                "OR json_extract(result,'$.output.job_id')=jobs.id "
                "ELSE 0 END ORDER BY updated DESC,id DESC LIMIT 12) recent "
                "LEFT JOIN payload_refs r ON r.job_id=json_extract(recent.result,'$.output.job_id') "
                "LEFT JOIN payloads p ON p.id=r.payload_id AND p.task_id=?1 AND p.process_id=?2",
                (task["id"], process["process_id"]),
            )
            pages = []
            removed_output = ""
            for job in jobs:
                payload = json.loads(job["result"])
                payloads.restore(payload, job["body"], "read_process")
                output = payload["output"]
                if not isinstance(output, str):
                    continue
                if payload.get("retention"):
                    removed_output = removed_output or output
                    continue
                start = int(payload.get("cursor", 0))
                stop = payload.get("next_cursor") or start + len(output.encode("utf-8"))
                pages.append((start, stop, output))
            chunks = []
            left = None
            # Start at the end so a later page retains its tail when pages overlap.
            for start, stop, output in sorted(pages, key=lambda p: (p[1], -p[0]), reverse=True):
                if left is not None:
                    if start >= left:
                        continue
                    if stop > left:
                        encoded = output.encode("utf-8")
                        cut = len(encoded) - (stop - left)
                        if len(encoded) != stop - start:
                            # Raw offsets can only be mapped through intact text at either end.
                            replacement = b"\xef\xbf\xbd"
                            if cut < encoded.rfind(replacement) + len(replacement):
                                cut = min(left - start, encoded.find(replacement))
                        output = encoded[: max(0, cut)].decode("utf-8", errors="replace")
                if output:
                    chunks.append(output)
                    left = start
            result["outputs"].append(
                {
                    **process,
                    "output": ("".join(reversed(chunks)) or removed_output)[-32768:],
                }
            )
        result["errors"] = self.service.store.rows(
            "SELECT id AS job_id,tool,status,result,updated FROM jobs INDEXED BY task_job_history "
            "WHERE task_id=? "
            "AND status IN ('failed','unknown') ORDER BY updated DESC LIMIT 10",
            (task["id"],),
        )
        for issue in result["errors"]:
            issue["result"] = json.loads(issue["result"]) if issue["result"] else None
        result["observed_at"] = time.time()
        return execution_freshness(result)


def management_routes(management: Management, sources) -> list[Route]:
    from .management_sources import source_routes

    html = (Path(__file__).parent / "management.html").read_text(encoding="utf-8")
    script = html.split("<script>", 1)[1].split("</script>", 1)[0]
    script_hash = base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()

    async def page(request):
        return HTMLResponse(
            html,
            headers={
                "Cache-Control": "no-store",
                "Referrer-Policy": "no-referrer",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": (
                    "default-src 'none'; img-src data:; connect-src 'self'; style-src 'unsafe-inline'; "
                    f"script-src 'sha256-{script_hash}'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
                ),
            },
        )

    return [
        Route("/manage", page, methods=["GET"]),
        Route("/api/manage/state", management.state, methods=["GET"]),
        Route("/api/manage/refresh", management.refresh, methods=["POST"]),
        Route("/api/manage/tasks/{task_id}", management.detail, methods=["GET"]),
        Route("/api/manage/tasks/{task_id}/status", management.set_status, methods=["POST"]),
        Route(
            "/api/manage/tasks/{task_id}/questions/{question_id}/answer",
            management.answer_question,
            methods=["POST"],
        ),
        *source_routes(sources),
    ]
