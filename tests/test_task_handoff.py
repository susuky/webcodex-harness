import asyncio
import json
import re
import sys
import time

import pytest
from test_harness import call as mcp_call

from webcodex.config import Client, ServerConfig
from webcodex.server import Service

pytest_plugins = ["test_harness"]


async def test_mcp_handoff_is_explicit_and_resumes_the_same_execution_once(harness):
    async with harness.mcp() as client:

        async def call(name, arguments, *, window="current-window"):
            result = await client.call_tool(name, arguments, meta={"openai/session": window})
            assert not result.isError, result
            return result.structuredContent

        task = (await call("task_create", {"project": "local/project", "title": "Handoff"}))["id"]
        presented = await call("task_present", {"task_id": task})
        assert presented["continuation"]["controller"]["state"] == "unbound"
        assert presented["continuation"]["auto_enabled"] is False
        view = {"task_id": task, "view_id": "1" * 32}
        bound = await call("task_app", {**view, "action": "bind"})
        view["generation"] = bound["control"]["generation"]
        job = await call(
            "exec_command",
            {
                "task_id": task,
                "argv": [
                    sys.executable,
                    "-c",
                    "import time\nfrom pathlib import Path\n"
                    "while not Path('handoff-release').exists(): time.sleep(0.01)\nprint('once')",
                ],
                "yield_time_ms": 0,
                "request_id": "execute-once",
            },
        )
        async with asyncio.timeout(10):
            while job["status"] in {"queued", "running"}:
                job = await call("job_get", {"job_id": job["job_id"], "wait_seconds": 2})
        assert job["next_action"]["tool"] == "read_process"
        assert "continuation" not in job
        restored = await call("task_get", {"task_id": task})
        assert "next_action" not in restored["continuation"]["handoff"]
        assert restored["progress"]["next_actions"][0]["tool"] == "read_process"
        assert "this turn" in restored["progress"]["next_step"]
        assert harness.app.state.service.continuations.current(task) is None
        args = {"task_id": task, "job_ids": [job["job_id"]], "request_id": "watch-explicit"}
        waiting = await call("task_wait", args)
        assert waiting["continuation"]["wait"]["state"] == "watching"
        assert not waiting["continuation"]["auto_enabled"]
        assert "yield" not in waiting["progress"]["next_step"]
        wait_id = waiting["continuation"]["wait"]["id"]
        assert (await call("task_wait", args))["continuation"]["wait"]["id"] == wait_id
        (harness.repo / "handoff-release").touch()
        deadline = time.monotonic() + 15
        while True:
            state = await call("task_app", {**view, "action": "state"})
            if state["continuation"]["handoff"]["state"] == "ready":
                break
            assert time.monotonic() < deadline
            await asyncio.sleep(0.1)
        prepared = await call("task_app", {**view, "action": "prepare_manual", "wait_id": wait_id})
        assert prepared["continuation"]["handoff"]["state"] == "prepared"
        assert "next_action" not in prepared["continuation"]["handoff"]
        message = prepared["control"]["app_protocol"]["message"]
        resume = json.loads(re.search(r"\{[^{}]+\}", message)[0])
        resumed = await call("task_resume", resume)
        assert resumed["already_consumed"] is False
        assert resumed["task"]["continuation"]["handoff"]["state"] == "consumed"
        duplicate = await call("task_resume", resume)
        assert duplicate["already_consumed"] is True
        assert "task" not in duplicate
        assert len(harness.runner.processes.list(task)) == 1


