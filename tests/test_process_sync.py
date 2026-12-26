from __future__ import annotations

import asyncio
import sys

from test_harness import call
from test_harness import harness as harness

from webcodex.store import PROCESS_PAGE, FinishedProcess, ProcessSync, Store


async def test_poll_reports_exit_without_reading_output_after_task_completion(harness):
    store = harness.app.state.service.store
    async with harness.mcp() as client:
        task = await call(
            client, "task_create", {"project": "local/project", "title": "Exit status"}
        )
        job = await call(
            client,
            "exec_command",
            {
                "task_id": task["id"],
                "argv": [
                    sys.executable,
                    "-c",
                    "import time; time.sleep(0.4); print('x'*20000); print('late'); raise SystemExit(11)",
                ],
                "yield_time_ms": 0,
            },
        )
        assert job["result"]["status"] == "running"
        store.update_task(task["id"], "owner", "completed", "finished", [])
        async with asyncio.timeout(15):
            while store.running_processes(task["id"]):
                await asyncio.sleep(0.1)
        assert store.one(
            "SELECT status,exit_code FROM process_states WHERE task_id=?", (task["id"],)
        ) == {"status": "failed", "exit_code": 11}
        assert store.one("SELECT count(*) AS n FROM jobs WHERE task_id=?", (task["id"],))["n"] == 1
        assert store.job(job["job_id"], "owner")["result"] == job["result"]
        current = store.task_activity(task)["latest_execution"]
        assert current["outcome"] == "failed"
        assert current["result"]["exit_code"] == 11
        assert current["unread_output"] is True
        async with harness.http() as http:
            service = harness.app.state.service
            service.set_task_archive("owner", task["id"], 1.0)
            args = {"task_ids": [task["id"]]}
            assert not (await http.post("/api/manage/refresh", json=args)).json()["updates"]
            service.set_task_archive("owner", task["id"], None)
            assert (await http.post("/api/manage/refresh", json=args)).json()["updates"]
            detail = (await http.get("/api/manage/tasks/" + task["id"])).json()
            assert detail["outputs"][0]["output"].strip().endswith("late")
        read = await call(client, "read_process", current["next_action"]["arguments"])
        assert read["result"]["output"].strip().endswith("late")
        assert store.one("SELECT * FROM process_tails WHERE task_id=?", (task["id"],)) is None


def test_process_sync_pages_and_ownership(tmp_path):
    store = Store(tmp_path)
    try:
        store.register("local", "instance", {"project": "x" * 64})
        record = store.create_task("owner", "local/project", "Offline results")
        job = store.enqueue(record, "exec_command", {"argv": ["example"]}, None, 20)["job_id"]
        task = record["id"]
        with store.db:
            for i in range(PROCESS_PAGE + 1):
                store.observe_process(task, f"p{i:03}", job, "exec_command", "running", None, 1, 2)
            store.observe_process(task, "agent", job, "subagent_get", "running", None, 1, 2)
        page = store.sync_processes("local", ProcessSync())
        assert len(page["checks"]) == PROCESS_PAGE
        last = store.sync_processes("local", ProcessSync(after=page["after"]))
        assert last["checks"] == [{"task_id": task, "process_id": f"p{PROCESS_PAGE:03}"}]
        assert last["after"] is None
        report = ProcessSync(
            finished=[
                FinishedProcess(
                    task_id=task,
                    process_id=pid,
                    status="completed",
                    exit_code=0,
                    output_bytes=0,
                    finished=2.5,
                )
                for pid in ("p000", "agent")
            ]
        )
        assert not store.sync_processes("other", report)["checks"]
        assert len(store.running_processes(task)) == PROCESS_PAGE + 2
        store.sync_processes("local", report)
        store.sync_processes("local", report)
        assert len(store.running_processes(task)) == PROCESS_PAGE + 1
    finally:
        store.close()