async def test_multiple_cross_conversation_instructions_pause_only_the_target_task(harness):
    active = {"openai/session": "working-conversation"}
    editor = {"openai/session": "editing-conversation"}
    async with harness.mcp() as client, harness.mcp() as second:

        async def call(name, arguments, *, other=False):
            result = await (second if other else client).call_tool(
                name, arguments, meta=editor if other else active
            )
            assert not result.isError, result
            return result.structuredContent

        task = await call("task_create", {"project": "local/project", "title": "Export audit"})
        args = {"task_id": task["id"]}
        other_task = await call(
            "task_create", {"project": "local/project", "title": "Import audit"}, other=True
        )
        other_args = {"task_id": other_task["id"]}
        view = {**args, "view_id": "1" * 32}
        bound = await call("task_app", {**view, "action": "bind"})
        view["generation"] = bound["control"]["generation"]
        job = await call(
            "exec_command",
            {
                **args,
                "argv": [
                    sys.executable,
                    "-u",
                    "-c",
                    "import time\nfrom pathlib import Path\nprint('exporting')\n"
                    "while not Path('finish-export').exists(): time.sleep(0.01)\nprint('exported')",
                ],
                "yield_time_ms": 250,
            },
        )
        release = harness.repo / "finish-export"
        try:
            async with asyncio.timeout(10):
                while job["status"] in {"queued", "running"}:
                    job = await call("job_get", {"job_id": job["job_id"], "wait_seconds": 1})
            process = job["result"]["process_id"]
            waiting = await call(
                "task_wait", {**args, "job_ids": [job["job_id"]], "request_id": "audit-export"}
            )
            await call("task_update", {**args, "summary": "等待匯出結果"}, other=True)
            assert "instruction_pending" not in await call("job_get", {"job_id": job["job_id"]})
            ordinary = await call("task_update", {**args, "status": "waiting"})
            assert ordinary["summary"] == "等待匯出結果"
            first = await call(
                "task_update",
                {**args, "user_instruction": "補驗含日文檔名的匯出"},
                other=True,
            )
            followup = await call(
                "task_update",
                {**args, "user_instruction": "也要驗證原始檔案有保留"},
                other=True,
            )
            assert first["updated"] == followup["updated"] == ordinary["updated"]
            await call("task_get", args, other=True)
            other_update = await call(
                "task_update", {**other_args, "summary": "檢查匯入"}, other=True
            )
            assert other_update["summary"] == "檢查匯入"
            card = await call("task_app", {**view, "action": "state"})
            assert card["control"]["bound"] is True
            rejected = await client.call_tool(
                "task_update",
                {**args, "status": "completed", "expected_updated": ordinary["updated"]},
                meta=active,
            )
            assert (
                rejected.isError and rejected.structuredContent["status"] == "instruction_required"
            )
            next_work = {
                **args,
                "path": "audit.txt",
                "content": "export audit",
                "request_id": "audit-report",
            }
            rejected = await client.call_tool("write_file", next_work, meta=active)
            assert (
                rejected.isError and rejected.structuredContent["status"] == "instruction_required"
            )
            assert not (harness.repo / "audit.txt").exists()
            action = job["next_action"]
            observed = await call(action["tool"], {**action["arguments"], "wait_seconds": 0})
            assert observed["instruction_pending"]["next_action"] == {
                "tool": "task_get",
                "arguments": args,
            }
            assert observed["next_action"]["arguments"]["process_id"] == process

            current = await call("task_get", args)
            assert current["instruction_id"] == followup["instruction_id"]
            assert current["user_instructions"] == [
                {"id": first["instruction_id"], "instruction": "補驗含日文檔名的匯出"},
                {"id": followup["instruction_id"], "instruction": "也要驗證原始檔案有保留"},
            ]
            assert current["status"] == "waiting"
            assert current["continuation"]["wait"]["id"] == waiting["continuation"]["wait"]["id"]
            assert current["continuation"]["wait"]["state"] == "watching"
            assert current["continuation"]["controller"]["state"] == "owned"
            written = await call("write_file", next_work)
            assert written["status"] == "succeeded"
            assert (harness.repo / "audit.txt").read_text() == "export audit"
            saved = await call(
                "task_update", {**args, "status": "active", "summary": "開始補驗匯出"}
            )
            assert saved["status"] == "active"

            await call(
                "task_update", {**args, "user_instruction": "驗證結果請留在報告"}, other=True
            )
            rejected = await client.call_tool(
                "task_update", {**args, "summary": "匯出已完成"}, meta=active
            )
            assert (
                rejected.isError and rejected.structuredContent["status"] == "instruction_required"
            )
            current = await call("task_get", args)
            assert current["user_instructions"][-1]["instruction"] == "驗證結果請留在報告"
            await call("task_update", {**other_args, "status": "completed"}, other=True)

            release.touch()
            result = observed
            async with asyncio.timeout(10):
                while "next_action" in result:
                    action = result["next_action"]
                    result = await call(action["tool"], {**action["arguments"], "wait_seconds": 1})
            assert result["result"]["process_id"] == process
            assert result["result"]["exit_code"] == 0
            assert "instruction_pending" not in result
            assert len(harness.runner.processes.list(task["id"])) == 1
        finally:
            release.touch(exist_ok=True)


async def test_windowless_work_requires_instruction_version_from_the_card(harness):
    async with harness.http() as client:

        async def call(name, arguments):
            return await client.post("/api/call", json={"name": name, "arguments": arguments})

        task = (
            await call("task_create", {"project": "local/project", "title": "Document review"})
        ).json()
        args = {"task_id": task["id"]}
        await call("task_update", {**args, "user_instruction": "保留原始文件"})
        instruction_id = (await call("task_get", args)).json()["instruction_id"]
        write = {**args, "path": "notes.md", "content": "Review notes", "request_id": "save-review"}
        blocked = await call("write_file", write)
        assert blocked.status_code == 409 and blocked.json()["status"] == "instruction_required"
        assert not (harness.repo / "notes.md").exists()
        saved = await call("write_file", {**write, "instruction_id": instruction_id})
        assert saved.raise_for_status().json()["status"] == "succeeded"
        assert (harness.repo / "notes.md").read_text() == "Review notes"
        await call("task_update", {**args, "user_instruction": "標記已審閱的章節"})
        retry = await call("write_file", {**write, "instruction_id": instruction_id})
        assert retry.json()["job_id"] == saved.json()["job_id"]
        blocked = await call(
            "task_update", {**args, "status": "completed", "instruction_id": instruction_id}
        )
        assert blocked.status_code == 409 and blocked.json()["status"] == "instruction_required"


async def test_mcp_takeover_uses_one_snapshot_of_running_work(harness):
    async with harness.mcp() as client:
        task = (
            await client.call_tool("task_create", {"project": "local/project", "title": "Live job"})
        ).structuredContent["id"]
        started = await client.call_tool(
            "exec_command",
            {
                "task_id": task,
                "argv": [
                    sys.executable,
                    "-u",
                    "-c",
                    "import time\nfrom pathlib import Path\nprint('before')\n"
                    "while not Path('takeover-release').exists(): time.sleep(0.01)\nprint('after')",
                ],
                "yield_time_ms": 250,
            },
        )
        job = started.structuredContent
        if job["status"] != "succeeded":
            job = (
                await client.call_tool("job_get", {"job_id": job["job_id"], "wait_seconds": 5})
            ).structuredContent
        process = job["result"]["process_id"]
        assert job["result"]["status"] == "running"
        try:
            old_view = {"task_id": task, "view_id": "1" * 32, "action": "bind"}
            old = await client.call_tool(
                "task_app", old_view, meta={"openai/session": "old-window"}
            )
            assert old.structuredContent["control"]["bound"]

            db = harness.app.state.service.store.db
            queries = []
            db.set_trace_callback(queries.append)
            try:
                new_window = {"openai/session": "new-window"}
                taken = await client.call_tool("task_takeover", {"task_id": task}, meta=new_window)
                assert not taken.isError and taken.content == []
                snapshot = taken.structuredContent
                action = snapshot["next_action"]
                card = await client.call_tool(action["tool"], action["arguments"], meta=new_window)
            finally:
                db.set_trace_callback(None)

            assert snapshot["handoff"]["goal"] == "Live job"
            assert "jobs" not in snapshot and "questions" not in snapshot
            assert card.structuredContent["task"]["id"] == task
            assert "handoff" not in card.structuredContent
            assert sum("SELECT snapshot,updated FROM task_handoffs" in q for q in queries) == 1
            assert not any("tool,status,created,updated FROM jobs" in q for q in queries)
            execution = snapshot["progress"]["latest_execution"]
            assert execution["job_id"] == job["job_id"]
            assert execution["result"]["process_id"] == process
            assert execution["next_action"]["arguments"]["cursor"] == job["result"]["next_cursor"]
            assert (
                sum(
                    "SELECT id,task_id,owner,runner,project,tool,status,result,approved,request_id"
                    in q
                    and job["job_id"] in q
                    for q in queries
                )
                == 1
            )
            old = await client.call_tool(
                "task_app", old_view, meta={"openai/session": "old-window"}
            )
            assert old.structuredContent["control"]["bound"] is False
            assert [p["process_id"] for p in harness.runner.processes.list(task)] == [process]
        finally:
            (harness.repo / "takeover-release").touch()

        read = execution["next_action"]
        finished = await mcp_call(client, read["tool"], read["arguments"])
        assert finished["result"]["process_id"] == process
        assert finished["result"]["status"] == "completed"
        assert (job["result"]["output"] + finished["result"]["output"]).splitlines() == [
            "before",
            "after",
        ]


@pytest.fixture
def waiting_service(tmp_path):
    service = Service(
        ServerConfig(
            state_dir=tmp_path / "state",
            admin_token="a" * 40,
            clients={
                "owner": Client(token="c" * 40, projects=["local/project"], approval_required=set())
            },
            runners={"local": "r" * 40},
        )
    )
    service.store.register("local", "instance", {"project": "b" * 64})
    task = service.store.create_task("owner", "local/project", "Waiting")
    service.continuations.bind(task["id"], "1" * 32, "window")
    try:
        yield service, task
    finally:
        service.store.close()


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("missing_window", "missing_window"),
        ("another_window", "another_window"),
        ("paused", "paused"),
        ("read_only", "read_only"),
        ("expired", "expired"),
    ],
)
@pytest.mark.parametrize("existing_wait", [False, True])
async def test_handoff_requires_the_current_enabled_writable_view(
    waiting_service, case, reason, existing_wait
):
    service, task = waiting_service
    job = service.store.enqueue(task, "workspace_info", {}, "existing", 100)
    wait = (
        service.continuations.arm(task["id"], [job["job_id"]], "explicit")
        if existing_wait
        else None
    )
    window = None if case == "missing_window" else "other" if case == "another_window" else "window"
    if case == "paused":
        service.store.db.execute("UPDATE task_controllers SET paused=1")
    elif case == "read_only":
        service.config.clients["owner"].permissions = {"read"}
    elif case == "expired":
        service.store.db.execute("UPDATE task_controllers SET lease_until=0")
    result = await service.call("owner", "job_get", {"job_id": job["job_id"]}, window=window)
    assert "continuation" not in result
    assert result["next_action"]["tool"] == "job_get"
    task_state = await service.call("owner", "task_get", {"task_id": task["id"]}, window=window)
    handoff = task_state["continuation"]["handoff"]
    assert handoff["condition"] == "explicit_user_request"
    assert "next_action" not in handoff
    assert task_state["continuation"]["auto_enabled"] is False
    if case == "read_only":
        assert handoff["reason"] == "read_only"
    if case == "expired":
        assert task_state["continuation"]["controller"]["state"] == "expired"
    if existing_wait:
        assert task_state["continuation"]["wait"] == {"id": wait["id"], "state": "watching"}
        assert service.continuations.current(task["id"])["state"] == "watching"
    else:
        assert service.continuations.current(task["id"]) is None


@pytest.mark.parametrize(("count", "reason"), [(9, "too_many_jobs"), (101, "incomplete_job_list")])
async def test_handoff_never_silently_discards_waiting_jobs(waiting_service, count, reason):
    service, task = waiting_service
    for index in range(count):
        service.store.enqueue(task, "workspace_info", {}, str(index), 200)
    result = await service.call("owner", "task_get", {"task_id": task["id"]}, window="window")
    handoff = result["continuation"]["handoff"]
    assert len(result["progress"]["pending_jobs"]) == min(count, 100)
    assert result["progress"]["pending_jobs_truncated"] is (count > 100)
    assert all(a["tool"] == "job_get" for a in result["progress"]["next_actions"])
    assert "next_action" not in handoff
    assert service.continuations.current(task["id"]) is None


async def test_handoff_includes_running_processes_older_than_the_visible_history(
    waiting_service, monkeypatch
):
    service, task = waiting_service
    now = task["created"]
    monkeypatch.setattr("webcodex.store.time.time", lambda: now)
    for index in range(101):
        now += 1
        job = service.store.enqueue(task, "exec_command", {}, str(index), 100)
        service.store.claim("local", "instance", 1)
        service.store.complete(
            "local",
            job["job_id"],
            "instance",
            "succeeded",
            {
                "process_id": f"process-{index}",
                "status": "completed" if index else "running",
                "exit_code": 0 if index else None,
            },
        )
        if not index:
            running_job = job["job_id"]
    result = await service.call("owner", "task_get", {"task_id": task["id"]}, window="window")
    assert all(p["process_id"] != "process-0" for p in result["progress"]["process_observations"])
    assert result["progress"]["state"] == "observing"
    assert any(
        a["arguments"].get("process_id") == "process-0" for a in result["progress"]["next_actions"]
    )
    assert service.store.job(running_job, "owner")["result"]["status"] == "running"


@pytest.mark.parametrize("state", ["prepared", "accepted", "unknown"])
async def test_handoff_never_replaces_an_uncertain_delivery(waiting_service, state):
    service, task = waiting_service
    job = service.store.enqueue(task, "workspace_info", {}, "existing", 100)
    wait = service.continuations.arm(task["id"], [job["job_id"]], "explicit")
    service.store.db.execute("UPDATE task_waits SET state=? WHERE id=?", (state, wait["id"]))
    result = await service.call("owner", "job_get", {"job_id": job["job_id"]}, window="window")
    assert "continuation" not in result
    task_state = await service.call("owner", "task_get", {"task_id": task["id"]}, window="window")
    assert task_state["continuation"]["handoff"] == {
        "state": state,
        "condition": "explicit_user_request",
    }
    assert service.continuations.current(task["id"])["id"] == wait["id"]
    assert result["next_action"]["tool"] == "job_get"


async def test_workspace_handoff_uses_the_same_window_as_the_task(waiting_service):
    service, task = waiting_service
    result = await service.call(
        "owner", "work_on_project", {"task_id": task["id"]}, window="window"
    )
    assert "continuation" not in result["workspace"]
    assert result["task"]["continuation"]["controller"]["state"] == "owned"
    assert result["workspace"]["next_action"]["tool"] == "job_get"
    assert result["workspace"]["observation_action"]["tool"] == "job_get"
    assert service.continuations.current(task["id"]) is None


async def test_expired_card_has_an_executable_repair_action_before_handoff(waiting_service):
    service, task = waiting_service
    job = service.store.enqueue(task, "workspace_info", {}, "repair", 100)
    with service.store.db:
        service.store.db.execute("UPDATE task_controllers SET lease_until=0")
    observed = await service.call("owner", "job_get", {"job_id": job["job_id"]}, window="window")
    assert observed["next_action"]["tool"] == "job_get"
    assert "continuation" not in observed
    task_state = await service.call("owner", "task_get", {"task_id": task["id"]}, window="window")
    assert task_state["continuation"]["controller"]["state"] == "expired"
    assert service.continuations.current(task["id"]) is None
    service.continuations.bind(task["id"], "2" * 32, "window")
    observed = await service.call("owner", "job_get", {"job_id": job["job_id"]}, window="window")
    assert observed["next_action"]["tool"] == "job_get"
    assert "continuation" not in observed
    task_state = await service.call("owner", "task_get", {"task_id": task["id"]}, window="window")
    assert task_state["continuation"]["controller"]["state"] == "owned"
    assert not task_state["continuation"]["auto_enabled"]


@pytest.mark.parametrize("status", ["running", "completed"])
async def test_unread_output_keeps_its_exact_cursor_before_any_handoff(waiting_service, status):
    service, task = waiting_service
    job = service.store.enqueue(task, "exec_command", {}, "output", 100)
    service.store.claim("local", "instance", 1)
    service.store.complete(
        "local",
        job["job_id"],
        "instance",
        "succeeded",
        {"process_id": "output-process", "status": status, "has_more": True, "next_cursor": 17},
    )
    newer = service.store.enqueue(task, "exec_command", {}, "newer-completed", 100)
    service.store.claim("local", "instance", 1)
    service.store.complete(
        "local",
        newer["job_id"],
        "instance",
        "succeeded",
        {"process_id": "newer-process", "status": "completed", "exit_code": 0},
    )
    service.store.enqueue(task, "workspace_info", {}, "other-wait", 100)
    result = await service.call("owner", "job_get", {"job_id": job["job_id"]}, window="window")
    assert result["next_action"]["tool"] == "read_process"
    assert result["next_action"]["arguments"]["cursor"] == 17
    assert result["observation_action"] == result["next_action"]
    progress = (await service.call("owner", "task_get", {"task_id": task["id"]}, window="window"))[
        "progress"
    ]
    assert progress["next_actions"][0]["tool"] == "read_process"
    assert progress["next_actions"][0]["arguments"]["cursor"] == 17
    assert service.continuations.current(task["id"]) is None


@pytest.mark.parametrize("state", ["waiting_runner", "project_changed", "completed"])
async def test_output_does_not_override_task_execution_guards(waiting_service, state):
    service, task = waiting_service
    job = service.store.enqueue(task, "exec_command", {}, "guarded-output", 100)
    service.store.claim("local", "instance", 1)
    service.store.complete(
        "local",
        job["job_id"],
        "instance",
        "succeeded",
        {"process_id": "guarded-process", "status": "running", "has_more": True, "next_cursor": 17},
    )
    with service.store.db:
        if state == "waiting_runner":
            service.store.db.execute("UPDATE runners SET seen=0")
        elif state == "project_changed":
            service.store.db.execute(
                "UPDATE tasks SET binding=? WHERE id=?", ("x" * 64, task["id"])
            )
        else:
            service.store.db.execute(
                "UPDATE tasks SET status='completed' WHERE id=?", (task["id"],)
            )
    result = await service.call("owner", "task_get", {"task_id": task["id"]}, window="window")
    assert result["progress"]["state"] == state
    assert result["progress"]["next_actions"] == []


async def test_completed_result_is_not_replaced_by_waiting_for_another_job(waiting_service):
    service, task = waiting_service
    job = service.store.enqueue(task, "exec_command", {}, "done", 100)
    service.store.claim("local", "instance", 1)
    service.store.complete(
        "local",
        job["job_id"],
        "instance",
        "succeeded",
        {"process_id": "done-process", "status": "completed", "exit_code": 0},
    )
    service.store.enqueue(task, "workspace_info", {}, "pending", 100)
    result = await service.call("owner", "job_get", {"job_id": job["job_id"]}, window="window")
    assert "continuation" not in result
    assert "next_action" not in result and result["result"]["exit_code"] == 0


@pytest.mark.parametrize(
    "wait_state", ["available", "watching", "ready", "prepared", "accepted", "unknown"]
)
@pytest.mark.parametrize("failure", ["job", "process"])
async def test_waiting_never_hides_new_execution_problems(waiting_service, wait_state, failure):
    service, task = waiting_service
    pending = service.store.enqueue(task, "workspace_info", {}, "pending", 100)
    service.store.claim("local", "instance", 1)
    failed = service.store.enqueue(task, "exec_command", {}, "failed", 100)
    service.store.claim("local", "instance", 1)
    service.store.complete(
        "local",
        failed["job_id"],
        "instance",
        "failed" if failure == "job" else "succeeded",
        {"error_type": "ExecutionError"}
        if failure == "job"
        else {"process_id": "failed-process", "status": "failed", "exit_code": 1},
    )
    newer = service.store.enqueue(task, "exec_command", {}, "newer", 100)
    service.store.claim("local", "instance", 1)
    service.store.complete(
        "local",
        newer["job_id"],
        "instance",
        "succeeded",
        {"process_id": "newer-process", "status": "completed", "exit_code": 0},
    )
    wait = None
    if wait_state != "available":
        wait = service.continuations.arm(task["id"], [pending["job_id"]], "keep-wait")
    with service.store.db:
        service.store.db.execute("UPDATE tasks SET updated=0 WHERE id=?", (task["id"],))
        # Windows clock resolution can give consecutive process launches the same timestamp.
        service.store.db.execute(
            "UPDATE jobs SET created=1 WHERE id IN (?,?)", (failed["job_id"], newer["job_id"])
        )
        if wait:
            service.store.db.execute(
                "UPDATE task_waits SET state=? WHERE id=?", (wait_state, wait["id"])
            )
    result = await service.call("owner", "task_get", {"task_id": task["id"]}, window="window")
    progress = result["progress"]
    assert progress["state"] == "observing"
    assert "Inspect recent_issues" in progress["next_step"]
    assert all(action["tool"] != "task_wait" for action in progress["next_actions"])
    assert any(
        (action["tool"] == "job_get" and action["arguments"]["job_id"] == failed["job_id"])
        if failure == "job"
        else (
            action["tool"] == "read_process"
            and action["arguments"]["process_id"] == "failed-process"
        )
        for action in progress["next_actions"]
    )
    assert (service.continuations.current(task["id"]) or {}).get("state") == (
        None if wait_state == "available" else wait_state
    )
